//! Ties browsers, sessions, global content-addressed caches, and the Python worker pool together.

use std::collections::{HashMap, HashSet};
use std::io;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, Weak};
use std::time::{Duration, Instant};

use ring::hmac;
use serde_json::{Value, json};
use tokio::io::{AsyncRead, BufReader};
use tokio::process::ChildStdin;
use tokio::sync::{Mutex as AsyncMutex, OwnedSemaphorePermit, Semaphore, broadcast, watch};

use crate::frames::{self, FromWorker, ToWorker, UserInfo};
use crate::ratelimit::KeyedLimiter;
use crate::session::{Asset, OpenContext, Session};
use crate::tables::Table;

pub type ShutdownWatch = watch::Receiver<bool>;

/// How long a disconnected user can come back and find their screen intact (default).
pub const KEEP: Duration = Duration::from_secs(600);
/// Uploads larger than 256 KiB spool to a `0600` temp file instead of copying over the pipe.
pub const DISK_UPLOAD_THRESHOLD: usize = 256 * 1024;
const MAX_SESSION_UPLOAD_BYTES: usize = 200 << 20; // 200 MiB active quota per session
const MAX_GLOBAL_UPLOAD_BYTES: usize = 512 << 20; // 512 MiB global upload cap across all sessions
const MAX_RATE_LIMIT_KEYS: usize = 4096;

mod config;
mod uploads;

pub use config::{AuthMode, IpNet, ServerConfig};
use config::{REPLAY_CONTEXT_DOMAIN, build_replay_context_key, update_context_field, update_opt_context_field};
pub(crate) use uploads::{new_id, open_secure_temp_file};
use uploads::{create_secure_upload_dir, spool_upload_atomic};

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
    worker_loads: Vec<AtomicUsize>,
    session_worker: Mutex<HashMap<String, usize>>,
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
    upload_dir: PathBuf,
    draining: AtomicBool,
    drain_tx: watch::Sender<bool>,
    pending_drains: watch::Sender<HashSet<String>>,
}

type Joined = (String, bool, Arc<str>, broadcast::Receiver<Arc<str>>);

impl App {
    pub fn starting(count: usize, config: ServerConfig) -> Self {
        Self::pool((0..count).map(|_| None).collect(), config)
    }

    #[cfg(test)]
    pub fn with_config(workers: Vec<ChildStdin>, config: ServerConfig) -> Self {
        Self::pool(workers.into_iter().map(Some).collect(), config)
    }

    fn pool(workers: Vec<Option<ChildStdin>>, mut config: ServerConfig) -> Self {
        assert!(
            !workers.is_empty(),
            "at least one Python worker is required"
        );
        if config.max_sessions == 0 {
            config.max_sessions = 1;
        }
        let worker_loads = (0..workers.len()).map(|_| AtomicUsize::new(0)).collect();
        let local_only = config.local_only;
        let replay_context_key = build_replay_context_key(&config);
        let burst = if config.rate_limit_rps.is_finite() && config.rate_limit_rps > 0.0 {
            ((config.rate_limit_rps * 2.0).ceil() as u64).max(10)
        } else {
            10
        };
        let rate_limiter = KeyedLimiter::new(config.rate_limit_rps, burst, MAX_RATE_LIMIT_KEYS);
        let max_conns = config.max_connections.max(1);
        let upload_dir = create_secure_upload_dir().expect("create hardened upload_dir");
        let (drain_tx, _drain_rx) = watch::channel(false);
        let worker_ready = watch::channel(workers.iter().map(Option::is_some).collect()).0;
        Self {
            local_only,
            config,
            replay_context_key,
            sessions: Mutex::new(HashMap::new()),
            remote: crate::remote::Replies::new(),
            table_cas: Mutex::new(HashMap::new()),
            asset_cas: Mutex::new(HashMap::new()),
            workers: workers.into_iter().map(AsyncMutex::new).collect(),
            worker_ready,
            worker_exits: AtomicU64::new(0),
            app_errors: AtomicU64::new(0),
            worker_loads,
            session_worker: Mutex::new(HashMap::new()),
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
            upload_dir,
            draining: AtomicBool::new(false),
            drain_tx,
            pending_drains: watch::channel(HashSet::new()).0,
        }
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
        let mut map = self
            .session_worker
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        self.worker_ready.send_modify(|ready| ready[idx] = false);
        self.worker_exits.fetch_add(1, Ordering::Relaxed);
        let mut pending = 0;
        map.retain(|sid, worker| {
            if *worker != idx {
                return true;
            }
            self.remote.close_session(sid);
            if let Some(session) = sessions.get_mut(sid) {
                self.release_global_upload(session.clear_uploads());
                if session.prepare_recovery() {
                    pending += 1;
                    return true;
                }
            }
            sessions.remove(sid);
            false
        });
        self.worker_loads[idx].store(pending, Ordering::Relaxed);
    }

    pub async fn restore_attached(&self, idx: usize) -> io::Result<()> {
        let pending: Vec<_> = {
            let sessions = self.sessions();
            let map = self
                .session_worker
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            sessions
                .iter()
                .filter(|(sid, s)| {
                    s.is_attached() && s.waiting_for_worker() && map.get(*sid) == Some(&idx)
                })
                .map(|(sid, _)| sid.clone())
                .collect()
        };
        for sid in pending {
            self.restore_session(idx, &sid).await?;
        }
        Ok(())
    }

    async fn restore_session(&self, idx: usize, sid: &str) -> io::Result<()> {
        // Serialize the transition with Close and new events. An evicted or
        // detached tab must not cause another interpreter to run its script.
        let mut slot = self.workers[idx].lock().await;
        let Some(input) = slot.as_mut() else {
            return Ok(());
        };
        let request = {
            let mut sessions = self.sessions();
            if self.is_draining() || !self.worker_ready.borrow()[idx] {
                return Ok(());
            }
            sessions.get_mut(sid).and_then(Session::start_restore)
        };
        if let Some((origin, state)) = request {
            frames::write(
                input,
                &ToWorker::Restore {
                    sid,
                    // The checkpoint carries replayable URL filters. Never replay
                    // the original URL (e.g. transient OAuth callback parameters).
                    query: &HashMap::new(),
                    user: origin.user.as_ref(),
                    trace_id: origin.trace_id,
                    restore: &state,
                },
            )
            .await?;
        }
        Ok(())
    }

    fn session_routes(&self) -> Vec<(String, usize)> {
        let sessions = self.sessions();
        let map = self
            .session_worker
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        sessions
            .iter()
            .filter(|(_, s)| !s.waiting_for_worker())
            .map(|(sid, _)| (sid.clone(), map.get(sid).copied().unwrap_or(0)))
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

    fn worker_for(&self, sid: &str) -> usize {
        self.session_worker
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .get(sid)
            .copied()
            .unwrap_or(0)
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

    fn decrement_worker_load(&self, idx: usize) {
        if let Some(counter) = self.worker_loads.get(idx) {
            let _ = counter.fetch_update(Ordering::Relaxed, Ordering::Relaxed, |cur| {
                Some(cur.saturating_sub(1))
            });
        }
    }

    fn release_global_upload(&self, bytes: usize) {
        if bytes > 0 {
            let _ = self.global_upload_bytes.fetch_update(
                Ordering::Relaxed,
                Ordering::Relaxed,
                |cur| Some(cur.saturating_sub(bytes)),
            );
        }
    }

    pub async fn remote_request(&self, sid: &str, request: Value) -> io::Result<()> {
        self.tell(self.worker_for(sid), &ToWorker::Remote { sid, request })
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
        let Some(input) = slot.as_mut() else {
            return Err(io::Error::new(
                io::ErrorKind::NotConnected,
                "worker unavailable",
            ));
        };
        if blob.is_empty() {
            frames::write(input, message).await
        } else {
            frames::write_with_blob(input, message, blob).await
        }
    }

    /// Look up or decode a table in the global content-addressed store.
    pub fn intern_table(
        &self,
        name: &str,
        blob: Vec<u8>,
    ) -> Result<Arc<Table>, arrow_schema::ArrowError> {
        if let Some(existing) = self
            .table_cas
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .get(name)
            .and_then(Weak::upgrade)
        {
            return Ok(existing);
        }
        // Decode outside the lock so other sessions are never blocked.
        let decoded = Arc::new(Table::from_ipc(blob)?);
        let mut cas = self.table_cas.lock().unwrap_or_else(|p| p.into_inner());
        if let Some(existing) = cas.get(name).and_then(Weak::upgrade) {
            return Ok(existing);
        }
        cas.insert(name.to_owned(), Arc::downgrade(&decoded));
        Ok(decoded)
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
    pub async fn join(
        &self,
        wanted: Option<String>,
        query: HashMap<String, Vec<String>>,
        user: Option<UserInfo>,
        trace_id: Option<String>,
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
                    // A role/identity change needs a fresh Python session, never the
                    // previous viewer's snapshot, cached resources or checkpoint.
                    if self.config.auth_mode != AuthMode::None && session.opened.user != user {
                        None
                    } else {
                        if session.waiting_for_worker() {
                            session.opened = OpenContext {
                                user: user.clone(),
                                trace_id: trace_id.clone(),
                                replay_context: replay_context.clone(),
                            };
                        }
                        let sync = session.needs_sync(!query.is_empty());
                        let Some(pair) = session.try_attach(sync) else {
                            return Err(io::Error::new(
                                io::ErrorKind::WouldBlock,
                                "maximum WebSocket connections reached for session",
                            ));
                        };
                        Some((pair, session.waiting_for_worker(), sync))
                    }
                } else {
                    None
                }
            };
            if let Some(((snapshot, updates), waiting, sync)) = attached {
                if waiting
                    && let Err(error) = self
                        .restore_session(self.worker_for(&wanted_sid), &wanted_sid)
                        .await
                {
                    drop(updates);
                    self.leave(&wanted_sid);
                    return Err(error);
                }
                if !waiting
                    && (sync || self.config.cancel_on_disconnect)
                    && let Err(error) = self.resume(&wanted_sid, sync.then_some(&query)).await
                {
                    drop(updates);
                    self.leave(&wanted_sid);
                    return Err(error);
                }
                return Ok((wanted_sid, true, snapshot, updates));
            }
        }
        let mut evicted: Vec<(String, usize)> = Vec::new();
        let (sid, worker_idx, snapshot, updates) = {
            let mut sessions = self.sessions();
            let mut map = self
                .session_worker
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            while sessions.len() >= self.config.max_sessions {
                let oldest_detached: Option<(String, Instant)> = sessions
                    .iter()
                    .filter_map(|(sid, s)| s.detached_since().map(|t| (sid.clone(), t)))
                    .min_by_key(|(_, t)| *t);
                let Some((victim_sid, _)) = oldest_detached else {
                    return Err(io::Error::new(
                        io::ErrorKind::WouldBlock,
                        "maximum active sessions reached",
                    ));
                };
                if let Some(removed_sess) = sessions.remove(&victim_sid) {
                    self.release_global_upload(removed_sess.upload_bytes());
                }
                let victim_worker = map.remove(&victim_sid).unwrap_or(0);
                self.decrement_worker_load(victim_worker);
                evicted.push((victim_sid, victim_worker));
            }

            let worker_idx = self.pick_least_loaded_worker().ok_or_else(|| {
                io::Error::new(io::ErrorKind::WouldBlock, "no Python worker is ready")
            })?;
            let mut session = Session::with_owner(incoming_owner);
            session.opened = OpenContext {
                user: user.clone(),
                trace_id: trace_id.clone(),
                replay_context,
            };
            let (snapshot, updates) = session.attach();
            sessions.insert(new_sid.clone(), session);
            map.insert(new_sid.clone(), worker_idx);
            self.worker_loads[worker_idx].fetch_add(1, Ordering::Relaxed);
            (new_sid, worker_idx, snapshot, updates)
        };

        for (evicted_sid, evicted_worker) in &evicted {
            self.remote.close_session(evicted_sid);
            if let Err(error) = self
                .tell(*evicted_worker, &ToWorker::Close { sid: evicted_sid })
                .await
            {
                eprintln!("palier: could not close evicted session: {error}");
            }
        }

        if let Err(error) = self
            .tell(
                worker_idx,
                &ToWorker::Open {
                    sid: &sid,
                    query: &query,
                    user: user.as_ref(),
                    trace_id,
                },
            )
            .await
        {
            let mut sessions = self.sessions();
            if let Some(removed) = sessions.remove(&sid) {
                self.release_global_upload(removed.upload_bytes());
                let idx = self
                    .session_worker
                    .lock()
                    .unwrap_or_else(|p| p.into_inner())
                    .remove(&sid)
                    .unwrap_or(worker_idx);
                self.decrement_worker_load(idx);
            }
            return Err(error);
        }

        Ok((sid, false, snapshot, updates))
    }

    pub fn leave(&self, sid: &str) {
        if let Some(session) = self.sessions().get_mut(sid) {
            session.detach();
        }
    }

    /// FinOps cancellation: ask the worker to abort any in-flight run for `sid`.
    pub async fn cancel(&self, sid: &str) {
        self.cancel_requests.fetch_add(1, Ordering::Relaxed);
        let worker_idx = self.worker_for(sid);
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
        if self.with_session(sid, Session::recovering) != Some(false) {
            return Ok(());
        }
        self.tell(self.worker_for(sid), &ToWorker::Resume { sid, values })
            .await
    }

    /// Cancel an active run if `sid` currently has no attached browsers.
    pub async fn cancel_if_detached(&self, sid: &str) {
        // Closing the server's own sockets must not arm a cancellation watchdog.
        if self.is_draining() {
            return;
        }
        let detached = {
            let sessions = self.sessions();
            sessions
                .get(sid)
                .is_some_and(|s| !s.is_attached() && s.has_cancellable_work())
        };
        if detached {
            self.cancel(sid).await;
        }
    }

    /// Detach the browser and cancel in-flight work if configured and no viewers remain.
    #[allow(dead_code)]
    pub async fn leave_and_maybe_cancel(&self, sid: &str) {
        let should_cancel = {
            let mut sessions = self.sessions();
            if let Some(session) = sessions.get_mut(sid) {
                session.detach();
                self.config.cancel_on_disconnect
                    && !session.is_attached()
                    && session.has_cancellable_work()
            } else {
                false
            }
        };
        if should_cancel {
            self.cancel(sid).await;
        }
    }

    #[cfg(test)]
    pub fn snapshot(&self, sid: &str) -> Option<Arc<str>> {
        self.sessions().get(sid).map(Session::snapshot)
    }

    pub fn table(&self, sid: &str, name: &str) -> Option<Arc<Table>> {
        self.sessions().get(sid)?.table(name)
    }

    pub fn asset(&self, sid: &str, name: &str) -> Option<Arc<Asset>> {
        self.sessions().get(sid)?.asset(name)
    }

    pub fn metrics(&self) -> Value {
        let (
            active_sessions,
            detached_sessions,
            total_sessions,
            recovering_sessions,
            checkpoint_bytes,
        ) = {
            let sessions = self.sessions();
            let total = sessions.len();
            let active = sessions.values().filter(|s| s.is_attached()).count();
            let recovering = sessions.values().filter(|s| s.recovering()).count();
            let bytes: usize = sessions.values().map(Session::checkpoint_bytes).sum();
            (active, total - active, total, recovering, bytes)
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
            "active_sessions": active_sessions,
            "active_remote_exports": self.remote.active_exports(),
            "detached_sessions": detached_sessions,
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
        format!(
            "# HELP palier_active_sessions Currently attached WebSocket sessions.\n\
             # TYPE palier_active_sessions gauge\n\
             palier_active_sessions {}\n\
             # HELP palier_active_remote_exports Remote downloads holding an export permit.\n\
             # TYPE palier_active_remote_exports gauge\n\
             palier_active_remote_exports {}\n\
             # HELP palier_detached_sessions Detached sessions retained within TTL.\n\
             # TYPE palier_detached_sessions gauge\n\
             palier_detached_sessions {}\n\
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
            get_u64("active_sessions"),
            get_u64("active_remote_exports"),
            get_u64("detached_sessions"),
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

    pub async fn upload_streamed(
        &self,
        sid: &str,
        id: String,
        name: String,
        mime: String,
        payload: UploadPayload,
    ) -> io::Result<UploadResult> {
        let size = match &payload {
            UploadPayload::Memory(data) => data.len(),
            UploadPayload::File { size, .. } => *size,
        };
        {
            let mut sessions = self.sessions();
            let Some(session) = sessions.get_mut(sid).filter(|s| !s.recovering()) else {
                if let UploadPayload::File { path, .. } = payload {
                    let _ = std::fs::remove_file(path);
                }
                return Ok(UploadResult::NotFound);
            };
            let current_global = self.global_upload_bytes.load(Ordering::Relaxed);
            if current_global.saturating_add(size) > MAX_GLOBAL_UPLOAD_BYTES
                || !session.try_reserve_upload(size, MAX_SESSION_UPLOAD_BYTES)
            {
                if let UploadPayload::File { path, .. } = payload {
                    let _ = std::fs::remove_file(path);
                }
                return Ok(UploadResult::QuotaExceeded);
            }
            self.global_upload_bytes.fetch_add(size, Ordering::Relaxed);
            if let UploadPayload::File { ref path, .. } = payload {
                session.add_upload_file(id.clone(), path.clone());
            }
        }
        let worker_idx = self.worker_for(sid);
        match payload {
            UploadPayload::File { path, .. } => {
                let path_str = path.to_string_lossy().into_owned();
                if let Err(error) = self
                    .tell(
                        worker_idx,
                        &ToWorker::Upload {
                            sid,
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
                            sid,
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
        let control = ToWorker::ChatStop {
            sid,
            conversation,
            run,
        };
        if let Err(error) = self.tell(self.worker_for(sid), &control).await {
            eprintln!("palier: the Python worker is not answering: {error}");
        }
    }

    pub async fn send_events(&self, sid: &str, values: Value, trace_id: Option<String>) {
        if self.with_session(sid, |session| {
            if session.recovering() {
                session.toast(
                    "Reconnecting. This change was not submitted; try again when ready.".into(),
                    None,
                );
                return false;
            }
            true
        }) != Some(true)
        {
            return;
        }
        let worker_idx = self.worker_for(sid);
        if let Err(error) = self
            .tell(
                worker_idx,
                &ToWorker::Events {
                    sid,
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
        &self,
        idx: usize,
        output: R,
    ) -> io::Result<()> {
        let mut output = BufReader::new(output);
        while let Some((message, blob)) = frames::read(&mut output).await? {
            match message {
                FromWorker::Invalidate => {
                    // Finish the broadcast before forwarding the next run-complete
                    // frame. The receiving workers clear locally, without echoing.
                    for peer in 0..self.workers.len() {
                        let ready = self.worker_ready.borrow()[peer];
                        if peer != idx
                            && ready
                            && let Err(err) =
                                self.tell(peer, &ToWorker::Invalidate { sid: "*" }).await
                        {
                            eprintln!("palier: cache invalidation for worker {peer} failed: {err}");
                        }
                    }
                }
                FromWorker::Chat { sid, event } => {
                    if let Some(chat) = self.with_session(&sid, |s| s.chat.clone()) {
                        chat.publish(event);
                    }
                }
                FromWorker::Remote { sid, id, params } => {
                    self.remote.complete(&sid, &id, params, blob);
                }
                FromWorker::AppError => {
                    self.app_errors.fetch_add(1, Ordering::Relaxed);
                }
                FromWorker::Ready => return Err(io::Error::other("duplicate worker greeting")),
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
                        self.cancel_if_detached(&sid).await;
                    }
                }
            }
        }
        Ok(())
    }

    pub(crate) fn apply(&self, message: FromWorker, blob: Vec<u8>) {
        // Decoding a table can be slow: intern/decode before taking the sessions lock.
        if let FromWorker::Table { sid, name } = message {
            match self.intern_table(&name, blob) {
                Ok(table) => {
                    if let Some(session) = self.sessions().get_mut(&sid) {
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
            let source = self
                .sessions()
                .get(&sid)
                .and_then(|s| s.slice_source(&previous, &base));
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
            if let Some(session) = self.sessions().get_mut(&sid) {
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
                    data: blob,
                },
            );
            if let Some(session) = self.sessions().get_mut(&sid) {
                session.add_asset(name, asset);
            }
            return;
        }
        let mut sessions = self.sessions();
        match message {
            FromWorker::Drained { sid } => {
                self.pending_drains
                    .send_if_modified(|pending| pending.remove(&sid) && pending.is_empty());
            }
            FromWorker::Chat { .. } => unreachable!("chat is handled outside the session map lock"),
            FromWorker::Set {
                sid,
                id,
                parent,
                order,
                kind,
                widget,
                props,
            } => {
                if let Some(session) = sessions.get_mut(&sid) {
                    session.set(id, parent, order, kind, widget, props);
                }
            }
            FromWorker::Del { sid, id } => {
                if let Some(session) = sessions.get_mut(&sid) {
                    session.delete(&id)
                }
            }
            FromWorker::Page { sid, rest } => {
                if let Some(session) = sessions.get_mut(&sid) {
                    session.set_page(rest)
                }
            }
            FromWorker::Checkpoint { sid, state } => {
                if let Some(session) = sessions.get_mut(&sid) {
                    session.checkpoint(state);
                }
            }
            FromWorker::Reset { sid } => {
                if let Some(session) = sessions.get_mut(&sid) {
                    self.release_global_upload(session.clear_uploads());
                    session.reset_screen();
                }
            }
            FromWorker::Run { sid, rest } => {
                if rest.get("busy").and_then(Value::as_bool) == Some(false) {
                    self.total_runs.fetch_add(1, Ordering::Relaxed);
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
                if let Some(session) = sessions.get_mut(&sid) {
                    session.set_run(rest)
                }
            }
            FromWorker::Query { sid, params } => {
                if let Some(session) = sessions.get_mut(&sid) {
                    session.set_query(params)
                }
            }
            FromWorker::Toast { sid, body, icon } => {
                if let Some(session) = sessions.get(&sid) {
                    session.toast(body, icon)
                }
            }
            FromWorker::UploadFreed {
                sid,
                bytes,
                file_id,
                file_ids,
            } => {
                let mut paths_to_remove = Vec::new();
                if let Some(session) = sessions.get_mut(&sid) {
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
            FromWorker::Remote { .. }
            | FromWorker::AppError
            | FromWorker::Ready
            | FromWorker::Invalidate => {
                unreachable!("worker control frame")
            }
        }
    }

    /// Forget sessions nobody came back to, cancel timed-out runs, and prune dead Weak CAS pointers.
    pub async fn sweep(&self) {
        let ttl = self.config.session_ttl;
        let run_timeout = self.config.run_timeout;
        let (gone, timed_out): (Vec<(String, usize)>, Vec<String>) = {
            let mut sessions = self.sessions();
            let mut map = self
                .session_worker
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            let ids: Vec<String> = sessions
                .iter()
                .filter(|(_, session)| session.is_abandoned(ttl))
                .map(|(sid, _)| sid.clone())
                .collect();
            let mut removed = Vec::with_capacity(ids.len());
            for sid in ids {
                self.remote.close_session(&sid);
                if let Some(removed_sess) = sessions.remove(&sid) {
                    self.release_global_upload(removed_sess.upload_bytes());
                }
                let idx = map.remove(&sid).unwrap_or(0);
                self.decrement_worker_load(idx);
                removed.push((sid, idx));
            }
            let mut timed_out = Vec::new();
            if let Some(limit) = run_timeout {
                for (sid, session) in sessions.iter_mut() {
                    if session
                        .run_started_at()
                        .is_some_and(|started| started.elapsed() > limit)
                    {
                        session.clear_run_started_at();
                        timed_out.push(sid.clone());
                    }
                }
            }
            (removed, timed_out)
        };
        for (sid, idx) in &gone {
            if let Err(error) = self.tell(*idx, &ToWorker::Close { sid }).await {
                eprintln!("palier: could not close a session: {error}");
            }
        }
        for sid in &timed_out {
            self.cancel(sid).await;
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

#[cfg(test)]
mod tests;

