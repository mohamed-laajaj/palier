//! Ties browsers, sessions, global content-addressed caches, and the Python worker pool together.

use std::collections::{HashMap, HashSet};
use std::io::{self, Write};
use std::net::IpAddr;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, Weak};
use std::time::Duration;

use bytes::Bytes;
use ring::hmac;
use serde_json::{Value, json};
use tokio::io::{AsyncRead, BufReader};
use tokio::process::ChildStdin;
use tokio::sync::{Mutex as AsyncMutex, OwnedSemaphorePermit, Semaphore, broadcast, watch};

use crate::frames::{self, FromWorker, ToWorker, UserInfo};
use crate::ratelimit::KeyedLimiter;
use crate::session::{Asset, OpenContext, Route, Session};
use crate::tables::Table;

pub type ShutdownWatch = watch::Receiver<bool>;

/// How long a disconnected user can come back and find their screen intact (default).
pub const KEEP: Duration = Duration::from_secs(600);
/// How long a detached session stays live in Python RAM before hibernating to its checkpoint.
pub const DEFAULT_DETACH_LIVE: Duration = Duration::from_secs(30);
/// Uploads larger than 256 KiB spool to a `0600` temp file instead of copying over the pipe.
pub const DISK_UPLOAD_THRESHOLD: usize = 256 * 1024;
const MAX_SESSION_UPLOAD_BYTES: usize = 200 << 20; // 200 MiB active quota per session
const MAX_GLOBAL_UPLOAD_BYTES: usize = 512 << 20; // 512 MiB global upload cap across all sessions
const MAX_RATE_LIMIT_KEYS: usize = 4096;
const REPLAY_CONTEXT_DOMAIN: &[u8] = b"palier:replay-context:v1";
const LOCAL_ANON_CONTEXT_KEY: &[u8] = b"palier:replay-context-key:v1:none-local";
const JWT_HS256_CONTEXT_DOMAIN: &[u8] = b"palier:replay-context-key:v1:jwt-hs256";
const HEADERS_SECRET_CONTEXT_DOMAIN: &[u8] = b"palier:replay-context-key:v1:headers-proxy-secret";

/// Portable CAS update loop compatible with both Rust 1.95 (no `try_update`) and Rust 1.101+ (deprecated `fetch_update`).
fn atomic_try_update(
    atom: &AtomicUsize,
    set_order: Ordering,
    fetch_order: Ordering,
    mut f: impl FnMut(usize) -> Option<usize>,
) -> Result<usize, usize> {
    let mut prev = atom.load(fetch_order);
    while let Some(next) = f(prev) {
        match atom.compare_exchange_weak(prev, next, set_order, fetch_order) {
            Ok(old) => return Ok(old),
            Err(actual) => prev = actual,
        }
    }
    Err(prev)
}

fn derive_context_key(domain: &[u8], secret: &[u8]) -> hmac::Key {
    let kdf = hmac::Key::new(hmac::HMAC_SHA256, secret);
    let derived = hmac::sign(&kdf, domain);
    hmac::Key::new(hmac::HMAC_SHA256, derived.as_ref())
}

fn random_context_key() -> hmac::Key {
    let mut bytes = [0u8; 32];
    getrandom::fill(&mut bytes).expect("initialize replay context key");
    hmac::Key::new(hmac::HMAC_SHA256, &bytes)
}

fn build_replay_context_key(config: &ServerConfig) -> hmac::Key {
    // A short legacy secret can still authenticate. Never use it to create
    // a persistent, browser-visible replay identifier.
    match config.auth_mode {
        AuthMode::None if config.local_only => {
            hmac::Key::new(hmac::HMAC_SHA256, LOCAL_ANON_CONTEXT_KEY)
        }
        AuthMode::Jwt if config.jwks.is_none() => match config.jwt_secret.as_deref() {
            Some(secret) if secret.len() >= 32 => {
                derive_context_key(JWT_HS256_CONTEXT_DOMAIN, secret.as_bytes())
            }
            _ => random_context_key(),
        },
        AuthMode::Headers => match config.proxy_secret.as_deref() {
            Some(secret) if secret.len() >= 32 => {
                derive_context_key(HEADERS_SECRET_CONTEXT_DOMAIN, secret.as_bytes())
            }
            _ => random_context_key(),
        },
        _ => random_context_key(),
    }
}

fn update_context_field(ctx: &mut hmac::Context, bytes: &[u8]) {
    ctx.update(&(bytes.len() as u64).to_be_bytes());
    ctx.update(bytes);
}

fn update_opt_context_field(ctx: &mut hmac::Context, value: Option<&str>) {
    match value {
        None => ctx.update(&[0]),
        Some(text) => {
            ctx.update(&[1]);
            update_context_field(ctx, text.as_bytes());
        }
    }
}

#[cfg(any(
    target_os = "macos",
    target_os = "ios",
    target_os = "freebsd",
    target_os = "openbsd",
    target_os = "netbsd",
    target_os = "dragonfly",
))]
const O_NOFOLLOW: i32 = 0x0100;
#[cfg(all(target_os = "linux", any(target_arch = "aarch64", target_arch = "arm")))]
const O_NOFOLLOW: i32 = 0x10000;
#[cfg(all(
    target_os = "linux",
    not(any(target_arch = "aarch64", target_arch = "arm"))
))]
const O_NOFOLLOW: i32 = 0x20000;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct IpNet {
    pub addr: IpAddr,
    pub prefix: u8,
}

impl IpNet {
    pub fn parse(raw: &str) -> Result<Self, String> {
        let trimmed = raw.trim();
        if let Some((ip_part, pfx_part)) = trimmed.split_once('/') {
            let addr: IpAddr = ip_part
                .trim()
                .parse()
                .map_err(|_| format!("invalid IP address in CIDR {trimmed:?}"))?;
            let max_bits = match addr {
                IpAddr::V4(_) => 32,
                IpAddr::V6(_) => 128,
            };
            let prefix: u8 = pfx_part
                .trim()
                .parse()
                .map_err(|_| format!("invalid prefix length in CIDR {trimmed:?}"))?;
            if prefix > max_bits {
                return Err(format!(
                    "prefix length {prefix} out of range for {trimmed:?}"
                ));
            }
            Ok(Self { addr, prefix })
        } else {
            let addr: IpAddr = trimmed
                .parse()
                .map_err(|_| format!("invalid trusted proxy IP {trimmed:?}"))?;
            let prefix = match addr {
                IpAddr::V4(_) => 32,
                IpAddr::V6(_) => 128,
            };
            Ok(Self { addr, prefix })
        }
    }

    pub fn contains(&self, candidate: IpAddr) -> bool {
        let candidate = match candidate {
            IpAddr::V6(ip) => ip
                .to_ipv4_mapped()
                .map(IpAddr::V4)
                .unwrap_or(IpAddr::V6(ip)),
            other => other,
        };
        let net_addr = match self.addr {
            IpAddr::V6(ip) => ip
                .to_ipv4_mapped()
                .map(IpAddr::V4)
                .unwrap_or(IpAddr::V6(ip)),
            other => other,
        };
        match (net_addr, candidate) {
            (IpAddr::V4(net), IpAddr::V4(ip)) => {
                if self.prefix == 0 {
                    return true;
                }
                let mask = u32::MAX << (32 - self.prefix.min(32));
                (u32::from(net) & mask) == (u32::from(ip) & mask)
            }
            (IpAddr::V6(net), IpAddr::V6(ip)) => {
                if self.prefix == 0 {
                    return true;
                }
                let mask = u128::MAX << (128 - self.prefix);
                (u128::from(net) & mask) == (u128::from(ip) & mask)
            }
            _ => false,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum AuthMode {
    #[default]
    None,
    Headers,
    Jwt,
}

#[derive(Debug, Clone)]
pub struct ServerConfig {
    pub local_only: bool,
    pub max_sessions: usize,
    pub max_sessions_per_ip: usize,
    pub max_connections: usize,
    pub max_table_bytes: usize,
    pub max_remote_exports: usize,
    pub max_remote_pages: usize,
    pub session_ttl: Duration,
    pub detach_live: Duration,
    pub export_idle: Duration,
    pub ws_ping_interval: Duration,
    pub cancel_on_disconnect: bool,
    pub run_timeout: Option<Duration>,
    pub auth_mode: AuthMode,
    pub jwt_secret: Option<String>,
    pub jwks: Option<Value>,
    pub jwt_issuer: Option<String>,
    pub jwt_audience: Option<String>,
    pub jwt_require_exp: bool,
    pub jwt_leeway_s: u64,
    pub base_path: String,
    pub frame_ancestors: Option<String>,
    pub metrics_token: Option<String>,
    pub trusted_proxies: Vec<IpNet>,
    pub proxy_secret: Option<String>,
    pub rate_limit_rps: f64,
    pub shutdown_grace: Duration,
}

impl ServerConfig {
    pub fn trusts_proxy_headers(&self, peer: Option<IpAddr>) -> bool {
        if !self.trusted_proxies.is_empty() {
            return peer.is_some_and(|ip| self.trusted_proxies.iter().any(|net| net.contains(ip)));
        }
        if self.local_only {
            return peer.is_none_or(|ip| ip.is_loopback());
        }
        self.proxy_secret.is_some()
    }
}

impl Default for ServerConfig {
    fn default() -> Self {
        Self {
            local_only: true,
            max_sessions: 500,
            max_sessions_per_ip: 0,
            max_connections: 2048,
            max_table_bytes: 0,
            max_remote_exports: crate::remote::DEFAULT_REMOTE_EXPORTS,
            max_remote_pages: crate::remote::DEFAULT_REMOTE_PAGES,
            session_ttl: KEEP,
            detach_live: DEFAULT_DETACH_LIVE,
            export_idle: Duration::from_secs(30),
            ws_ping_interval: Duration::from_secs(20),
            cancel_on_disconnect: true,
            run_timeout: None,
            auth_mode: AuthMode::None,
            jwt_secret: None,
            jwks: None,
            jwt_issuer: None,
            jwt_audience: None,
            jwt_require_exp: false,
            jwt_leeway_s: 0,
            base_path: String::new(),
            frame_ancestors: None,
            metrics_token: None,
            trusted_proxies: Vec::new(),
            proxy_secret: None,
            rate_limit_rps: 0.0,
            shutdown_grace: Duration::from_secs(5),
        }
    }
}

pub enum UploadPayload {
    Memory(Vec<u8>),
    File { path: PathBuf, size: usize },
}

pub enum UploadResult {
    Ok(String),
    NotFound,
    QuotaExceeded,
}

pub struct App {
    pub local_only: bool,
    pub config: ServerConfig,
    replay_context_key: hmac::Key,
    sessions: Mutex<HashMap<String, Session>>,
    pub remote: crate::remote::Replies,
    /// Global content-addressed stores: sessions sharing identical tables/assets share 1 Arc in RAM.
    table_cas: Mutex<HashMap<String, Weak<Table>>>,
    asset_cas: Mutex<HashMap<String, Weak<Asset>>>,
    /// Multi-worker pool (breaks Python GIL when --workers > 1).
    workers: Vec<AsyncMutex<Option<ChildStdin>>>,
    /// A slot is routable only after its Python worker has initialized.
    worker_ready: watch::Sender<Vec<bool>>,
    worker_exits: AtomicU64,
    app_errors: AtomicU64,
    worker_loads: Vec<Arc<AtomicUsize>>,
    stale_frames: AtomicU64,
    queue_wait_max_us: AtomicU64,
    run_max_us: AtomicU64,
    table_ipc_bytes: AtomicU64,
    lost_events: AtomicU64,
    publication_failures: AtomicU64,
    next_worker: AtomicUsize,
    global_upload_bytes: AtomicUsize,
    total_runs: AtomicUsize,
    cancel_requests: AtomicUsize,
    cancelled_runs: AtomicUsize,
    forced_cancellations: AtomicUsize,
    restored_sessions: AtomicUsize,
    rate_limiter: KeyedLimiter,
    rate_limited_requests: AtomicU64,
    connection_permits: Arc<Semaphore>,
    local_export_permits: Arc<Semaphore>,
    upload_dir: PathBuf,
    draining: AtomicBool,
    drain_tx: watch::Sender<bool>,
    pending_drains: watch::Sender<HashSet<String>>,
}

type Joined = (String, bool, Arc<str>, broadcast::Receiver<Arc<str>>);

/// Subscribing happens under the session lock, but opening the pipe can
/// suspend. Roll back the reservation even if the websocket future is dropped.
struct Joining<'a> {
    app: &'a App,
    sid: &'a str,
    updates: Option<broadcast::Receiver<Arc<str>>>,
    fresh: bool,
}

impl Joining<'_> {
    fn finish(mut self) -> broadcast::Receiver<Arc<str>> {
        self.updates.take().expect("pending subscriber")
    }
}

impl Drop for Joining<'_> {
    fn drop(&mut self) {
        let Some(rx) = self.updates.take() else {
            return;
        };
        drop(rx);
        let mut sessions = self.app.sessions();
        if self.fresh {
            if let Some(removed) = sessions.remove(self.sid) {
                self.app.release_global_upload(removed.upload_bytes());
            }
        } else if let Some(session) = sessions.get_mut(self.sid) {
            session.detach();
            if !session.is_attached() && session.waiting_for_worker() {
                self.app.release_global_upload(session.hibernate());
            }
        }
    }
}

/// A failed or cancelled pipe write is not a completed restore. Roll back
/// only this incarnation; a concurrent subscriber may already be waiting.
struct RestoreWrite<'a> {
    app: &'a App,
    wire: &'a str,
    state: Option<Box<serde_json::value::RawValue>>,
}

impl Drop for RestoreWrite<'_> {
    fn drop(&mut self) {
        if let Some(state) = self.state.take()
            && let Some(s) = routed(&mut self.app.sessions(), self.wire)
        {
            s.rollback_restore(state);
        }
    }
}

fn public_id(wire: &str) -> &str {
    wire.split_once(':').map_or(wire, |(sid, _)| sid)
}

fn routed<'a>(sessions: &'a mut HashMap<String, Session>, wire: &str) -> Option<&'a mut Session> {
    sessions.get_mut(public_id(wire)).filter(|s| {
        !s.waiting_for_worker() && s.route.as_ref().is_some_and(|r| r.wire.as_ref() == wire)
    })
}

impl App {
    pub fn try_starting(count: usize, config: ServerConfig) -> io::Result<Self> {
        Self::try_pool((0..count).map(|_| None).collect(), config)
    }

    #[cfg(test)]
    pub fn starting(count: usize, config: ServerConfig) -> Self {
        Self::try_starting(count, config).expect("create hardened upload_dir")
    }

    #[cfg(test)]
    pub fn with_config(workers: Vec<ChildStdin>, config: ServerConfig) -> Self {
        Self::try_pool(workers.into_iter().map(Some).collect(), config)
            .expect("create hardened upload_dir")
    }

    fn try_pool(workers: Vec<Option<ChildStdin>>, mut config: ServerConfig) -> io::Result<Self> {
        assert!(
            !workers.is_empty(),
            "at least one Python worker is required"
        );
        if config.max_sessions == 0 {
            config.max_sessions = 1;
        }
        let worker_loads = (0..workers.len())
            .map(|_| Arc::new(AtomicUsize::new(0)))
            .collect();
        let local_only = config.local_only;
        let replay_context_key = build_replay_context_key(&config);
        let burst = if config.rate_limit_rps.is_finite() && config.rate_limit_rps > 0.0 {
            ((config.rate_limit_rps * 2.0).ceil() as u64).max(10)
        } else {
            10
        };
        let rate_limiter = KeyedLimiter::new(config.rate_limit_rps, burst, MAX_RATE_LIMIT_KEYS);
        let max_conns = config.max_connections.max(1);
        let max_remote_exports = config.max_remote_exports;
        let max_remote_pages = config.max_remote_pages;
        let upload_dir = create_secure_upload_dir()?;
        let (drain_tx, _drain_rx) = watch::channel(false);
        let worker_ready = watch::channel(workers.iter().map(Option::is_some).collect()).0;
        Ok(Self {
            local_only,
            config,
            replay_context_key,
            sessions: Mutex::new(HashMap::new()),
            remote: crate::remote::Replies::with_limits(max_remote_exports, max_remote_pages),
            table_cas: Mutex::new(HashMap::new()),
            asset_cas: Mutex::new(HashMap::new()),
            workers: workers.into_iter().map(AsyncMutex::new).collect(),
            worker_ready,
            worker_exits: AtomicU64::new(0),
            app_errors: AtomicU64::new(0),
            worker_loads,
            stale_frames: AtomicU64::default(),
            queue_wait_max_us: AtomicU64::default(),
            run_max_us: AtomicU64::default(),
            table_ipc_bytes: AtomicU64::default(),
            lost_events: AtomicU64::default(),
            publication_failures: AtomicU64::default(),
            next_worker: AtomicUsize::new(0),
            global_upload_bytes: AtomicUsize::new(0),
            total_runs: AtomicUsize::new(0),
            cancel_requests: AtomicUsize::new(0),
            cancelled_runs: AtomicUsize::new(0),
            forced_cancellations: AtomicUsize::new(0),
            restored_sessions: AtomicUsize::new(0),
            rate_limiter,
            rate_limited_requests: AtomicU64::new(0),
            connection_permits: Arc::new(Semaphore::new(max_conns)),
            local_export_permits: Arc::new(Semaphore::new(16)),
            upload_dir,
            draining: AtomicBool::new(false),
            drain_tx,
            pending_drains: watch::channel(HashSet::new()).0,
        })
    }

    /// Opaque HMAC tag binding browser-side replayable filter state to the
    /// effective auth mode, scope, identity, and sorted unique role set.
    /// Returns `None` when authenticated identity continuity cannot be proven.
    pub fn replay_context(&self, user: Option<&UserInfo>) -> Option<String> {
        let mut ctx = hmac::Context::with_key(&self.replay_context_key);
        update_context_field(&mut ctx, REPLAY_CONTEXT_DOMAIN);
        let mode_tag: &[u8] = match self.config.auth_mode {
            AuthMode::None if self.config.local_only => b"none:local",
            AuthMode::None => b"none:remote",
            AuthMode::Headers
                if self
                    .config
                    .proxy_secret
                    .as_deref()
                    .is_some_and(|s| !s.is_empty()) =>
            {
                b"headers:secret"
            }
            AuthMode::Headers => b"headers:ephemeral",
            AuthMode::Jwt if self.config.jwks.is_some() => b"jwt:rs256",
            AuthMode::Jwt
                if self
                    .config
                    .jwt_secret
                    .as_deref()
                    .is_some_and(|s| !s.is_empty()) =>
            {
                b"jwt:hs256"
            }
            AuthMode::Jwt => b"jwt:ephemeral",
        };
        update_context_field(&mut ctx, mode_tag);
        update_context_field(&mut ctx, self.config.base_path.as_bytes());
        match self.config.auth_mode {
            AuthMode::None => {
                update_context_field(&mut ctx, b"anonymous");
            }
            AuthMode::Headers | AuthMode::Jwt => {
                let effective = user.filter(|u| u.authenticated && !u.id.is_empty())?;
                if self.config.auth_mode == AuthMode::Jwt {
                    update_opt_context_field(&mut ctx, self.config.jwt_issuer.as_deref());
                    update_opt_context_field(&mut ctx, self.config.jwt_audience.as_deref());
                }
                update_context_field(&mut ctx, effective.id.as_bytes());
                let mut roles: Vec<&str> = effective.roles.iter().map(String::as_str).collect();
                roles.sort_unstable();
                roles.dedup();
                ctx.update(&(roles.len() as u64).to_be_bytes());
                for role in roles {
                    update_context_field(&mut ctx, role.as_bytes());
                }
            }
        }
        let tag = ctx.sign();
        let mut out = String::with_capacity(tag.as_ref().len() * 2);
        for byte in tag.as_ref() {
            use std::fmt::Write as _;
            let _ = write!(&mut out, "{byte:02x}");
        }
        Some(out)
    }

    pub fn try_acquire_connection(&self) -> Option<OwnedSemaphorePermit> {
        self.connection_permits.clone().try_acquire_owned().ok()
    }

    /// Enter graceful drain mode: `/ready` flips to 503, new WebSockets are refused,
    /// and all active WebSocket connections are notified via `shutdown_watch()`.
    pub fn begin_drain(&self) {
        if !self.draining.swap(true, Ordering::SeqCst) {
            let _ = self.drain_tx.send(true);
        }
    }

    pub fn is_draining(&self) -> bool {
        self.draining.load(Ordering::Acquire)
    }

    pub fn shutdown_watch(&self) -> ShutdownWatch {
        self.drain_tx.subscribe()
    }

    pub fn ready_workers(&self) -> usize {
        self.worker_ready.borrow().iter().filter(|&&b| b).count()
    }

    pub async fn install_worker(&self, idx: usize, input: ChildStdin) {
        let mut slot = self.workers[idx].lock().await;
        if !self.is_draining() {
            *slot = Some(input);
            self.worker_ready.send_modify(|ready| ready[idx] = true);
        }
    }

    /// Reopen only sessions with a committed checkpoint. Never resend an
    /// action or callback: the crashed run may already have produced effects.
    pub fn worker_lost(&self, idx: usize) {
        let mut sessions = self.sessions();
        self.worker_ready.send_modify(|ready| ready[idx] = false);
        self.worker_exits.fetch_add(1, Ordering::Relaxed);
        sessions.retain(|sid, session| {
            if session.route.as_ref().is_none_or(|r| r.worker != idx) {
                return true;
            }
            self.remote.close_session(sid);
            self.lost_events
                .fetch_add(session.outstanding() as u64, Ordering::Relaxed);
            self.release_global_upload(session.clear_uploads());
            if !session.prepare_recovery() {
                return false;
            }
            if !session.is_attached() {
                session.hibernate();
            }
            true
        });
    }

    pub async fn restore_attached(&self, idx: usize) -> io::Result<()> {
        let pending: Vec<_> = self
            .sessions()
            .iter()
            .filter(|(_, s)| {
                s.is_attached()
                    && s.waiting_for_worker()
                    && s.route.as_ref().is_some_and(|r| r.worker == idx)
            })
            .map(|(sid, _)| sid.clone())
            .collect();
        for sid in pending {
            self.restore_session(idx, &sid).await?;
        }
        Ok(())
    }

    async fn restore_session(&self, idx: usize, sid: &str) -> io::Result<()> {
        let mut slot = self.workers[idx].lock().await;
        if self.is_draining() {
            return Err(io::Error::new(io::ErrorKind::WouldBlock, "draining"));
        }
        if !self.worker_ready.borrow()[idx] {
            // The replacement worker will call restore_attached.
            return Ok(());
        }
        let wire = format!("{sid}:{}", new_id()?);
        let request = {
            let mut sessions = self.sessions();
            let Some(s) = sessions
                .get_mut(sid)
                .filter(|s| s.route.as_ref().is_some_and(|r| r.worker == idx))
            else {
                return Ok(());
            };
            s.start_restore().inspect(|_| {
                s.route.as_mut().expect("reserved slot").wire = Arc::from(wire.as_str());
            })
        };
        if let Some((origin, state)) = request {
            // Never replay the original URL (e.g. transient OAuth parameters).
            let mut writing = RestoreWrite {
                app: self,
                wire: &wire,
                state: Some(state),
            };
            Self::write_slot(
                &mut slot,
                &ToWorker::Restore {
                    sid: &wire,
                    query: &HashMap::new(),
                    user: origin.user.as_ref(),
                    trace_id: origin.trace_id,
                    restore: writing.state.as_ref().expect("restore in progress"),
                },
                &[],
            )
            .await?;
            writing.state = None;
        }
        Ok(())
    }

    fn session_routes(&self) -> Vec<(String, usize)> {
        self.sessions()
            .values()
            .filter(|s| !s.waiting_for_worker())
            .filter_map(|s| s.route.as_ref().map(Route::address))
            .collect()
    }

    /// A view can be idle before an async command finishes. Fence each session's
    /// FIFO instead of guessing from the last run frame. No actions are replayed.
    pub async fn drain_commands(&self) {
        let routes = self.session_routes();
        let mut pending = self.pending_drains.subscribe();
        self.pending_drains
            .send_replace(routes.iter().map(|(sid, _)| sid.clone()).collect());
        for (sid, idx) in routes {
            // A missing acknowledgement (including a failed write) remains
            // unknown until the global deadline, never a successful receipt.
            let _ = self.tell(idx, &ToWorker::Drain { sid: &sid }).await;
        }
        let _ = pending.wait_for(HashSet::is_empty).await;
    }

    /// Closing a session cancels its jobs, so this must follow the drain.
    pub async fn close_all_sessions(&self) {
        for (sid, idx) in self.session_routes() {
            let _ = self.tell(idx, &ToWorker::Close { sid: &sid }).await;
        }
        for input in &self.workers {
            input.lock().await.take();
        }
    }

    pub fn upload_dir(&self) -> &Path {
        &self.upload_dir
    }

    pub fn new_upload_id(&self) -> io::Result<String> {
        new_id()
    }

    pub fn check_rate_limit(&self, key: &str) -> Result<(), u64> {
        match self.rate_limiter.check(key) {
            Ok(()) => Ok(()),
            Err(retry_after) => {
                self.rate_limited_requests.fetch_add(1, Ordering::Relaxed);
                Err(retry_after)
            }
        }
    }

    pub fn with_session<R>(&self, sid: &str, f: impl FnOnce(&Session) -> R) -> Option<R> {
        self.sessions().get(sid).map(f)
    }

    #[cfg(test)]
    pub fn session_exists(&self, sid: &str) -> bool {
        self.sessions().contains_key(sid)
    }

    fn sessions(&self) -> MutexGuard<'_, HashMap<String, Session>> {
        self.sessions
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    fn address(&self, sid: &str) -> Option<(String, usize)> {
        self.sessions()
            .get(sid)
            .filter(|s| !s.recovering())?
            .route
            .as_ref()
            .map(Route::address)
    }

    #[cfg(test)]
    pub(crate) fn worker_wire(&self, sid: &str) -> String {
        self.sessions()[sid]
            .route
            .as_ref()
            .unwrap()
            .wire
            .to_string()
    }

    #[cfg(test)]
    fn worker_for(&self, sid: &str) -> usize {
        self.sessions()[sid].route.as_ref().unwrap().worker
    }

    fn pick_least_loaded_worker(&self) -> Option<usize> {
        let n = self.worker_loads.len();
        let start = self.next_worker.fetch_add(1, Ordering::Relaxed) % n;
        let ready = self.worker_ready.borrow();
        (0..n)
            .map(|offset| (start + offset) % n)
            .filter(|&idx| ready[idx])
            .min_by_key(|&idx| self.worker_loads[idx].load(Ordering::Relaxed))
    }

    fn release_global_upload(&self, bytes: usize) {
        if bytes > 0 {
            let _ = atomic_try_update(
                &self.global_upload_bytes,
                Ordering::Relaxed,
                Ordering::Relaxed,
                |cur| Some(cur.saturating_sub(bytes)),
            );
        }
    }

    pub async fn remote_request(&self, wire: &str, request: Value) -> io::Result<()> {
        let idx = routed(&mut self.sessions(), wire)
            .and_then(|s| s.route.as_ref().map(|r| r.worker))
            .ok_or_else(|| io::Error::new(io::ErrorKind::NotFound, "inactive session"))?;
        self.tell(idx, &ToWorker::Remote { sid: wire, request })
            .await
    }

    async fn tell(&self, idx: usize, message: &ToWorker<'_>) -> io::Result<()> {
        self.tell_blob(idx, message, &[]).await
    }

    async fn tell_blob(&self, idx: usize, message: &ToWorker<'_>, blob: &[u8]) -> io::Result<()> {
        let mut slot = self.workers[idx].lock().await;
        // Check admission under the same lock as Drain. A socket already
        // waiting for this pipe must not append an event behind the fence.
        if self.is_draining()
            && matches!(
                message,
                ToWorker::Open { .. } | ToWorker::Resume { .. } | ToWorker::Events { .. }
            )
        {
            return Err(io::Error::new(io::ErrorKind::WouldBlock, "draining"));
        }
        if slot.is_none() {
            return Err(io::Error::new(
                io::ErrorKind::NotConnected,
                "worker unavailable",
            ));
        }
        if let ToWorker::Open { sid, .. } | ToWorker::Remote { sid, .. } = message
            && routed(&mut self.sessions(), sid).is_none()
        {
            return Err(io::Error::new(
                io::ErrorKind::NotConnected,
                "expired session",
            ));
        }
        if let ToWorker::Events { sid, values, .. } = message {
            let mut sessions = self.sessions();
            let Some(session) = routed(&mut sessions, sid) else {
                return Err(io::Error::new(
                    io::ErrorKind::NotConnected,
                    "expired session",
                ));
            };
            // Only well-formed ids can reach an action. Invalid envelopes
            // still go to Python for the normal protocol rejection.
            if let Some(id) = values
                .pointer("/__palier_event__/id")
                .and_then(Value::as_str)
                .filter(|id| (1..=96).contains(&id.chars().count()))
                && !session.admit(id)
            {
                // This notification must not retire an earlier event with the same id.
                session.set_run(
                    json!({"busy":false, "rejected":"queue_full"})
                        .as_object()
                        .unwrap()
                        .clone(),
                );
                return Ok(());
            }
        }
        Self::write_slot(&mut slot, message, blob).await
    }

    // Cancellation after a partial header must close this stream, never
    // allow another writer to append a frame to an incomplete payload.
    async fn write_slot(
        slot: &mut Option<ChildStdin>,
        message: &ToWorker<'_>,
        blob: &[u8],
    ) -> io::Result<()> {
        let mut input = slot
            .take()
            .ok_or_else(|| io::Error::new(io::ErrorKind::NotConnected, "worker unavailable"))?;
        if blob.is_empty() {
            frames::write(&mut input, message).await?;
        } else {
            frames::write_with_blob(&mut input, message, blob).await?;
        }
        *slot = Some(input);
        Ok(())
    }

    pub fn try_acquire_local_export(&self) -> Option<OwnedSemaphorePermit> {
        Arc::clone(&self.local_export_permits)
            .try_acquire_owned()
            .ok()
    }

    fn lookup_table_cas(&self, name: &str) -> Option<Arc<Table>> {
        self.table_cas
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .get(name)
            .and_then(Weak::upgrade)
    }

    fn insert_table_cas(
        &self,
        name: &str,
        decoded: Arc<Table>,
    ) -> Result<Arc<Table>, arrow_schema::ArrowError> {
        let mut cas = self.table_cas.lock().unwrap_or_else(|p| p.into_inner());
        if let Some(existing) = cas.get(name).and_then(Weak::upgrade) {
            return Ok(existing);
        }
        // Check and publish under the same lock. Refusing this table must
        // never evict a command or orphan a live Python runner.
        let cap = self.config.max_table_bytes;
        if cap != 0 {
            let mut allocs = HashMap::new();
            let mut extra = decoded.account_memory(&mut allocs);
            for table in cas.values().filter_map(Weak::upgrade) {
                extra = extra.saturating_add(table.account_memory(&mut allocs));
            }
            if allocs.values().copied().fold(extra, usize::saturating_add) > cap {
                return Err(arrow_schema::ArrowError::MemoryError(
                    "table cache memory budget (PALIER_MAX_TABLE_BYTES) exceeded".into(),
                ));
            }
        }
        cas.insert(name.to_owned(), Arc::downgrade(&decoded));
        Ok(decoded)
    }

    /// Look up or decode a table in the global content-addressed store.
    pub fn intern_table(
        &self,
        name: &str,
        blob: Vec<u8>,
    ) -> Result<Arc<Table>, arrow_schema::ArrowError> {
        if let Some(existing) = self.lookup_table_cas(name) {
            return Ok(existing);
        }
        // Decode outside the lock so other sessions are never blocked.
        let decoded = Arc::new(Table::from_ipc(blob)?);
        self.insert_table_cas(name, decoded)
    }

    /// Look up or insert an asset in the global content-addressed store.
    pub fn intern_asset(&self, name: &str, asset: Asset) -> Arc<Asset> {
        let mut cas = self.asset_cas.lock().unwrap_or_else(|p| p.into_inner());
        if let Some(existing) = cas.get(name).and_then(Weak::upgrade) {
            return existing;
        }
        let arc = Arc::new(asset);
        cas.insert(name.to_owned(), Arc::downgrade(&arc));
        arc
    }

    /// Resume the wanted session if it is still there, or start a new one.
    ///
    /// Enforces `config.max_sessions` by LRU-evicting the oldest detached session first;
    /// if all sessions are actively attached, returns `io::ErrorKind::WouldBlock`.
    #[cfg(test)]
    pub async fn join(
        &self,
        wanted: Option<String>,
        query: HashMap<String, Vec<String>>,
        user: Option<UserInfo>,
        trace_id: Option<String>,
    ) -> io::Result<Joined> {
        self.join_with_peer(wanted, query, user, trace_id, None)
            .await
    }

    pub async fn join_with_peer(
        &self,
        wanted: Option<String>,
        query: HashMap<String, Vec<String>>,
        user: Option<UserInfo>,
        trace_id: Option<String>,
        peer_ip: Option<IpAddr>,
    ) -> io::Result<Joined> {
        // A browser may connect as soon as the listening socket opens, before
        // Python finishes imports. Wait without holding the sessions lock.
        if self.ready_workers() == 0 {
            let mut ready = self.worker_ready.subscribe();
            let wait = ready.wait_for(|slots| slots.iter().any(|&active| active));
            let _ = tokio::time::timeout(Duration::from_secs(5), wait).await;
        }
        if self.is_draining() {
            return Err(io::Error::new(io::ErrorKind::WouldBlock, "draining"));
        }
        let new_sid = new_id()?;
        let replay_context = self.replay_context(user.as_ref());
        let incoming_owner = if self.config.auth_mode != AuthMode::None {
            user.as_ref()
                .filter(|u| u.authenticated && !u.id.is_empty())
                .map(|u| u.id.clone())
        } else {
            None
        };
        if let Some(wanted_sid) = wanted {
            let attached = {
                let mut sessions = self.sessions();
                if let Some(session) = sessions.get_mut(&wanted_sid) {
                    if self.config.auth_mode != AuthMode::None
                        && session.owner_user_id.is_some()
                        && incoming_owner != session.owner_user_id
                    {
                        return Err(io::Error::new(
                            io::ErrorKind::PermissionDenied,
                            "session belongs to another user",
                        ));
                    }
                    // In authenticated modes, an unauthenticated request must never
                    // resume another anonymous session by guessing or sharing its sid.
                    let anon_in_auth_mode =
                        self.config.auth_mode != AuthMode::None && incoming_owner.is_none();
                    // A role/identity change needs a fresh Python session, never the
                    // previous viewer's snapshot, cached resources or checkpoint.
                    if anon_in_auth_mode
                        || (self.config.auth_mode != AuthMode::None && session.opened.user != user)
                    {
                        None
                    } else {
                        if session.waiting_for_worker() {
                            session.opened = OpenContext {
                                user: user.clone(),
                                trace_id: trace_id.clone(),
                                replay_context: replay_context.clone(),
                            };
                        }
                        let hibernated = session.is_hibernated();
                        let sync = session.needs_sync(!query.is_empty());
                        let Some(pair) = session.try_attach(sync) else {
                            return Err(io::Error::new(
                                io::ErrorKind::WouldBlock,
                                "maximum WebSocket connections reached for session",
                            ));
                        };
                        if hibernated {
                            let Some(idx) = self.pick_least_loaded_worker() else {
                                drop(pair);
                                session.detach();
                                return Err(io::Error::new(
                                    io::ErrorKind::WouldBlock,
                                    "no Python worker is ready",
                                ));
                            };
                            session.route =
                                Some(Route::new(idx, wanted_sid.clone(), &self.worker_loads[idx]));
                            session.reserve_restore();
                        }
                        let worker = session.route.as_ref().expect("attached route").worker;
                        Some((pair, session.waiting_for_worker(), sync, worker))
                    }
                } else {
                    None
                }
            };
            if let Some(((snapshot, updates), waiting, sync, worker)) = attached {
                let joining = Joining {
                    app: self,
                    sid: &wanted_sid,
                    updates: Some(updates),
                    fresh: false,
                };
                if waiting {
                    self.restore_session(worker, &wanted_sid).await?;
                } else if sync || self.config.cancel_on_disconnect {
                    self.resume(&wanted_sid, sync.then_some(&query)).await?;
                }
                let updates = joining.finish();
                return Ok((wanted_sid, true, snapshot, updates));
            }
        }
        let wire = format!("{new_sid}:{}", new_id()?);
        let mut evicted = None;
        let (worker_idx, snapshot, updates) = {
            let mut sessions = self.sessions();
            let worker_idx = self.pick_least_loaded_worker().ok_or_else(|| {
                io::Error::new(io::ErrorKind::WouldBlock, "no Python worker is ready")
            })?;
            let ip_full = peer_ip.is_some()
                && self.config.max_sessions_per_ip > 0
                && sessions.values().filter(|s| s.peer == peer_ip).count()
                    >= self.config.max_sessions_per_ip;
            if ip_full || sessions.len() >= self.config.max_sessions {
                // Inserting one session needs at most one eviction. When both
                // limits bind, choose a single victim from this peer.
                let oldest = sessions
                    .iter()
                    .filter(|(_, s)| !ip_full || s.peer == peer_ip)
                    .filter_map(|(sid, s)| s.evictable_since().map(|t| (sid.clone(), t)))
                    .min_by_key(|(_, t)| *t);
                let Some((victim, _)) = oldest else {
                    return Err(io::Error::new(
                        io::ErrorKind::WouldBlock,
                        if ip_full {
                            "maximum active sessions per IP reached"
                        } else {
                            "maximum active sessions reached"
                        },
                    ));
                };
                if let Some(removed) = sessions.remove(&victim) {
                    self.release_global_upload(removed.upload_bytes());
                    self.remote.close_session(&victim);
                    evicted = removed.route.as_ref().map(Route::address);
                }
            }
            let mut session = Session::with_owner(incoming_owner);
            session.opened = OpenContext {
                user: user.clone(),
                trace_id: trace_id.clone(),
                replay_context,
            };
            session.peer = peer_ip;
            session.route = Some(Route::new(
                worker_idx,
                wire.clone(),
                &self.worker_loads[worker_idx],
            ));
            let (snapshot, updates) = session.attach();
            sessions.insert(new_sid.clone(), session);
            (worker_idx, snapshot, updates)
        };
        let joining = Joining {
            app: self,
            sid: &new_sid,
            updates: Some(updates),
            fresh: true,
        };
        if let Some((wire, idx)) = evicted {
            let _ = self.tell(idx, &ToWorker::Close { sid: &wire }).await;
        }
        self.tell(
            worker_idx,
            &ToWorker::Open {
                sid: &wire,
                query: &query,
                user: user.as_ref(),
                trace_id,
            },
        )
        .await?;
        let updates = joining.finish();
        Ok((new_sid, false, snapshot, updates))
    }

    pub fn leave(&self, sid: &str) {
        if let Some(session) = self.sessions().get_mut(sid) {
            session.detach();
            if !session.is_attached() && session.waiting_for_worker() {
                self.release_global_upload(session.hibernate());
            }
        }
    }

    async fn cancel_route(&self, sid: &str, worker_idx: usize) {
        self.cancel_requests.fetch_add(1, Ordering::Relaxed);
        if let Err(error) = self.tell(worker_idx, &ToWorker::Cancel { sid }).await {
            eprintln!("palier: could not cancel session run: {error}");
        }
    }

    /// The browser came back to `sid`: a run cancelled while it was away has to be finished.
    async fn resume(
        &self,
        sid: &str,
        values: Option<&HashMap<String, Vec<String>>>,
    ) -> io::Result<()> {
        let Some((wire, idx)) = self.address(sid) else {
            return Ok(());
        };
        self.tell(idx, &ToWorker::Resume { sid: &wire, values })
            .await
    }

    /// Cancel an active run if `sid` currently has no attached browsers.
    pub async fn cancel_if_detached(&self, sid: &str) {
        // Closing the server's own sockets must not arm a cancellation watchdog.
        if self.is_draining() {
            return;
        }
        let detached = self
            .sessions()
            .get(sid)
            .filter(|s| !s.is_attached() && s.has_cancellable_work())
            .and_then(|s| s.route.as_ref().map(Route::address));
        if let Some((wire, idx)) = detached {
            self.cancel_route(&wire, idx).await;
        }
    }

    #[cfg(test)]
    pub fn snapshot(&self, sid: &str) -> Option<Arc<str>> {
        self.sessions().get(sid).map(Session::snapshot)
    }

    pub fn table(&self, sid: &str, name: &str) -> Option<Arc<Table>> {
        self.sessions().get(sid)?.published_table(name)
    }

    pub fn asset(&self, sid: &str, name: &str) -> Option<Arc<Asset>> {
        self.sessions().get(sid)?.published_asset(name)
    }

    pub fn metrics(&self) -> Value {
        let (
            active_sessions,
            detached_sessions,
            hibernated_sessions,
            total_sessions,
            recovering_sessions,
            checkpoint_bytes,
            outstanding,
            blocked,
        ) = {
            let sessions = self.sessions();
            let total = sessions.len();
            let active = sessions.values().filter(|s| s.is_attached()).count();
            let hibernated = sessions.values().filter(|s| s.is_hibernated()).count();
            let recovering = sessions.values().filter(|s| s.recovering()).count();
            let bytes: usize = sessions.values().map(Session::checkpoint_bytes).sum();
            let outstanding: usize = sessions.values().map(Session::outstanding).sum();
            let grace = self.config.detach_live;
            let mut blocked = HashMap::<_, usize>::new();
            if !grace.is_zero() && grace < self.config.session_ttl {
                for session in sessions.values() {
                    if !session.is_hibernated()
                        && session
                            .detached_since()
                            .is_some_and(|left| left.elapsed() >= grace)
                        && let Some(reason) = session.sleep_blocker()
                    {
                        *blocked.entry(reason).or_default() += 1;
                    }
                }
            }
            (
                active,
                total - active,
                hibernated,
                total,
                recovering,
                bytes,
                outstanding,
                blocked,
            )
        };
        let (table_cas_entries, table_cas_bytes, table_cas_logical_bytes) = {
            let cas = self.table_cas.lock().unwrap_or_else(|p| p.into_inner());
            let mut entries = 0usize;
            let mut allocs = HashMap::new();
            let mut extra = 0usize;
            let mut logical = 0usize;
            for weak in cas.values() {
                if let Some(table) = weak.upgrade() {
                    entries += 1;
                    extra = extra.saturating_add(table.account_memory(&mut allocs));
                    logical = logical.saturating_add(table.logical_bytes());
                }
            }
            let bytes = allocs.values().copied().fold(extra, usize::saturating_add);
            (entries, bytes, logical)
        };
        let asset_cas_entries = {
            let cas = self.asset_cas.lock().unwrap_or_else(|p| p.into_inner());
            cas.values().filter(|w| w.strong_count() > 0).count()
        };
        let worker_loads: Vec<usize> = self
            .worker_loads
            .iter()
            .map(|c| c.load(Ordering::Relaxed))
            .collect();

        let rate_limited = self.rate_limited_requests.load(Ordering::Relaxed);
        json!({
            "stale_worker_frames": self.stale_frames.load(Ordering::Relaxed),
            "queue_wait_max_us": self.queue_wait_max_us.load(Ordering::Relaxed),
            "run_max_us": self.run_max_us.load(Ordering::Relaxed),
            "table_ipc_bytes": self.table_ipc_bytes.load(Ordering::Relaxed),
            "outstanding_events": outstanding,
            "hibernation_blocked": blocked,
            "lost_events": self.lost_events.load(Ordering::Relaxed),
            "publication_failures": self.publication_failures.load(Ordering::Relaxed),
            "active_sessions": active_sessions,
            "active_remote_exports": self.remote.active_exports(),
            "detached_sessions": detached_sessions,
            "hibernated_sessions": hibernated_sessions,
            "total_sessions": total_sessions,
            "max_sessions": self.config.max_sessions,
            "workers": self.workers.len(),
            "ready_workers": self.ready_workers(),
            "worker_exits": self.worker_exits.load(Ordering::Relaxed),
            "app_errors": self.app_errors.load(Ordering::Relaxed),
            "worker_loads": worker_loads,
            "table_cas_entries": table_cas_entries,
            "table_cas_bytes": table_cas_bytes,
            "table_cas_logical_bytes": table_cas_logical_bytes,
            "asset_cas_entries": asset_cas_entries,
            "upload_bytes": self.global_upload_bytes.load(Ordering::Relaxed),
            "total_runs": self.total_runs.load(Ordering::Relaxed),
            "cancel_requests": self.cancel_requests.load(Ordering::Relaxed),
            "cancelled_runs": self.cancelled_runs.load(Ordering::Relaxed),
            "forced_cancellations": self.forced_cancellations.load(Ordering::Relaxed),
            "restored_sessions": self.restored_sessions.load(Ordering::Relaxed),
            "recovering_sessions": recovering_sessions,
            "checkpoint_bytes": checkpoint_bytes,
            "rate_limited_requests": rate_limited,
            "palier_rate_limited_requests_total": rate_limited,
        })
    }

    pub fn metrics_prometheus(&self) -> String {
        let m = self.metrics();
        let get_u64 = |k: &str| m.get(k).and_then(Value::as_u64).unwrap_or(0);
        let blocked = m["hibernation_blocked"]
            .as_object()
            .into_iter()
            .flatten()
            .map(|(key, value)| format!("palier_hibernation_blocked{{reason=\"{key}\"}} {value}\n"))
            .collect::<String>();
        format!(
            "# TYPE palier_hibernation_blocked gauge\n{blocked}# TYPE palier_stale_worker_frames_total counter\npalier_stale_worker_frames_total {}\n\
             # TYPE palier_queue_wait_max_us gauge\npalier_queue_wait_max_us {}\n\
             # TYPE palier_run_max_us gauge\npalier_run_max_us {}\n\
             # TYPE palier_table_ipc_bytes_total counter\npalier_table_ipc_bytes_total {}\n\
             # TYPE palier_outstanding_events gauge\npalier_outstanding_events {}\n\
             # TYPE palier_lost_events_total counter\npalier_lost_events_total {}\n\
             # TYPE palier_publication_failures_total counter\npalier_publication_failures_total {}\n\
             # HELP palier_active_sessions Currently attached WebSocket sessions.\n\
             # TYPE palier_active_sessions gauge\n\
             palier_active_sessions {}\n\
             # HELP palier_active_remote_exports Remote downloads holding an export permit.\n\
             # TYPE palier_active_remote_exports gauge\n\
             palier_active_remote_exports {}\n\
             # HELP palier_detached_sessions Detached sessions retained within TTL.\n\
             # TYPE palier_detached_sessions gauge\n\
             palier_detached_sessions {}\n\
             # HELP palier_hibernated_sessions Detached sessions hibernated to a lightweight checkpoint.\n\
             # TYPE palier_hibernated_sessions gauge\n\
             palier_hibernated_sessions {}\n\
             # HELP palier_total_sessions Total sessions in memory.\n\
             # TYPE palier_total_sessions gauge\n\
             palier_total_sessions {}\n\
             # HELP palier_table_cas_entries Active content-addressed tables in RAM.\n\
             # TYPE palier_table_cas_entries gauge\n\
             palier_table_cas_entries {}\n\
             # HELP palier_table_cas_bytes Approximate bytes retained by cached Arrow tables (deduplicated buffer allocations, views, and inline pages; not process RSS).\n\
             # TYPE palier_table_cas_bytes gauge\n\
             palier_table_cas_bytes {}\n\
             # HELP palier_table_cas_logical_bytes Logical Arrow data bytes of cached tables before buffer sharing or allocator overhead.\n\
             # TYPE palier_table_cas_logical_bytes gauge\n\
             palier_table_cas_logical_bytes {}\n\
             # HELP palier_upload_bytes Active upload bytes accounted across all sessions.\n\
             # TYPE palier_upload_bytes gauge\n\
             palier_upload_bytes {}\n\
             # HELP palier_ready_workers Initialized Python workers accepting sessions.\n\
             # TYPE palier_ready_workers gauge\n\
             palier_ready_workers {}\n\
             # HELP palier_worker_exits_total Unexpected Python worker exits.\n\
             # TYPE palier_worker_exits_total counter\n\
             palier_worker_exits_total {}\n\
             # HELP palier_app_errors_total Application failures replaced by a neutral message.\n\
             # TYPE palier_app_errors_total counter\n\
             palier_app_errors_total {}\n\
             # HELP palier_cancel_requests_total Cancellation requests sent to Python.\n\
             # TYPE palier_cancel_requests_total counter\n\
             palier_cancel_requests_total {}\n\
             # HELP palier_total_runs_total Total finished script runs including cancellations.\n\
             # TYPE palier_total_runs_total counter\n\
             palier_total_runs_total {}\n\
             # HELP palier_cancelled_runs_total Total cancelled script runs.\n\
             # TYPE palier_cancelled_runs_total counter\n\
             palier_cancelled_runs_total {}\n\
             # HELP palier_forced_cancellations_total Isolated interpreter runs forcibly stopped after cancellation grace.\n\
             # TYPE palier_forced_cancellations_total counter\n\
             palier_forced_cancellations_total {}\n\
             # HELP palier_restored_sessions_total Sessions successfully restored from checkpoints.\n\
             # TYPE palier_restored_sessions_total counter\n\
             palier_restored_sessions_total {}\n\
             # HELP palier_recovering_sessions Sessions waiting for interpreter recovery.\n\
             # TYPE palier_recovering_sessions gauge\n\
             palier_recovering_sessions {}\n\
             # HELP palier_checkpoint_bytes Bytes kept in session recovery checkpoints.\n\
             # TYPE palier_checkpoint_bytes gauge\n\
             palier_checkpoint_bytes {}\n\
             # HELP palier_rate_limited_requests_total Total HTTP requests rejected by rate limiting.\n\
             # TYPE palier_rate_limited_requests_total counter\n\
             palier_rate_limited_requests_total {}\n",
            get_u64("stale_worker_frames"),
            get_u64("queue_wait_max_us"),
            get_u64("run_max_us"),
            get_u64("table_ipc_bytes"),
            get_u64("outstanding_events"),
            get_u64("lost_events"),
            get_u64("publication_failures"),
            get_u64("active_sessions"),
            get_u64("active_remote_exports"),
            get_u64("detached_sessions"),
            get_u64("hibernated_sessions"),
            get_u64("total_sessions"),
            get_u64("table_cas_entries"),
            get_u64("table_cas_bytes"),
            get_u64("table_cas_logical_bytes"),
            get_u64("upload_bytes"),
            get_u64("ready_workers"),
            get_u64("worker_exits"),
            get_u64("app_errors"),
            get_u64("cancel_requests"),
            get_u64("total_runs"),
            get_u64("cancelled_runs"),
            get_u64("forced_cancellations"),
            get_u64("restored_sessions"),
            get_u64("recovering_sessions"),
            get_u64("checkpoint_bytes"),
            get_u64("palier_rate_limited_requests_total"),
        )
    }

    /// Reserve upload quota incrementally BEFORE writing incoming bytes to disk.
    pub fn try_reserve_upload_chunk(&self, sid: &str, bytes: usize) -> UploadResult {
        if bytes == 0 {
            return UploadResult::Ok(String::new());
        }
        let mut sessions = self.sessions();
        let Some(session) = sessions.get_mut(sid).filter(|s| !s.recovering()) else {
            return UploadResult::NotFound;
        };
        // Atomically check and advance global_upload_bytes via CAS loop so concurrent
        // streams can never collectively exceed MAX_GLOBAL_UPLOAD_BYTES.
        let global_ok = atomic_try_update(
            &self.global_upload_bytes,
            Ordering::AcqRel,
            Ordering::Acquire,
            |cur| {
                cur.checked_add(bytes)
                    .filter(|&next| next <= MAX_GLOBAL_UPLOAD_BYTES)
            },
        )
        .is_ok();
        if !global_ok {
            return UploadResult::QuotaExceeded;
        }
        if !session.try_reserve_upload(bytes, MAX_SESSION_UPLOAD_BYTES) {
            self.release_global_upload(bytes);
            return UploadResult::QuotaExceeded;
        }
        UploadResult::Ok(String::new())
    }

    /// Release pre-reserved upload bytes when a streaming upload aborts or exceeds limits.
    pub fn release_upload_reservation(&self, sid: &str, bytes: usize) {
        if bytes > 0 {
            self.refund_upload(sid, bytes);
        }
    }

    pub async fn upload_streamed(
        &self,
        sid: &str,
        id: String,
        name: String,
        mime: String,
        payload: UploadPayload,
    ) -> io::Result<UploadResult> {
        self.upload_streamed_reserved(sid, id, name, mime, payload, 0)
            .await
    }

    pub async fn upload_streamed_reserved(
        &self,
        sid: &str,
        id: String,
        name: String,
        mime: String,
        payload: UploadPayload,
        pre_reserved: usize,
    ) -> io::Result<UploadResult> {
        let size = match &payload {
            UploadPayload::Memory(data) => data.len(),
            UploadPayload::File { size, .. } => *size,
        };
        let extra = size.saturating_sub(pre_reserved);
        let (wire, worker_idx) = {
            let mut sessions = self.sessions();
            let Some(session) = sessions.get_mut(sid).filter(|s| !s.recovering()) else {
                if let UploadPayload::File { path, .. } = payload {
                    let _ = std::fs::remove_file(path);
                }
                return Ok(UploadResult::NotFound);
            };
            if extra > 0 {
                let global_ok = atomic_try_update(
                    &self.global_upload_bytes,
                    Ordering::AcqRel,
                    Ordering::Acquire,
                    |cur| {
                        cur.checked_add(extra)
                            .filter(|&next| next <= MAX_GLOBAL_UPLOAD_BYTES)
                    },
                )
                .is_ok();
                if !global_ok || !session.try_reserve_upload(extra, MAX_SESSION_UPLOAD_BYTES) {
                    if global_ok {
                        self.release_global_upload(extra);
                    }
                    if pre_reserved > 0 {
                        let freed = session.release_upload(pre_reserved);
                        self.release_global_upload(freed);
                    }
                    if let UploadPayload::File { path, .. } = payload {
                        let _ = std::fs::remove_file(path);
                    }
                    return Ok(UploadResult::QuotaExceeded);
                }
            }
            if pre_reserved > size {
                let freed = session.release_upload(pre_reserved - size);
                self.release_global_upload(freed);
            }
            if let UploadPayload::File { ref path, .. } = payload {
                session.add_upload_file(id.clone(), path.clone());
            }
            session.route.as_ref().expect("live route").address()
        };
        match payload {
            UploadPayload::File { path, .. } => {
                let path_str = path.to_string_lossy().into_owned();
                if let Err(error) = self
                    .tell(
                        worker_idx,
                        &ToWorker::Upload {
                            sid: &wire,
                            id: &id,
                            name: &name,
                            mime: &mime,
                            path: Some(&path_str),
                        },
                    )
                    .await
                {
                    if let Some(session) = self.sessions().get_mut(sid) {
                        let _ = session.remove_upload_file(&id);
                    }
                    let _ = std::fs::remove_file(&path);
                    self.refund_upload(sid, size);
                    return Err(error);
                }
                Ok(UploadResult::Ok(id))
            }
            UploadPayload::Memory(data) => {
                if let Err(error) = self
                    .tell_blob(
                        worker_idx,
                        &ToWorker::Upload {
                            sid: &wire,
                            id: &id,
                            name: &name,
                            mime: &mime,
                            path: None,
                        },
                        &data,
                    )
                    .await
                {
                    self.refund_upload(sid, size);
                    return Err(error);
                }
                Ok(UploadResult::Ok(id))
            }
        }
    }

    #[allow(dead_code)]
    pub async fn upload(
        &self,
        sid: &str,
        name: String,
        mime: String,
        data: Vec<u8>,
    ) -> io::Result<UploadResult> {
        let size = data.len();
        let id = new_id()?;
        if size > DISK_UPLOAD_THRESHOLD {
            // Fast pre-check so we avoid spooling to disk if the session is gone or over quota.
            {
                let sessions = self.sessions();
                let Some(session) = sessions.get(sid) else {
                    return Ok(UploadResult::NotFound);
                };
                if self
                    .global_upload_bytes
                    .load(Ordering::Relaxed)
                    .saturating_add(size)
                    > MAX_GLOBAL_UPLOAD_BYTES
                    || session.upload_bytes().saturating_add(size) > MAX_SESSION_UPLOAD_BYTES
                {
                    return Ok(UploadResult::QuotaExceeded);
                }
            }
            let dir = self.upload_dir.clone();
            let file_id = id.clone();
            let path =
                tokio::task::spawn_blocking(move || spool_upload_atomic(&dir, &file_id, &data))
                    .await
                    .map_err(io::Error::other)??;
            return self
                .upload_streamed(sid, id, name, mime, UploadPayload::File { path, size })
                .await;
        }
        self.upload_streamed(sid, id, name, mime, UploadPayload::Memory(data))
            .await
    }

    fn refund_upload(&self, sid: &str, bytes: usize) {
        let mut sessions = self.sessions();
        if let Some(session) = sessions.get_mut(sid) {
            let freed = session.release_upload(bytes);
            self.release_global_upload(freed);
        }
        // Removed sessions have already released all of their reservations.
    }

    pub async fn stop_chat(&self, sid: &str, conversation: &str, run: &str) {
        let Some((wire, idx)) = self.address(sid) else {
            return;
        };
        let control = ToWorker::ChatStop {
            sid: &wire,
            conversation,
            run,
        };
        if let Err(error) = self.tell(idx, &control).await {
            eprintln!("palier: the Python worker is not answering: {error}");
        }
    }

    pub async fn send_events(&self, sid: &str, values: Value, trace_id: Option<String>) {
        let Some((wire, worker_idx)) = self.address(sid) else {
            self.with_session(sid, |s| {
                s.toast(
                    "Reconnecting. This change was not submitted; try again when ready.".into(),
                    None,
                )
            });
            return;
        };
        if let Err(error) = self
            .tell(
                worker_idx,
                &ToWorker::Events {
                    sid: &wire,
                    values,
                    trace_id,
                },
            )
            .await
        {
            if self.is_draining() && error.kind() == io::ErrorKind::WouldBlock {
                let _ = self.with_session(sid, |s| {
                    s.toast(
                        "Server stopping. This change was not submitted.".into(),
                        None,
                    )
                });
            } else {
                eprintln!("palier: the Python worker is not answering: {error}");
            }
        }
    }

    /// Apply everything one worker says, until it stops.
    pub async fn follow_worker<R: AsyncRead + Unpin>(
        self: &Arc<Self>,
        idx: usize,
        output: R,
    ) -> io::Result<()> {
        let mut output = BufReader::new(output);
        while let Some((message, blob)) = frames::read(&mut output).await? {
            if let Some(wire) = message.session_id()
                && routed(&mut self.sessions(), wire)
                    .is_none_or(|s| s.route.as_ref().is_none_or(|r| r.worker != idx))
            {
                self.stale_frames.fetch_add(1, Ordering::Relaxed);
                continue;
            }
            match message {
                FromWorker::Invalidate => {
                    // Broadcast asynchronously with a bounded timeout so a stalled
                    // peer stdin pipe can never deadlock this worker's stdout reader.
                    for peer in 0..self.workers.len() {
                        let ready = self.worker_ready.borrow()[peer];
                        if peer != idx && ready {
                            let app = Arc::clone(self);
                            tokio::spawn(async move {
                                match tokio::time::timeout(
                                    Duration::from_secs(2),
                                    app.tell(peer, &ToWorker::Invalidate { sid: "*" }),
                                )
                                .await
                                {
                                    Ok(Ok(())) => {}
                                    Ok(Err(err)) => {
                                        eprintln!(
                                            "palier: cache invalidation for worker {peer} failed: {err}"
                                        );
                                    }
                                    Err(_) => {
                                        eprintln!(
                                            "palier: cache invalidation for worker {peer} failed: timed out"
                                        );
                                    }
                                }
                            });
                        }
                    }
                }
                FromWorker::AppError => {
                    self.app_errors.fetch_add(1, Ordering::Relaxed);
                }
                FromWorker::Ready => return Err(io::Error::other("duplicate worker greeting")),
                FromWorker::Table { .. } | FromWorker::TableSlice { .. } => {
                    // Keep the frame order on this pipe while other workers run.
                    let app = self.clone();
                    tokio::task::spawn_blocking(move || app.apply(message, blob))
                        .await
                        .map_err(io::Error::other)?;
                }
                message => {
                    let check_detached = match &message {
                        FromWorker::Run { sid, rest }
                            if self.config.cancel_on_disconnect
                                && rest.get("busy").and_then(Value::as_bool) == Some(true) =>
                        {
                            Some(sid.clone())
                        }
                        _ => None,
                    };
                    self.apply(message, blob);
                    if let Some(sid) = check_detached {
                        self.cancel_if_detached(public_id(&sid)).await;
                    }
                }
            }
        }
        Ok(())
    }

    pub(crate) fn apply(&self, message: FromWorker, blob: Vec<u8>) {
        // Decoding a table can be slow: intern/decode before taking the sessions lock.
        if let FromWorker::Table { sid, name } = message {
            self.table_ipc_bytes
                .fetch_add(blob.len() as u64, Ordering::Relaxed);
            match self.intern_table(&name, blob) {
                Ok(table) => {
                    if let Some(session) = routed(&mut self.sessions(), &sid) {
                        session.add_table(name, table);
                    }
                }
                Err(error) => eprintln!("palier: unreadable table: {error}"),
            }
            return;
        }
        if let FromWorker::TableSlice {
            sid,
            name,
            previous,
            base,
        } = message
        {
            let source =
                routed(&mut self.sessions(), &sid).and_then(|s| s.slice_source(&previous, &base));
            let Some(source) = source else { return };
            // Arrow take is intentionally outside the sessions lock. Going
            // back to the full batch is just an Arc clone, even for 500k rows.
            let table = if name == base {
                if !blob.is_empty() {
                    return;
                }
                source
            } else {
                match source.project(base, &blob) {
                    Ok(table) => table,
                    Err(error) => {
                        eprintln!("palier: unreadable table slice: {error}");
                        return;
                    }
                }
            };
            if let Some(session) = routed(&mut self.sessions(), &sid) {
                session.add_table(name, table);
            }
            return;
        }
        if let FromWorker::Asset {
            sid,
            name,
            mime,
            filename,
        } = message
        {
            let asset = self.intern_asset(
                &name,
                Asset {
                    mime,
                    filename,
                    data: Bytes::from(blob),
                },
            );
            if let Some(session) = routed(&mut self.sessions(), &sid) {
                session.add_asset(name, asset);
            }
            return;
        }
        let mut sessions = self.sessions();
        let Some(session) = message
            .session_id()
            .and_then(|wire| routed(&mut sessions, wire))
        else {
            self.stale_frames.fetch_add(1, Ordering::Relaxed);
            return;
        };
        match message {
            FromWorker::Drained { sid } => {
                self.pending_drains
                    .send_if_modified(|pending| pending.remove(&sid) && pending.is_empty());
            }
            FromWorker::Chat { event, .. } => {
                session.chat.publish(event);
            }
            FromWorker::Remote { sid, id, params } => {
                self.remote.complete(public_id(&sid), &id, params, blob);
            }
            FromWorker::Set {
                sid: _,
                id,
                parent,
                order,
                kind,
                widget,
                props,
            } => {
                if kind == "dataframe"
                    && let Some(name) = frames::extract_ref(&kind, &props)
                    && !name.starts_with("result-")
                    && session.table(&name).is_none()
                {
                    // Never publish an HTTP URL whose bytes failed admission.
                    self.publication_failures.fetch_add(1, Ordering::Relaxed);
                    session.set(
                        id,
                        parent,
                        order,
                        "error".into(),
                        false,
                        serde_json::value::to_raw_value(
                            &json!({"body":"Table unavailable. Reduce its size or refresh."}),
                        )
                        .unwrap(),
                    );
                } else {
                    session.set(id, parent, order, kind, widget, props);
                }
            }
            FromWorker::Del { sid: _, id } => session.delete(&id),
            FromWorker::Page { sid: _, rest } => session.set_page(rest),
            FromWorker::Checkpoint { sid: _, state } => {
                session.checkpoint(state);
            }
            FromWorker::Reset { .. } => {
                self.lost_events
                    .fetch_add(session.outstanding() as u64, Ordering::Relaxed);
                self.release_global_upload(session.clear_uploads());
                session.reset_screen();
            }
            FromWorker::Run { sid: _, mut rest } => {
                if rest.get("busy").and_then(Value::as_bool) == Some(false) {
                    if let Some(wait) = rest
                        .get_mut("native")
                        .and_then(Value::as_object_mut)
                        .and_then(|native| native.remove("queue_us"))
                        .and_then(|v| v.as_u64())
                    {
                        self.queue_wait_max_us.fetch_max(wait, Ordering::Relaxed);
                    }
                    if let Some(ms) = rest.get("ms").and_then(Value::as_f64) {
                        self.run_max_us
                            .fetch_max((ms * 1000.) as u64, Ordering::Relaxed);
                    }
                    if !rest.contains_key("rejected") {
                        self.total_runs.fetch_add(1, Ordering::Relaxed);
                    }
                    if rest.get("cancelled").and_then(Value::as_bool) == Some(true) {
                        self.cancelled_runs.fetch_add(1, Ordering::Relaxed);
                        if rest.get("forced").and_then(Value::as_bool) == Some(true) {
                            self.forced_cancellations.fetch_add(1, Ordering::Relaxed);
                        }
                    }
                    if rest.get("restored").and_then(Value::as_bool) == Some(true) {
                        self.restored_sessions.fetch_add(1, Ordering::Relaxed);
                    }
                }
                session.set_run(rest)
            }
            FromWorker::Query { sid: _, params } => session.set_query(params),
            FromWorker::Toast { sid: _, body, icon } => session.toast(body, icon),
            FromWorker::UploadFreed {
                sid: _,
                bytes,
                file_id,
                file_ids,
            } => {
                let mut paths_to_remove = Vec::new();
                {
                    let freed = session.release_upload(bytes);
                    self.release_global_upload(freed);
                    if let Some(fid) = file_id
                        && let Some(path) = session.remove_upload_file(&fid)
                    {
                        paths_to_remove.push(path);
                    }
                    for fid in file_ids {
                        if let Some(path) = session.remove_upload_file(&fid) {
                            paths_to_remove.push(path);
                        }
                    }
                }
                drop(sessions);
                for path in paths_to_remove {
                    let _ = std::fs::remove_file(path);
                }
            }
            FromWorker::Table { .. } | FromWorker::TableSlice { .. } | FromWorker::Asset { .. } => {
                unreachable!()
            }
            FromWorker::AppError | FromWorker::Ready | FromWorker::Invalidate => {
                unreachable!("worker control frame")
            }
        }
    }

    /// Forget abandoned sessions, hibernate detached live sessions past `detach_live`,
    /// cancel timed-out runs, and prune dead Weak CAS pointers.
    pub async fn sweep(&self) {
        let ttl = self.config.session_ttl;
        let detach_live = self.config.detach_live;
        let run_timeout = self.config.run_timeout;
        let (gone, timed_out) = {
            let mut sessions = self.sessions();
            let mut to_close = Vec::new();
            let mut timed_out = Vec::new();
            sessions.retain(|sid, session| {
                let expired = session.is_abandoned(ttl);
                let sleep = !detach_live.is_zero()
                    && detach_live < ttl
                    && session.should_hibernate(detach_live);
                if expired || sleep {
                    self.remote.close_session(sid);
                    if let Some(route) = &session.route {
                        to_close.push(route.address());
                    }
                    if expired {
                        self.lost_events
                            .fetch_add(session.outstanding() as u64, Ordering::Relaxed);
                        self.release_global_upload(session.upload_bytes());
                        return false;
                    }
                    self.release_global_upload(session.hibernate());
                }
                true
            });
            if let Some(limit) = run_timeout {
                for session in sessions.values_mut() {
                    if session
                        .run_started_at()
                        .is_some_and(|started| started.elapsed() > limit)
                    {
                        session.clear_run_started_at();
                        if let Some(route) = &session.route {
                            timed_out.push(route.address());
                        }
                    }
                }
            }
            (to_close, timed_out)
        };
        for (sid, idx) in &gone {
            if let Err(error) = self.tell(*idx, &ToWorker::Close { sid }).await {
                eprintln!("palier: could not close a session: {error}");
            }
        }
        for (wire, idx) in timed_out {
            self.cancel_route(&wire, idx).await;
        }
        self.table_cas
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .retain(|_, w| w.strong_count() > 0);
        self.asset_cas
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .retain(|_, w| w.strong_count() > 0);
    }
}

impl Drop for App {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.upload_dir);
    }
}

/// Create a private, non-predictable `0700` upload directory using a 128-bit cryptographic nonce.
/// Never uses `create_dir_all` and atomically rejects pre-existing directories or symlinks.
fn create_secure_upload_dir() -> io::Result<PathBuf> {
    let base = std::env::var_os("_PALIER_UPLOAD_ROOT")
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir);
    let pid = std::process::id();
    for _ in 0..8 {
        let nonce = new_id()?;
        let dir = base.join(format!("palier-uploads-{pid}-{nonce}"));
        let mut builder = std::fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        match builder.create(&dir) {
            Ok(()) => {
                #[cfg(unix)]
                {
                    use std::os::unix::fs::PermissionsExt;
                    let meta = std::fs::symlink_metadata(&dir)?;
                    if !meta.file_type().is_dir() || meta.file_type().is_symlink() {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidInput,
                            "upload_dir is not a real directory",
                        ));
                    }
                    std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700))?;
                }
                return Ok(dir);
            }
            Err(err) if err.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(err) => return Err(err),
        }
    }
    Err(io::Error::new(
        io::ErrorKind::AlreadyExists,
        "failed to create unique upload directory",
    ))
}

/// Open a new spooled upload temp file with hardened permissions (`0600`, `create_new`, `O_NOFOLLOW`)
/// and post-open `fstat` verification (`is_file`, `nlink == 1`, `uid == dir.uid`, `fchmod 0600`).
pub(crate) fn open_secure_temp_file(dir: &Path, path: &Path) -> io::Result<std::fs::File> {
    #[cfg(unix)]
    let dir_uid = {
        use std::os::unix::fs::MetadataExt;
        let dir_meta = std::fs::symlink_metadata(dir)?;
        if !dir_meta.file_type().is_dir() || dir_meta.file_type().is_symlink() {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "upload directory is missing or a symlink",
            ));
        }
        dir_meta.uid()
    };
    #[cfg(not(unix))]
    let _ = dir;

    let mut opts = std::fs::OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
        opts.custom_flags(O_NOFOLLOW);
    }
    let file = opts.open(path)?;

    #[cfg(unix)]
    {
        use std::os::unix::fs::{MetadataExt, PermissionsExt};
        let meta = file.metadata()?;
        if !meta.is_file() || meta.nlink() != 1 || meta.uid() != dir_uid {
            drop(file);
            let _ = std::fs::remove_file(path);
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "spooled file failed ownership/link verification",
            ));
        }
        file.set_permissions(std::fs::Permissions::from_mode(0o600))?;
    }
    Ok(file)
}

/// Atomically spool a large upload to a `0600` temp file under `dir`.
fn spool_upload_atomic(dir: &Path, id: &str, data: &[u8]) -> io::Result<PathBuf> {
    let tmp_path = dir.join(format!("{id}.tmp"));
    let final_path = dir.join(format!("{id}.upload"));
    let write_res = (|| -> io::Result<()> {
        let mut file = open_secure_temp_file(dir, &tmp_path)?;
        file.write_all(data)?;
        file.flush()?;
        Ok(())
    })();
    if let Err(err) = write_res {
        let _ = std::fs::remove_file(&tmp_path);
        return Err(err);
    }
    if let Err(err) = std::fs::rename(&tmp_path, &final_path) {
        let _ = std::fs::remove_file(&tmp_path);
        return Err(err);
    }
    Ok(final_path)
}

/// The id is what lets a browser resume a session, so it must not be guessable.
pub(crate) fn new_id() -> io::Result<String> {
    let mut bytes = [0u8; 16];
    getrandom::fill(&mut bytes).map_err(io::Error::other)?;
    Ok(bytes.iter().map(|b| format!("{b:02x}")).collect())
}

#[cfg(test)]
#[path = "app_tests.rs"]
mod tests;
