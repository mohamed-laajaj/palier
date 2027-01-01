//! `palier-server <host> <port> <python> <app.py>`.
//! Supports `PALIER_WORKERS=N` to run a pool of Python worker processes across CPU cores.

mod app;
mod chat;
mod frames;
mod http;
mod ratelimit;
mod remote;
mod session;
mod tables;

use std::error::Error;
use std::net::IpAddr;
use std::process::Stdio;
use std::sync::Arc;
use std::time::Duration;

use axum::extract::ConnectInfo;
use hyper_util::rt::{TokioIo, TokioTimer};
use hyper_util::service::TowerToHyperService;
use tokio::net::TcpListener;
use tokio::process::{Child, Command};
use tokio::sync::Semaphore;
use tokio::task::JoinSet;

use app::{App, AuthMode, IpNet, ServerConfig};

const HEADER_READ_TIMEOUT: Duration = Duration::from_secs(15);

fn main() -> Result<(), Box<dyn Error>> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()?
        .block_on(serve_main(args))
}

fn env_usize_strict(
    name: &str,
    default: usize,
    min: usize,
    max: usize,
) -> Result<usize, Box<dyn Error>> {
    Ok(env_u64_range_strict(name, default as u64, min as u64, max as u64)? as usize)
}

fn env_u64_strict(name: &str, default: u64, min: u64) -> Result<u64, Box<dyn Error>> {
    env_u64_range_strict(name, default, min, u64::MAX)
}

fn env_f64_nonneg_strict(name: &str, default: f64) -> Result<f64, Box<dyn Error>> {
    match read_env_utf8(name)? {
        None => Ok(default),
        Some(raw) => {
            let trimmed = raw.trim();
            if trimmed.is_empty() {
                return Ok(default);
            }
            let parsed = trimmed
                .parse::<f64>()
                .map_err(|_| format!("invalid {name}={raw:?}; expected finite number >= 0"))?;
            if !parsed.is_finite() || parsed < 0.0 {
                return Err(format!("invalid {name}={raw:?}; expected finite number >= 0").into());
            }
            Ok(parsed)
        }
    }
}

const MAX_CANCEL_GRACE_MS: u64 = 60_000;
const DEFAULT_RESULT_MAX_BYTES: u64 = 2u64 << 30;

const KNOWN_PALIER_ENV_VARS: &[&str] = &[
    "PALIER_AUTH_MODE",
    "PALIER_BASE_PATH",
    "PALIER_CANCEL_GRACE_MS",
    "PALIER_CANCEL_ON_DISCONNECT",
    "PALIER_DETACH_LIVE_S",
    "PALIER_DUCKDB_IDLE_S",
    "PALIER_DUCKDB_MAX_PATHS",
    "PALIER_IPC_BUDGET_BYTES",
    "PALIER_EXPORT_IDLE_MS",
    "PALIER_FRAME_ANCESTORS",
    "PALIER_INSPECT",
    "PALIER_ISOLATED_CHILD",
    "PALIER_ISOLATE_SESSIONS",
    "PALIER_JWKS_FILE",
    "PALIER_JWT_AUDIENCE",
    "PALIER_JWT_ISSUER",
    "PALIER_JWT_LEEWAY_S",
    "PALIER_JWT_REQUIRE_EXP",
    "PALIER_JWT_SECRET",
    "PALIER_MAX_CONNECTIONS",
    "PALIER_MAX_PG_SNAPSHOTS",
    "PALIER_MAX_REMOTE_EXPORTS",
    "PALIER_MAX_REMOTE_PAGES",
    "PALIER_MAX_SESSIONS",
    "PALIER_MAX_SESSIONS_PER_IP",
    "PALIER_MAX_TABLE_BYTES",
    "PALIER_METRICS_TOKEN",
    "PALIER_PREBUILT_SERVER",
    "PALIER_PROXY_SECRET",
    "PALIER_RATE_LIMIT_RPS",
    "PALIER_RESULT_DIR",
    "PALIER_RESULT_MAX_BYTES",
    "PALIER_RUN_TIMEOUT_S",
    "PALIER_RUNNER_THREADS",
    "PALIER_SERVER",
    "PALIER_SESSION_TTL_S",
    "PALIER_SHUTDOWN_GRACE_S",
    "PALIER_STUDIO_ORIGIN",
    "PALIER_STUDIO_ORIGINAL",
    "PALIER_TABLE_SLICES",
    "PALIER_TELEMETRY_LOG",
    "PALIER_TRUSTED_PROXIES",
    "PALIER_WATCH",
    "PALIER_WORKER_CHECKPOINT",
    "PALIER_WORKER_HELLO",
    "PALIER_WORKERS",
    "PALIER_WS_PING_S",
];

struct StartupConfig {
    server: ServerConfig,
    worker_count: usize,
    worker_checkpoint: bool,
    watch: bool,
}

fn parse_u64_range_strict(
    name: &str,
    raw: Option<&str>,
    default: u64,
    min: u64,
    max: u64,
) -> Result<u64, String> {
    match raw {
        None => Ok(default),
        Some(raw) => {
            let trimmed = raw.trim();
            if trimmed.is_empty() {
                return Ok(default);
            }
            let parsed = trimmed.parse::<u64>().map_err(|_| {
                format!("invalid {name}={raw:?}; expected integer in {min}..={max}")
            })?;
            if parsed < min || parsed > max {
                return Err(format!(
                    "invalid {name}={raw:?}; expected integer in {min}..={max}"
                ));
            }
            Ok(parsed)
        }
    }
}

fn read_env_utf8(name: &str) -> Result<Option<String>, Box<dyn Error>> {
    match std::env::var(name) {
        Ok(raw) => Ok(Some(raw)),
        Err(std::env::VarError::NotPresent) => Ok(None),
        Err(std::env::VarError::NotUnicode(_)) => {
            Err(format!("invalid {name}: value is not valid UTF-8").into())
        }
    }
}

fn env_u64_range_strict(
    name: &str,
    default: u64,
    min: u64,
    max: u64,
) -> Result<u64, Box<dyn Error>> {
    let raw = read_env_utf8(name)?;
    Ok(parse_u64_range_strict(
        name,
        raw.as_deref(),
        default,
        min,
        max,
    )?)
}

fn parse_optional_bool_strict(name: &str, raw: Option<&str>) -> Result<Option<bool>, String> {
    match raw {
        None => Ok(None),
        Some(raw) => match raw.trim().to_ascii_lowercase().as_str() {
            "" => Ok(None),
            "0" | "false" | "no" | "off" => Ok(Some(false)),
            "1" | "true" | "yes" | "on" => Ok(Some(true)),
            _ => Err(format!(
                "invalid {name}={raw:?}; expected boolean (0/1, false/true, no/yes, off/on)"
            )),
        },
    }
}

fn parse_bool_strict(name: &str, raw: Option<&str>, default: bool) -> Result<bool, String> {
    Ok(parse_optional_bool_strict(name, raw)?.unwrap_or(default))
}

fn env_optional_bool_strict(name: &str) -> Result<Option<bool>, Box<dyn Error>> {
    let raw = read_env_utf8(name)?;
    Ok(parse_optional_bool_strict(name, raw.as_deref())?)
}

fn env_bool_strict(name: &str, default: bool) -> Result<bool, Box<dyn Error>> {
    let raw = read_env_utf8(name)?;
    Ok(parse_bool_strict(name, raw.as_deref(), default)?)
}

fn resolve_isolation_policy(
    run_timeout: Option<Duration>,
    isolate_sessions: Option<bool>,
) -> Result<bool, String> {
    if run_timeout.is_some() && isolate_sessions == Some(false) {
        return Err(
            "conflicting configuration: PALIER_RUN_TIMEOUT_S (> 0) requires session isolation, \
             but PALIER_ISOLATE_SESSIONS is disabled; unset PALIER_ISOLATE_SESSIONS, \
             pass --isolate-sessions, or set --run-timeout 0"
                .into(),
        );
    }
    Ok(isolate_sessions.unwrap_or(run_timeout.is_some()))
}

fn find_unknown_palier_vars<I>(keys: I) -> Vec<String>
where
    I: IntoIterator<Item = String>,
{
    let mut unknown: Vec<String> = keys
        .into_iter()
        .filter(|key| key.starts_with("PALIER_") && !KNOWN_PALIER_ENV_VARS.contains(&key.as_str()))
        .collect();
    unknown.sort();
    unknown.dedup();
    unknown
}

fn permissive_mode_warnings(config: &ServerConfig) -> Vec<&'static str> {
    let mut warnings = Vec::new();
    if config.auth_mode == AuthMode::None && !config.local_only {
        warnings.push(
            "PALIER_AUTH_MODE=none on a non-loopback address allows unauthenticated network access; \
             set PALIER_AUTH_MODE=jwt or headers behind an authenticated proxy, or bind to 127.0.0.1.",
        );
    }
    if config.auth_mode == AuthMode::Jwt && config.jwks.is_none() && !config.jwt_require_exp {
        warnings.push(
            "PALIER_AUTH_MODE=jwt with HS256 accepts tokens without an 'exp' claim \
             (valid until PALIER_JWT_SECRET rotates); set PALIER_JWT_REQUIRE_EXP=1 to require expiration.",
        );
    }
    if config.auth_mode == AuthMode::Jwt
        && config.jwks.is_none()
        && config
            .jwt_secret
            .as_deref()
            .is_some_and(|secret| secret.len() < 32)
    {
        warnings.push(
            "PALIER_JWT_SECRET is shorter than 32 bytes; use a secret of at least 32 random bytes for HS256.",
        );
    }
    warnings
}

fn load_server_config(local_only: bool) -> Result<StartupConfig, Box<dyn Error>> {
    let max_sessions = env_usize_strict("PALIER_MAX_SESSIONS", 500, 1, 100_000)?;
    let max_sessions_per_ip = env_usize_strict("PALIER_MAX_SESSIONS_PER_IP", 0, 0, 100_000)?;
    let max_connections = env_usize_strict("PALIER_MAX_CONNECTIONS", 2048, 1, 100_000)?;
    let max_table_bytes = env_u64_strict("PALIER_MAX_TABLE_BYTES", 0, 0)? as usize;
    let max_remote_exports = env_usize_strict("PALIER_MAX_REMOTE_EXPORTS", 4, 1, 256)?;
    let max_remote_pages = env_usize_strict("PALIER_MAX_REMOTE_PAGES", 8, 1, 256)?;
    let _max_pg_snapshots = env_usize_strict("PALIER_MAX_PG_SNAPSHOTS", 16, 1, 1024)?;
    let _runner_threads = env_usize_strict("PALIER_RUNNER_THREADS", 0, 0, 64)?;
    env_usize_strict("PALIER_DUCKDB_MAX_PATHS", 16, 1, 1024)?;
    env_usize_strict("PALIER_IPC_BUDGET_BYTES", 67_108_864, 1, 1 << 30)?;
    let _duckdb_idle_s = env_f64_nonneg_strict("PALIER_DUCKDB_IDLE_S", 15.0)?;
    let session_ttl = Duration::from_secs(env_u64_strict("PALIER_SESSION_TTL_S", 600, 1)?);
    let detach_live = Duration::from_secs(env_u64_strict("PALIER_DETACH_LIVE_S", 30, 0)?);
    let ws_ping_interval = Duration::from_secs(env_u64_strict("PALIER_WS_PING_S", 20, 1)?);
    let cancel_on_disconnect = env_bool_strict("PALIER_CANCEL_ON_DISCONNECT", true)?;
    let worker_checkpoint = env_bool_strict("PALIER_WORKER_CHECKPOINT", true)?;
    let watch = env_bool_strict("PALIER_WATCH", local_only)?;
    let _inspect = env_bool_strict("PALIER_INSPECT", false)?;
    let seconds = env_u64_strict("PALIER_RUN_TIMEOUT_S", 0, 0)?;
    let run_timeout = (seconds > 0).then_some(Duration::from_secs(seconds));
    let isolate_sessions = env_optional_bool_strict("PALIER_ISOLATE_SESSIONS")?;
    resolve_isolation_policy(run_timeout, isolate_sessions)?;
    let _cancel_grace_ms =
        env_u64_range_strict("PALIER_CANCEL_GRACE_MS", 2_000, 0, MAX_CANCEL_GRACE_MS)?;
    let _result_max_bytes = env_u64_strict("PALIER_RESULT_MAX_BYTES", DEFAULT_RESULT_MAX_BYTES, 1)?;
    let worker_count = env_usize_strict("PALIER_WORKERS", 1, 1, 32)?;
    let raw_auth = read_env_utf8("PALIER_AUTH_MODE")?.unwrap_or_default();
    let auth_mode = match raw_auth.trim().to_ascii_lowercase().as_str() {
        "" | "none" => AuthMode::None,
        "headers" => AuthMode::Headers,
        "jwt" => AuthMode::Jwt,
        other => {
            return Err(format!(
                "invalid PALIER_AUTH_MODE={other:?}; expected 'none', 'headers', or 'jwt'"
            )
            .into());
        }
    };
    let jwt_secret = std::env::var("PALIER_JWT_SECRET")
        .ok()
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty());
    let jwt_require_exp = env_bool_strict("PALIER_JWT_REQUIRE_EXP", false)?;
    let jwt_leeway_s = env_u64_range_strict("PALIER_JWT_LEEWAY_S", 0, 0, 300)?;
    let setting = |name| {
        std::env::var(name)
            .ok()
            .filter(|value| !value.trim().is_empty())
    };
    let jwks = if let Some(path) = setting("PALIER_JWKS_FILE") {
        let keys: serde_json::Value = serde_json::from_slice(&std::fs::read(path)?)?;
        if keys["keys"].as_array().is_none_or(|set| set.is_empty()) {
            return Err("PALIER_JWKS_FILE requires a non-empty JWKS".into());
        }
        Some(keys)
    } else {
        None
    };
    if auth_mode == AuthMode::Jwt && jwt_secret.is_some() == jwks.is_some() {
        return Err(
            "PALIER_AUTH_MODE=jwt requires exactly one of PALIER_JWT_SECRET or PALIER_JWKS_FILE"
                .into(),
        );
    }
    let base_path = setting("PALIER_BASE_PATH").unwrap_or_default();
    let base_path = base_path.trim_end_matches('/').to_owned();
    if !base_path.is_empty()
        && (!base_path.starts_with('/')
            || base_path[1..].split('/').any(|s| {
                s.is_empty()
                    || !s
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
            }))
    {
        return Err("Invalid PALIER_BASE_PATH; expected /my-app/".into());
    }
    let frame_ancestors = setting("PALIER_FRAME_ANCESTORS");
    if let Some(origins) = &frame_ancestors {
        for origin in origins.split_ascii_whitespace() {
            if origin == "'self'" {
                continue;
            }
            let uri: axum::http::Uri = origin.parse()?;
            if !matches!(uri.scheme_str(), Some("https" | "http"))
                || uri.authority().is_none()
                || uri.path() != "/"
                || uri.query().is_some()
                || origin.contains([';', '*', '@', ',', '#'])
            {
                return Err("Expected explicit iframe parent origins or 'self'".into());
            }
        }
        axum::http::HeaderValue::from_str(origins)?;
    }
    let mut trusted_proxies = Vec::new();
    if let Ok(raw_proxies) = std::env::var("PALIER_TRUSTED_PROXIES") {
        for part in raw_proxies.split(',') {
            let trimmed = part.trim();
            if !trimmed.is_empty() {
                trusted_proxies.push(IpNet::parse(trimmed)?);
            }
        }
    }
    let proxy_secret = std::env::var("PALIER_PROXY_SECRET")
        .ok()
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty());
    if auth_mode == AuthMode::Headers
        && !local_only
        && trusted_proxies.is_empty()
        && proxy_secret.is_none()
    {
        return Err(
            "PALIER_AUTH_MODE=headers on a non-loopback host requires PALIER_TRUSTED_PROXIES or PALIER_PROXY_SECRET"
                .into(),
        );
    }
    let rate_limit_rps = env_f64_nonneg_strict("PALIER_RATE_LIMIT_RPS", 0.0)?;
    let shutdown_grace = Duration::from_secs(env_u64_strict("PALIER_SHUTDOWN_GRACE_S", 5, 1)?);
    let export_idle = Duration::from_millis(env_u64_strict("PALIER_EXPORT_IDLE_MS", 30_000, 1)?);

    let unknown =
        find_unknown_palier_vars(std::env::vars_os().filter_map(|(key, _)| key.into_string().ok()));
    if !unknown.is_empty() {
        eprintln!(
            "palier: warning: unrecognized environment variable(s) (ignored by Palier): {}",
            unknown.join(", ")
        );
    }

    let server = ServerConfig {
        local_only,
        max_sessions,
        max_sessions_per_ip,
        max_connections,
        max_table_bytes,
        max_remote_exports,
        max_remote_pages,
        session_ttl,
        detach_live,
        export_idle,
        ws_ping_interval,
        cancel_on_disconnect,
        run_timeout,
        auth_mode,
        jwt_secret,
        jwks,
        jwt_issuer: setting("PALIER_JWT_ISSUER"),
        jwt_audience: setting("PALIER_JWT_AUDIENCE"),
        jwt_require_exp,
        jwt_leeway_s,
        metrics_token: setting("PALIER_METRICS_TOKEN"),
        base_path,
        frame_ancestors,
        trusted_proxies,
        proxy_secret,
        rate_limit_rps,
        shutdown_grace,
    };
    for warning in permissive_mode_warnings(&server) {
        eprintln!("palier: warning: {warning}");
    }

    Ok(StartupConfig {
        server,
        worker_count,
        worker_checkpoint,
        watch,
    })
}

async fn shutdown_signal() {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };
    #[cfg(unix)]
    let terminate = async {
        match tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()) {
            Ok(mut sig) => {
                sig.recv().await;
            }
            Err(_) => std::future::pending::<()>().await,
        }
    };
    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        _ = ctrl_c => {}
        _ = terminate => {}
    }
}

fn spawn_worker(
    app: &App,
    slot: usize,
    python: &str,
    script: &str,
    worker_checkpoint: bool,
    watch: bool,
) -> std::io::Result<Child> {
    // The Rust supervisor owns the outer directory. A killed interpreter
    // cannot run TemporaryDirectory finalizers, even on a normal shutdown.
    let results = app.upload_dir().join(format!("results-{slot}"));
    std::fs::create_dir_all(&results)?;
    let mut cmd = Command::new(python);
    cmd.env("PALIER_RESULT_DIR", results)
        .args(["-m", "palier.worker", script])
        .env_remove("PALIER_ISOLATED_CHILD")
        // Server authentication secrets stay in the Rust process; workers never need them.
        .env_remove("PALIER_JWT_SECRET")
        .env_remove("PALIER_PROXY_SECRET")
        .env_remove("PALIER_METRICS_TOKEN")
        .env_remove("PALIER_JWKS_FILE")
        .env("PALIER_WORKER_HELLO", "1")
        .env("PALIER_TABLE_SLICES", "1")
        .env("PALIER_WATCH", if watch { "1" } else { "0" })
        .env(
            "PALIER_WORKER_CHECKPOINT",
            if worker_checkpoint { "1" } else { "0" },
        )
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .kill_on_drop(true);
    if app.config.local_only && app.config.auth_mode == AuthMode::None {
        cmd.env("_PALIER_LOCAL_TERMINAL", "1");
    } else {
        cmd.env_remove("_PALIER_LOCAL_TERMINAL");
    }
    cmd.spawn()
}

async fn run_worker(app: &Arc<App>, slot: usize, child: &mut Child) -> std::io::Result<()> {
    let input = child
        .stdin
        .take()
        .ok_or_else(|| std::io::Error::other("no worker stdin"))?;
    let mut output = child
        .stdout
        .take()
        .ok_or_else(|| std::io::Error::other("no worker stdout"))?;
    let greeting = tokio::time::timeout(Duration::from_secs(30), frames::read(&mut output))
        .await
        .map_err(|_| std::io::Error::other("Python worker did not initialize in time"))??;
    if !matches!(greeting, Some((frames::FromWorker::Ready, _))) {
        return Err(std::io::Error::other("Python worker failed to initialize"));
    }
    app.install_worker(slot, input).await;
    // Drain stdout while sending recovery frames. Both streams are bounded
    // pipes and a restoration may itself produce large data frames.
    tokio::try_join!(app.restore_attached(slot), app.follow_worker(slot, output))?;
    Ok(())
}

/// A failed reader, malformed frame or dead interpreter must not stop unrelated
/// sessions. A bounded backoff also prevents a broken script from spinning.
async fn supervise(
    app: Arc<App>,
    slot: usize,
    mut child: Child,
    python: String,
    script: String,
    worker_checkpoint: bool,
    watch: bool,
) {
    let min_delay = Duration::from_millis(100);
    let mut delay = min_delay;
    loop {
        let start = std::time::Instant::now();
        let result = run_worker(&app, slot, &mut child).await;
        if app.is_draining() {
            let _ = child.wait().await;
            return;
        }
        app.worker_lost(slot);
        match result {
            Ok(()) => eprintln!("palier: worker {slot} stopped; restarting"),
            Err(err) => eprintln!("palier: worker {slot} failed: {err}; restarting"),
        }
        let _ = child.kill().await;
        let results = app.upload_dir().join(format!("results-{slot}"));
        let _ = tokio::task::spawn_blocking(move || std::fs::remove_dir_all(results)).await;
        if start.elapsed() >= Duration::from_secs(30) {
            delay = min_delay;
        }
        loop {
            tokio::time::sleep(delay).await;
            if app.is_draining() {
                return;
            }
            delay = (delay * 2).min(Duration::from_secs(10));
            match spawn_worker(&app, slot, &python, &script, worker_checkpoint, watch) {
                Ok(replacement) => {
                    child = replacement;
                    break;
                }
                Err(err) => eprintln!("palier: cannot restart worker {slot}: {err}"),
            }
        }
    }
}

async fn serve_http(
    listener: TcpListener,
    app: Arc<App>,
    mut graceful_rx: tokio::sync::oneshot::Receiver<()>,
) -> std::io::Result<()> {
    let router = http::router(app.clone());
    // Reserve extra accept headroom beyond max_connections so /health and /ready
    // remain reachable even when all application connection slots are busy.
    let accept_permits = Arc::new(Semaphore::new(
        app.config.max_connections.saturating_add(256),
    ));
    let (active_tx, mut active_rx) = tokio::sync::mpsc::channel::<()>(1);
    let mut http1 = hyper::server::conn::http1::Builder::new();
    http1
        .timer(TokioTimer::new())
        .header_read_timeout(HEADER_READ_TIMEOUT);

    loop {
        let accepted = tokio::select! {
            _ = &mut graceful_rx => {
                app.begin_drain();
                break;
            }
            res = listener.accept() => res,
        };
        let (stream, peer_addr) = match accepted {
            Ok(pair) => pair,
            Err(err) => {
                if matches!(
                    err.kind(),
                    std::io::ErrorKind::ConnectionAborted
                        | std::io::ErrorKind::ConnectionReset
                        | std::io::ErrorKind::Interrupted
                ) {
                    continue;
                }
                // Back off briefly on transient fd exhaustion instead of hot-looping.
                tokio::time::sleep(Duration::from_millis(50)).await;
                continue;
            }
        };
        let Ok(permit) = Arc::clone(&accept_permits).try_acquire_owned() else {
            drop(stream);
            continue;
        };
        let _ = stream.set_nodelay(true);
        let io = TokioIo::new(stream);
        let service = TowerToHyperService::new(
            router
                .clone()
                .layer(axum::Extension(ConnectInfo(peer_addr))),
        );
        let mut conn_shutdown = app.shutdown_watch();
        let conn_guard = active_tx.clone();
        let http1_conn = http1.clone();
        tokio::spawn(async move {
            let _permit = permit;
            let _guard = conn_guard;
            let mut conn = std::pin::pin!(http1_conn.serve_connection(io, service).with_upgrades());
            tokio::select! {
                _ = conn.as_mut() => {}
                _ = conn_shutdown.changed() => {
                    conn.as_mut().graceful_shutdown();
                    let _ = conn.await;
                }
            }
        });
    }
    drop(active_tx);
    let _ = active_rx.recv().await;
    Ok(())
}

async fn serve_main(args: Vec<String>) -> Result<(), Box<dyn Error>> {
    let [host, port, python, script] = args.as_slice() else {
        return Err("usage: palier-server <host> <port> <python> <app.py>".into());
    };
    let address: IpAddr = host.parse()?;
    let startup = load_server_config(address.is_loopback())?;
    let port: u16 = port.parse()?;
    let listener = match TcpListener::bind((address, port)).await {
        Ok(listener) => listener,
        Err(err) if err.kind() == std::io::ErrorKind::AddrInUse => {
            return Err(format!(
                "port {port} on {address} is already in use (AddrInUse). \
                 Stop the process using this port or pass --port <other> to palier run."
            )
            .into());
        }
        Err(err) => return Err(err.into()),
    };
    let worker_count = startup.worker_count;
    let worker_checkpoint = startup.worker_checkpoint;
    let watch = startup.watch;
    let shutdown_grace = startup.server.shutdown_grace;
    let app = Arc::new(App::try_starting(worker_count, startup.server)?);
    let mut workers = JoinSet::new();
    for slot in 0..worker_count {
        let child = spawn_worker(&app, slot, python, script, worker_checkpoint, watch)?;
        workers.spawn(supervise(
            app.clone(),
            slot,
            child,
            python.clone(),
            script.clone(),
            worker_checkpoint,
            watch,
        ));
    }

    let sweeper = app.clone();
    let mut sweeper_shutdown = app.shutdown_watch();
    let mut sweep_every =
        Duration::from_secs(30).min((app.config.session_ttl / 2).max(Duration::from_secs(1)));
    if !app.config.detach_live.is_zero() && app.config.detach_live < app.config.session_ttl {
        sweep_every = sweep_every.min((app.config.detach_live / 2).max(Duration::from_millis(250)));
    }
    if let Some(timeout) = app.config.run_timeout {
        // Detect a blocked interpreter promptly; a 30 s sweep interval would
        // otherwise dwarf the cancellation grace on long runs.
        sweep_every = sweep_every
            .min((timeout / 10).clamp(Duration::from_millis(100), Duration::from_secs(1)));
    }
    let sweeper_handle = tokio::spawn(async move {
        loop {
            tokio::select! {
                _ = tokio::time::sleep(sweep_every) => sweeper.sweep().await,
                _ = sweeper_shutdown.changed() => break,
            }
        }
    });

    if worker_count > 1 {
        println!(
            "  palier: http://{}{}/ ({worker_count} workers)",
            listener.local_addr()?,
            app.config.base_path
        );
    } else {
        println!(
            "  palier: http://{}{}/",
            listener.local_addr()?,
            app.config.base_path
        );
    }

    let (graceful_tx, graceful_rx) = tokio::sync::oneshot::channel::<()>();
    let drain_app = app.clone();
    let mut server_task = tokio::spawn(serve_http(listener, drain_app, graceful_rx));

    let mut exit_err: Option<Box<dyn Error>> = None;
    tokio::select! {
        served = &mut server_task => {
            match served {
                Ok(Ok(())) => {}
                Ok(Err(err)) => exit_err = Some(err.into()),
                Err(err) => exit_err = Some(err.into()),
            }
        }
        // A supervisor exits normally only during drain. Worker process failures
        // are handled *inside* the supervisor and never reach this branch.
        Some(Err(error)) = workers.join_next() => exit_err = Some(error.into()),
        _ = shutdown_signal() => {}
    }

    // Flip /ready to 503, reject new WebSockets, notify active WebSockets, and drain HTTP.
    app.begin_drain();
    let _ = graceful_tx.send(());
    sweeper_handle.abort();
    let _ = sweeper_handle.await;
    let graceful = async {
        // HTTP and the command fences share one grace period. Neither an
        // older worker nor a stalled interpreter can hold shutdown forever.
        let http = async {
            if !server_task.is_finished() {
                match tokio::time::timeout(shutdown_grace, &mut server_task).await {
                    Ok(Ok(Err(err))) if exit_err.is_none() => exit_err = Some(err.into()),
                    Ok(Err(err)) if exit_err.is_none() => exit_err = Some(err.into()),
                    Ok(_) => {}
                    Err(_) => {
                        server_task.abort();
                        let _ = (&mut server_task).await;
                    }
                }
            }
        };
        let commands = async {
            if tokio::time::timeout(shutdown_grace, app.drain_commands())
                .await
                .is_err()
            {
                eprintln!(
                    "palier: shutdown grace expired; pending command outcomes unknown. Check application receipts before retrying."
                );
            }
        };
        tokio::join!(http, commands);
        // Keep the existing, separately bounded worker cleanup period.
        let _ = tokio::time::timeout(shutdown_grace, async {
            app.close_all_sessions().await;
            while workers.join_next().await.is_some() {}
        })
        .await;
    };
    tokio::select! {
        _ = graceful => {}
        _ = shutdown_signal() => {
            server_task.abort();
            eprintln!("palier: forced shutdown; pending command outcomes unknown. Check application receipts before retrying.");
        }
    }
    workers.abort_all();
    while workers.join_next().await.is_some() {}
    drop(app);

    if let Some(err) = exit_err {
        return Err(err);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strict_booleans_reject_unknown_tokens_and_preserve_defaults() {
        assert!(parse_bool_strict("PALIER_WATCH", None, true).unwrap());
        assert!(parse_bool_strict("PALIER_WATCH", Some("   "), true).unwrap());
        for token in ["1", "true", "TRUE", "yes", "on"] {
            assert!(parse_bool_strict("PALIER_WATCH", Some(token), false).unwrap());
        }
        for token in ["0", "false", "FALSE", "no", "off"] {
            assert!(!parse_bool_strict("PALIER_WATCH", Some(token), true).unwrap());
        }
        for bad in ["enabled", "disabled", "beaucoup", "2"] {
            let err =
                parse_bool_strict("PALIER_CANCEL_ON_DISCONNECT", Some(bad), true).unwrap_err();
            assert!(err.contains("PALIER_CANCEL_ON_DISCONNECT"), "{err}");
        }
    }

    #[test]
    fn strict_grace_range_rejects_invalid_negative_and_overflow() {
        assert_eq!(
            parse_u64_range_strict(
                "PALIER_CANCEL_GRACE_MS",
                None,
                2_000,
                0,
                MAX_CANCEL_GRACE_MS
            )
            .unwrap(),
            2_000
        );
        assert_eq!(
            parse_u64_range_strict(
                "PALIER_CANCEL_GRACE_MS",
                Some(""),
                2_000,
                0,
                MAX_CANCEL_GRACE_MS
            )
            .unwrap(),
            2_000
        );
        assert_eq!(
            parse_u64_range_strict(
                "PALIER_CANCEL_GRACE_MS",
                Some("0"),
                2_000,
                0,
                MAX_CANCEL_GRACE_MS
            )
            .unwrap(),
            0
        );
        assert_eq!(
            parse_u64_range_strict(
                "PALIER_CANCEL_GRACE_MS",
                Some("60000"),
                2_000,
                0,
                MAX_CANCEL_GRACE_MS
            )
            .unwrap(),
            60_000
        );
        for bad in ["beaucoup", "-1", "1.5", "60001"] {
            let err = parse_u64_range_strict(
                "PALIER_CANCEL_GRACE_MS",
                Some(bad),
                2_000,
                0,
                MAX_CANCEL_GRACE_MS,
            )
            .unwrap_err();
            assert!(err.contains("PALIER_CANCEL_GRACE_MS"), "{err}");
        }
    }

    #[test]
    fn isolation_policy_rejects_positive_timeout_with_explicit_opt_out() {
        assert!(!resolve_isolation_policy(None, None).unwrap());
        assert!(!resolve_isolation_policy(None, Some(false)).unwrap());
        assert!(resolve_isolation_policy(None, Some(true)).unwrap());
        assert!(resolve_isolation_policy(Some(Duration::from_secs(5)), None).unwrap());
        assert!(resolve_isolation_policy(Some(Duration::from_secs(5)), Some(true)).unwrap());
        let err = resolve_isolation_policy(Some(Duration::from_secs(5)), Some(false)).unwrap_err();
        assert!(
            err.contains("PALIER_RUN_TIMEOUT_S") && err.contains("PALIER_ISOLATE_SESSIONS"),
            "{err}"
        );
    }

    #[test]
    fn unknown_palier_vars_report_names_only_and_ignore_known_or_other_prefixes() {
        let found = find_unknown_palier_vars([
            "PATH".to_owned(),
            "PALIER_MAX_SESSIONS".to_owned(),
            "PALIER_JWT_REQUIRE_EXP".to_owned(),
            "PALIER_MAX_SESSION".to_owned(),
            "PALIER_APP_DSN".to_owned(),
            "PALIER_ISOLATED_CHILD".to_owned(),
            "PALIER_MAX_SESSION".to_owned(),
        ]);
        assert_eq!(
            found,
            vec!["PALIER_APP_DSN".to_owned(), "PALIER_MAX_SESSION".to_owned()]
        );
    }

    #[test]
    fn permissive_mode_warnings_cover_exposed_none_and_hs256_without_require_exp() {
        // Loopback none stays quiet.
        let local_none = ServerConfig {
            local_only: true,
            auth_mode: AuthMode::None,
            ..Default::default()
        };
        assert!(permissive_mode_warnings(&local_none).is_empty());

        // Non-loopback none warns explicitly without leaking secrets.
        let exposed_none = ServerConfig {
            local_only: false,
            auth_mode: AuthMode::None,
            ..Default::default()
        };
        let w_none = permissive_mode_warnings(&exposed_none);
        assert_eq!(w_none.len(), 1);
        assert!(w_none[0].contains("PALIER_AUTH_MODE=none") && w_none[0].contains("non-loopback"));

        // HS256 without PALIER_JWT_REQUIRE_EXP warns without exposing the secret value.
        let secret = "synthetic-hs256-secret-never-logged";
        let hs_default = ServerConfig {
            local_only: false,
            auth_mode: AuthMode::Jwt,
            jwt_secret: Some(secret.into()),
            jwt_require_exp: false,
            ..Default::default()
        };
        let w_hs = permissive_mode_warnings(&hs_default);
        assert_eq!(w_hs.len(), 1);
        assert!(w_hs[0].contains("HS256") && w_hs[0].contains("PALIER_JWT_REQUIRE_EXP=1"));
        assert!(!w_hs[0].contains(secret));

        // HS256 with PALIER_JWT_REQUIRE_EXP=1 stays quiet.
        let hs_strict = ServerConfig {
            jwt_require_exp: true,
            ..hs_default
        };
        assert!(permissive_mode_warnings(&hs_strict).is_empty());

        // RS256 / JWKS always requires exp and emits no HS256 warning.
        let rs_cfg = ServerConfig {
            local_only: false,
            auth_mode: AuthMode::Jwt,
            jwks: Some(serde_json::json!({"keys": [{"kty": "RSA", "kid": "k1"}]})),
            jwt_require_exp: false,
            ..Default::default()
        };
        assert!(permissive_mode_warnings(&rs_cfg).is_empty());

        // Headers mode on non-loopback with trusted proxy/secret emits no permissive warning.
        let hdr_cfg = ServerConfig {
            local_only: false,
            auth_mode: AuthMode::Headers,
            proxy_secret: Some("synthetic-proxy-secret".into()),
            ..Default::default()
        };
        assert!(permissive_mode_warnings(&hdr_cfg).is_empty());

        // Short HS256 secret (< 32 bytes) warns without exposing the secret.
        let short_secret = "too-short-secret";
        let short_cfg = ServerConfig {
            local_only: false,
            auth_mode: AuthMode::Jwt,
            jwt_secret: Some(short_secret.into()),
            jwt_require_exp: true,
            ..Default::default()
        };
        let w_short = permissive_mode_warnings(&short_cfg);
        assert_eq!(w_short.len(), 1);
        assert!(w_short[0].contains("32 bytes"));
        assert!(!w_short[0].contains(short_secret));
    }
}
