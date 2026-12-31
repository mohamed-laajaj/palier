//! Lock-free GCRA (Generic Cell Rate Algorithm) rate limiter — zero external dependencies.
//!
//! - `AtomicLimiter`: single-key GCRA backed by one `AtomicU64` (`tat_ns`, monotonic nanoseconds
//!   since an anchor `Instant`), updated via a lock-free `compare_exchange_weak` loop using `u128`
//!   intermediate arithmetic so timestamps and wait durations can never overflow.
//! - `KeyedLimiter`: per-key (`String`) map capped at `max_keys` with safe eviction of expired
//!   entries first (then the oldest `tat_ns` if full), preventing unbounded memory growth under
//!   key-spray attacks.
//! - `rps <= 0.0` (or non-finite) is a zero-cost O(1) no-op.

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Instant;

const NS_PER_SEC: u128 = 1_000_000_000;

/// Single-key lock-free GCRA limiter.
pub struct AtomicLimiter {
    #[allow(dead_code)]
    epoch: Instant,
    /// Nanoseconds between permitted cells (`0` means disabled).
    emission_interval_ns: u128,
    /// Burst tolerance `(burst - 1) * emission_interval_ns`.
    burst_tolerance_ns: u128,
    /// Theoretical Arrival Time (nanoseconds since `epoch`).
    tat_ns: AtomicU64,
}

impl AtomicLimiter {
    #[allow(dead_code)]
    pub fn new(rps: f64, burst: u64) -> Self {
        Self::with_epoch(rps, burst, Instant::now())
    }

    pub fn with_epoch(rps: f64, burst: u64, epoch: Instant) -> Self {
        if !rps.is_finite() || rps <= 0.0 {
            return Self {
                epoch,
                emission_interval_ns: 0,
                burst_tolerance_ns: 0,
                tat_ns: AtomicU64::new(0),
            };
        }
        let interval = ((NS_PER_SEC as f64) / rps).round().max(1.0) as u128;
        let effective_burst = u128::from(burst.max(1));
        let tolerance = interval.saturating_mul(effective_burst.saturating_sub(1));
        Self {
            epoch,
            emission_interval_ns: interval,
            burst_tolerance_ns: tolerance,
            tat_ns: AtomicU64::new(0),
        }
    }

    #[allow(dead_code)]
    pub fn is_enabled(&self) -> bool {
        self.emission_interval_ns > 0
    }

    /// Check whether a request is allowed now.
    /// Returns `Ok(())` if permitted, or `Err(retry_after_secs)` (`>= 1`, ceiling-rounded).
    #[allow(dead_code)]
    pub fn check(&self) -> Result<(), u64> {
        if self.emission_interval_ns == 0 {
            return Ok(());
        }
        let now_ns = u64::try_from(self.epoch.elapsed().as_nanos()).unwrap_or(u64::MAX);
        self.check_at(now_ns)
    }

    pub(crate) fn check_at(&self, now_ns: u64) -> Result<(), u64> {
        if self.emission_interval_ns == 0 {
            return Ok(());
        }
        let now128 = u128::from(now_ns);
        let mut tat = self.tat_ns.load(Ordering::Relaxed);
        loop {
            let tat128 = u128::from(tat);
            let allow_at = tat128.saturating_sub(self.burst_tolerance_ns);
            if now128 < allow_at {
                let wait_ns = allow_at - now128;
                let secs = wait_ns.div_ceil(NS_PER_SEC).max(1);
                return Err(u64::try_from(secs).unwrap_or(u64::MAX));
            }
            let new_tat = tat128.max(now128).saturating_add(self.emission_interval_ns);
            let new_tat_u64 = u64::try_from(new_tat).unwrap_or(u64::MAX);
            match self.tat_ns.compare_exchange_weak(
                tat,
                new_tat_u64,
                Ordering::AcqRel,
                Ordering::Relaxed,
            ) {
                Ok(_) => return Ok(()),
                Err(actual) => tat = actual,
            }
        }
    }

    pub(crate) fn tat_ns(&self) -> u64 {
        self.tat_ns.load(Ordering::Relaxed)
    }
}

/// Bounded per-key GCRA limiter with safe expiration and oldest-entry eviction.
pub struct KeyedLimiter {
    rps: f64,
    burst: u64,
    max_keys: usize,
    epoch: Instant,
    entries: Mutex<HashMap<String, Arc<AtomicLimiter>>>,
}

impl KeyedLimiter {
    pub fn new(rps: f64, burst: u64, max_keys: usize) -> Self {
        Self {
            rps: if rps.is_finite() && rps > 0.0 {
                rps
            } else {
                0.0
            },
            burst: burst.max(1),
            max_keys: max_keys.max(1),
            epoch: Instant::now(),
            entries: Mutex::new(HashMap::new()),
        }
    }

    pub fn is_enabled(&self) -> bool {
        self.rps > 0.0
    }

    /// Check rate limit for `key`. When disabled (`rps == 0`), returns `Ok(())` in O(1) without locking.
    pub fn check(&self, key: &str) -> Result<(), u64> {
        if !self.is_enabled() {
            return Ok(());
        }
        let now_ns = u64::try_from(self.epoch.elapsed().as_nanos()).unwrap_or(u64::MAX);
        self.check_at(key, now_ns)
    }

    pub(crate) fn check_at(&self, key: &str, now_ns: u64) -> Result<(), u64> {
        if !self.is_enabled() {
            return Ok(());
        }
        let limiter = {
            let mut map = self.entries.lock().unwrap_or_else(|p| p.into_inner());
            if let Some(existing) = map.get(key) {
                existing.clone()
            } else {
                if map.len() >= self.max_keys {
                    // First sweep expired keys (tat_ns <= now_ns carries zero GCRA state).
                    map.retain(|_, lim| lim.tat_ns() > now_ns);
                }
                if map.len() >= self.max_keys {
                    // Still full under active key spray: evict the entry closest to expiring.
                    if let Some(oldest_key) = map
                        .iter()
                        .min_by_key(|(_, lim)| lim.tat_ns())
                        .map(|(k, _)| k.clone())
                    {
                        map.remove(&oldest_key);
                    }
                }
                let created = Arc::new(AtomicLimiter::with_epoch(self.rps, self.burst, self.epoch));
                map.insert(key.to_owned(), created.clone());
                created
            }
        };
        limiter.check_at(now_ns)
    }

    #[cfg(test)]
    pub(crate) fn len(&self) -> usize {
        self.entries.lock().unwrap_or_else(|p| p.into_inner()).len()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::AtomicUsize;

    #[test]
    fn disabled_limiter_is_noop() {
        for rps in [0.0, -5.0, f64::NAN, f64::INFINITY] {
            let atom = AtomicLimiter::new(rps, 1);
            assert!(!atom.is_enabled());
            for _ in 0..100 {
                assert_eq!(atom.check(), Ok(()));
            }
            let keyed = KeyedLimiter::new(rps, 1, 2);
            assert!(!keyed.is_enabled());
            for i in 0..20 {
                assert_eq!(keyed.check(&format!("k{i}")), Ok(()));
            }
            assert_eq!(keyed.len(), 0);
        }
    }

    #[test]
    fn gcra_burst_throttle_recovery_and_retry_after() {
        // 2 rps => emission_interval = 500ms, burst = 3 => tolerance = 1000ms.
        let lim = AtomicLimiter::new(2.0, 3);
        let t0 = 1_000_000_000u64; // 1s
        assert_eq!(lim.check_at(t0), Ok(()));
        assert_eq!(lim.check_at(t0), Ok(()));
        assert_eq!(lim.check_at(t0), Ok(()));
        // 4th request at t0 must wait 500ms -> ceil(0.5s) = 1s.
        assert_eq!(lim.check_at(t0), Err(1));
        // After 499ms still denied.
        assert_eq!(lim.check_at(t0 + 499_999_999), Err(1));
        // At +500ms exactly one slot is available.
        assert_eq!(lim.check_at(t0 + 500_000_000), Ok(()));
        assert_eq!(lim.check_at(t0 + 500_000_000), Err(1));
    }

    #[test]
    fn gcra_slow_rate_and_near_u64_max_never_overflow() {
        // 0.2 rps => 1 request every 5 seconds, burst = 1.
        let lim = AtomicLimiter::new(0.2, 1);
        assert_eq!(lim.check_at(10), Ok(()));
        assert_eq!(lim.check_at(10), Err(5));
        assert_eq!(lim.check_at(10 + 2_100_000_000), Err(3)); // 2.9s left -> ceil = 3

        // Near u64::MAX timestamp: saturates cleanly without panicking or wrapping.
        let huge_lim = AtomicLimiter::new(1.0, 2);
        let near_max = u64::MAX - 100;
        assert_eq!(huge_lim.check_at(near_max), Ok(()));
        assert_eq!(huge_lim.check_at(near_max), Ok(()));
    }

    #[test]
    fn keyed_limiter_evicts_expired_and_enforces_max_keys() {
        let lim = KeyedLimiter::new(10.0, 2, 3);
        let t0 = 1_000_000_000u64;
        assert_eq!(lim.check_at("a", t0), Ok(()));
        assert_eq!(lim.check_at("b", t0 + 10_000_000), Ok(()));
        assert_eq!(lim.check_at("c", t0 + 20_000_000), Ok(()));
        assert_eq!(lim.len(), 3);

        // Active spray while none are expired: oldest ("a") evicted, map stays <= 3.
        assert_eq!(lim.check_at("d", t0 + 30_000_000), Ok(()));
        assert_eq!(lim.len(), 3);

        // Advance past all TATs: expired entries swept before inserting "e".
        let t_later = t0 + 5_000_000_000;
        assert_eq!(lim.check_at("e", t_later), Ok(()));
        assert_eq!(lim.len(), 1);
    }

    #[test]
    fn atomic_limiter_is_safe_under_concurrent_threads() {
        let lim = Arc::new(AtomicLimiter::new(1.0, 5));
        let allowed = Arc::new(AtomicUsize::new(0));
        let mut handles = Vec::new();
        for _ in 0..8 {
            let l = lim.clone();
            let c = allowed.clone();
            handles.push(std::thread::spawn(move || {
                for _ in 0..4 {
                    if l.check_at(1_000_000_000).is_ok() {
                        c.fetch_add(1, Ordering::Relaxed);
                    }
                }
            }));
        }
        for h in handles {
            h.join().unwrap();
        }
        assert_eq!(allowed.load(Ordering::Relaxed), 5);
    }
}
