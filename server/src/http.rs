//! Routes: the page, its assets, the WebSocket, uploads, downloads, metrics and table pages.

use std::collections::HashMap;
use std::fmt::Write as _;
use std::io::{self, Write};
use std::net::{IpAddr, SocketAddr};
use std::path::PathBuf;
use std::pin::Pin;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use axum::body::{Body, BodyDataStream, Bytes};
use axum::extract::connect_info::ConnectInfo;
use axum::extract::ws::{CloseFrame, Message, WebSocket, WebSocketUpgrade};
use axum::extract::{DefaultBodyLimit, Extension, Path, Query, Request, State};
use axum::http::{HeaderMap, HeaderName, HeaderValue, StatusCode, header};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use base64::Engine as _;
use flate2::Compression;
use flate2::write::GzEncoder;
use futures_util::{Sink, SinkExt, Stream, StreamExt};
use ring::hmac;
use serde::Deserialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use tokio::sync::broadcast::error::RecvError;
use tokio::sync::{OwnedSemaphorePermit, broadcast};

#[derive(Clone, Copy)]
struct PeerIp(Option<IpAddr>);

#[derive(Clone)]
struct ConnPermit(Arc<Mutex<Option<OwnedSemaphorePermit>>>);

impl ConnPermit {
    fn new(permit: OwnedSemaphorePermit) -> Self {
        Self(Arc::new(Mutex::new(Some(permit))))
    }

    fn take(&self) -> Option<OwnedSemaphorePermit> {
        self.0.lock().unwrap_or_else(|p| p.into_inner()).take()
    }
}

#[derive(Clone)]
struct RequestTrace {
    trace_id: String,
}

use crate::app::{
    App, AuthMode, DISK_UPLOAD_THRESHOLD, ServerConfig, UploadPayload, UploadResult,
    open_secure_temp_file,
};
use crate::frames::UserInfo;
use crate::session::Session;
use crate::tables::{Order, TableExport, TableFilter};

const MAX_MESSAGE: usize = 1 << 20;
const MAX_UPLOAD: usize = 100 << 20;
const WS_CLOSE_TOKEN_EXPIRED: u16 = 4401;
const MAX_EXPIRY_STEP: Duration = Duration::from_secs(86_400);
const POLICY: &str = "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; \
    img-src 'self' data: blob: https: http:; font-src 'self'; connect-src 'self'; \
    base-uri 'none'; form-action 'none'; frame-ancestors 'none'";

const PAGE: &str = include_str!("../web/index.html");
const CACHE_REVALIDATE: &str = "public, max-age=0, must-revalidate";
const CACHE_IMMUTABLE: &str = "public, max-age=31536000, immutable";
const HEADER_TRACEPARENT: HeaderName = HeaderName::from_static("traceparent");
const HEADER_REQUEST_ID: HeaderName = HeaderName::from_static("x-request-id");
const HEADER_ARROW_ROWS: HeaderName = HeaderName::from_static("x-arrow-rows");
const HEADER_ARROW_MORSELS: HeaderName = HeaderName::from_static("x-arrow-morsels");
const HEADER_SESSION_ID: HeaderName = HeaderName::from_static("x-palier-session");
const HEADER_SESSION_MISMATCH: HeaderName = HeaderName::from_static("x-palier-session-mismatch");
const CACHE_NO_STORE: &str = "no-store";

pub fn router(app: Arc<App>) -> Router {
    let prefix = app.config.base_path.clone();
    let routes = Router::new()
        .route(
            "/",
            get(|h: HeaderMap, State(app): State<Arc<App>>| async move {
                prefixed_asset(h, "text/html", PAGE, &app.config.base_path)
            }),
        )
        .route(
            "/style.css",
            get(|h: HeaderMap, State(app): State<Arc<App>>| async move {
                prefixed_asset(
                    h,
                    "text/css",
                    include_str!("../web/style.css"),
                    &app.config.base_path,
                )
            }),
        )
        .route(
            "/chat.js",
            get(|h: HeaderMap| {
                asset_with_headers(h, "text/javascript", include_str!("../web/chat.js"))
            }),
        )
        .route(
            "/chat_text.js",
            get(|h: HeaderMap| {
                asset_with_headers(h, "text/javascript", include_str!("../web/chat_text.js"))
            }),
        )
        .route(
            "/chat_input.js",
            get(|h: HeaderMap| {
                asset_with_headers(h, "text/javascript", include_str!("../web/chat_input.js"))
            }),
        )
        .route(
            "/chat_history.js",
            get(|h: HeaderMap| {
                asset_with_headers(h, "text/javascript", include_str!("../web/chat_history.js"))
            }),
        )
        .route(
            "/native.js",
            get(|h: HeaderMap| {
                asset_with_headers(h, "text/javascript", include_str!("../web/native.js"))
            }),
        )
        .route(
            "/app.js",
            get(|h: HeaderMap| {
                asset_with_headers(h, "text/javascript", include_str!("../web/app.js"))
            }),
        )
        .route(
            "/widgets.js",
            get(|h: HeaderMap| {
                asset_with_headers(h, "text/javascript", include_str!("../web/widgets.js"))
            }),
        )
        .route(
            "/chart.js",
            get(|h: HeaderMap| {
                asset_with_headers(h, "text/javascript", include_str!("../web/chart.js"))
            }),
        )
        .route(
            "/analysis.js",
            get(|h: HeaderMap| {
                asset_with_headers(h, "text/javascript", include_str!("../web/analysis.js"))
            }),
        )
        .route(
            "/chart_tools.js",
            get(|h: HeaderMap| {
                asset_with_headers(h, "text/javascript", include_str!("../web/chart_tools.js"))
            }),
        )
        .route(
            "/plot_adapter.js",
            get(|h: HeaderMap| {
                asset_with_headers(h, "text/javascript", include_str!("../web/plot_adapter.js"))
            }),
        )
        .route(
            "/table.js",
            get(|h: HeaderMap| {
                asset_with_headers(h, "text/javascript", include_str!("../web/table.js"))
            }),
        )
        .route(
            "/dom.js",
            get(|h: HeaderMap| {
                asset_with_headers(h, "text/javascript", include_str!("../web/dom.js"))
            }),
        )
        .route(
            "/layout.js",
            get(|h: HeaderMap| {
                asset_with_headers(h, "text/javascript", include_str!("../web/layout.js"))
            }),
        )
        .route(
            "/theme.js",
            get(|h: HeaderMap| {
                asset_with_headers(h, "text/javascript", include_str!("../web/theme.js"))
            }),
        )
        .route(
            "/a11y.js",
            get(|h: HeaderMap| {
                asset_with_headers(h, "text/javascript", include_str!("../web/a11y.js"))
            }),
        )
        .route(
            "/fonts/geist.woff2",
            get(|h: HeaderMap| font(h, include_bytes!("../web/fonts/geist.woff2"))),
        )
        .route(
            "/fonts/geist-mono.woff2",
            get(|h: HeaderMap| font(h, include_bytes!("../web/fonts/geist-mono.woff2"))),
        )
        .route("/health", get(|| async { "ok" }))
        .route("/ready", get(ready))
        .route("/metrics", get(metrics))
        .route("/table/{sid}/{name}", get(table_page))
        .route("/table/{sid}/{name}/export", get(table_export))
        .route("/table/{sid}/{name}/arrow", get(table_arrow))
        .route("/asset/{sid}/{name}", get(session_asset))
        .route(
            "/upload/{sid}",
            post(upload_file).layer(DefaultBodyLimit::disable()),
        )
        .route("/session-check", get(session_check))
        .route("/ws", get(connect))
        .layer(middleware::from_fn_with_state(app.clone(), check_host))
        .with_state(app);
    if prefix.is_empty() {
        return routes;
    }
    let base = format!("{prefix}/");
    Router::new().nest(&base, routes).route(
        &prefix,
        get(move |uri: axum::http::Uri| async move {
            let suffix = uri.query().map(|q| format!("?{q}")).unwrap_or_default();
            axum::response::Redirect::temporary(&format!("{base}{suffix}"))
        }),
    )
}

fn prefixed_asset(h: HeaderMap, kind: &str, body: &str, prefix: &str) -> Response {
    // Rewrite only absolute resource URLs. Replacing all quote-slash pairs
    // also corrupts self-closing SVG elements in the page shell.
    let bytes = Bytes::from(
        body.replace("href=\"/", &format!("href=\"{prefix}/"))
            .replace("src=\"/", &format!("src=\"{prefix}/"))
            .replace("url(\"/", &format!("url(\"{prefix}/")),
    );
    cached_response(
        &h,
        format!("{kind}; charset=utf-8"),
        CACHE_REVALIDATE,
        &bytes,
        || Body::from(bytes.clone()),
    )
}

async fn ready(State(app): State<Arc<App>>) -> Response {
    if app.is_draining() || app.ready_workers() == 0 {
        (
            StatusCode::SERVICE_UNAVAILABLE,
            [(header::RETRY_AFTER, "5")],
            if app.is_draining() {
                "draining"
            } else {
                "no Python worker is ready"
            },
        )
            .into_response()
    } else {
        (StatusCode::OK, "ready").into_response()
    }
}

async fn metrics(
    State(app): State<Arc<App>>,
    headers: HeaderMap,
    Query(params): Query<HashMap<String, String>>,
    Extension(PeerIp(ip)): Extension<PeerIp>,
) -> Response {
    let permitted = if let Some(token) = &app.config.metrics_token {
        headers
            .get(header::AUTHORIZATION)
            .is_some_and(|v| ct_eq(v.as_bytes(), format!("Bearer {token}").as_bytes()))
    } else {
        ip.is_some_and(|ip| ip.is_loopback())
            && !headers.contains_key("forwarded")
            && !headers.contains_key("x-forwarded-for")
            && !headers.contains_key("x-real-ip")
            && !headers.contains_key("cf-connecting-ip")
            && !headers.contains_key("true-client-ip")
            && !headers.contains_key("x-forwarded-host")
            && !headers.contains_key("x-forwarded-proto")
    };
    if !permitted {
        return StatusCode::FORBIDDEN.into_response();
    }
    let wants_prom = params
        .get("format")
        .is_some_and(|f| f.eq_ignore_ascii_case("prometheus"))
        || headers
            .get(header::ACCEPT)
            .and_then(|v| v.to_str().ok())
            .is_some_and(|accept| {
                let lower = accept.to_ascii_lowercase();
                lower.contains("text/plain") || lower.contains("openmetrics")
            });
    if wants_prom {
        let mut resp_headers = HeaderMap::new();
        resp_headers.insert(
            header::CONTENT_TYPE,
            HeaderValue::from_static("text/plain; version=0.0.4; charset=utf-8"),
        );
        return (resp_headers, app.metrics_prometheus()).into_response();
    }
    Json(app.metrics()).into_response()
}

/// Defense-in-depth session ownership check for HTTP endpoints.
fn verify_session_owner(
    app: &App,
    headers: &HeaderMap,
    peer_ip: Option<IpAddr>,
    session: &Session,
) -> Result<(), StatusCode> {
    if app.config.auth_mode == AuthMode::None {
        return Ok(());
    }
    let current = extract_user_with_peer(&app.config, headers, peer_ip)?;
    // Match the access context that produced the snapshot, not only the
    // subject: e.g. a user may have lost a role since opening the WebSocket.
    if session.opened.user.is_some() && session.opened.user != current {
        return Err(StatusCode::FORBIDDEN);
    }
    if let Some(ref owner) = session.owner_user_id {
        let current_id = current
            .as_ref()
            .filter(|u| u.authenticated && !u.id.is_empty())
            .map(|u| u.id.as_str());
        if current_id != Some(owner.as_str()) {
            return Err(StatusCode::FORBIDDEN);
        }
    }
    Ok(())
}

fn check_session_owner(
    app: &App,
    headers: &HeaderMap,
    peer_ip: Option<IpAddr>,
    sid: &str,
) -> Result<(), StatusCode> {
    if app.config.auth_mode == AuthMode::None {
        return Ok(());
    }
    // Validate credentials before looking up `sid` so unauthenticated callers cannot probe session IDs.
    let _ = extract_user_with_peer(&app.config, headers, peer_ip)?;
    match app.with_session(sid, |session| {
        verify_session_owner(app, headers, peer_ip, session)
    }) {
        Some(res) => res,
        None => Err(StatusCode::NOT_FOUND),
    }
}

fn proxy_secret_matches(config: &ServerConfig, headers: &HeaderMap) -> bool {
    match config.proxy_secret.as_deref() {
        None => true,
        Some(secret) => header_str(headers, &["x-palier-proxy-secret"])
            .is_some_and(|supplied| ct_eq(supplied.as_bytes(), secret.as_bytes())),
    }
}

fn client_ip_from_xff(config: &ServerConfig, raw: &str) -> Option<String> {
    // Walk from the right (nearest proxy) and skip trusted proxy hops so a
    // client cannot spoof rate-limit buckets by prepending fake leftmost IPs.
    let hops: Vec<&str> = raw
        .split(',')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect();
    for hop in hops.iter().rev() {
        let is_trusted = hop
            .parse::<IpAddr>()
            .ok()
            .is_some_and(|ip| config.trusted_proxies.iter().any(|net| net.contains(ip)));
        if !is_trusted {
            return Some((*hop).to_owned());
        }
    }
    hops.first().map(|s| (*s).to_owned())
}

fn rate_limit_key(app: &App, headers: &HeaderMap, peer_ip: Option<IpAddr>, sid: &str) -> String {
    if app.config.auth_mode != AuthMode::None
        && let Ok(Some(user)) = extract_user_with_peer(&app.config, headers, peer_ip)
        && user.authenticated
        && !user.id.is_empty()
    {
        return format!("user:{}", user.id);
    }
    if !app.local_only {
        if app.config.trusts_proxy_headers(peer_ip)
            && proxy_secret_matches(&app.config, headers)
            && let Some(ip) = header_str(headers, &["x-forwarded-for"])
                .and_then(|raw| client_ip_from_xff(&app.config, raw))
                .or_else(|| header_str(headers, &["x-real-ip"]).map(str::to_owned))
        {
            return format!("ip:{ip}");
        }
        if let Some(ip) = peer_ip {
            return format!("ip:{ip}");
        }
    }
    format!("sid:{sid}")
}

fn too_many_requests(retry_after: u64) -> Response {
    let mut headers = HeaderMap::new();
    if let Ok(val) = HeaderValue::from_str(&retry_after.max(1).to_string()) {
        headers.insert(header::RETRY_AFTER, val);
    }
    (
        StatusCode::TOO_MANY_REQUESTS,
        headers,
        "rate limit exceeded, please retry later",
    )
        .into_response()
}

fn compute_etag(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    let mut out = String::with_capacity(34);
    out.push('"');
    for b in &digest[..16] {
        let _ = write!(&mut out, "{b:02x}");
    }
    out.push('"');
    out
}

fn etag_matches(headers: &HeaderMap, etag: &str) -> bool {
    for val in headers.get_all(header::IF_NONE_MATCH) {
        let Ok(raw) = val.to_str() else { continue };
        for candidate in raw.split(',') {
            let token = candidate.trim();
            if token == "*" {
                return true;
            }
            let normalized = token
                .strip_prefix("W/")
                .or_else(|| token.strip_prefix("w/"))
                .unwrap_or(token);
            if normalized == etag {
                return true;
            }
        }
    }
    false
}

fn accepts_gzip(headers: &HeaderMap) -> bool {
    headers
        .get_all(header::ACCEPT_ENCODING)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .any(|val| {
            val.split(',').any(|part| {
                let mut segs = part.split(';');
                let enc = segs.next().map(str::trim).unwrap_or("");
                if !enc.eq_ignore_ascii_case("gzip") {
                    return false;
                }
                !segs.any(|p| {
                    let p = p.trim();
                    p.eq_ignore_ascii_case("q=0")
                        || p.eq_ignore_ascii_case("q=0.0")
                        || p.eq_ignore_ascii_case("q=0.00")
                        || p.eq_ignore_ascii_case("q=0.000")
                })
            })
        })
}

fn gzip_bytes(raw: &[u8]) -> Option<Vec<u8>> {
    let mut enc = GzEncoder::new(Vec::with_capacity(raw.len() / 3), Compression::fast());
    enc.write_all(raw).ok()?;
    let out = enc.finish().ok()?;
    (out.len() < raw.len()).then_some(out)
}

fn cached_response(
    req_headers: &HeaderMap,
    content_type: String,
    cache_control: &'static str,
    bytes: &[u8],
    make_body: impl FnOnce() -> Body,
) -> Response {
    let etag = compute_etag(bytes);
    let mut headers = HeaderMap::new();
    if let Ok(val) = HeaderValue::from_str(&etag) {
        headers.insert(header::ETAG, val);
    }
    headers.insert(
        header::CACHE_CONTROL,
        HeaderValue::from_static(cache_control),
    );
    headers.insert(header::VARY, HeaderValue::from_static("Accept-Encoding"));
    headers.insert(
        header::CONTENT_SECURITY_POLICY,
        HeaderValue::from_static(POLICY),
    );
    headers.insert(
        header::X_CONTENT_TYPE_OPTIONS,
        HeaderValue::from_static("nosniff"),
    );
    headers.insert(header::X_FRAME_OPTIONS, HeaderValue::from_static("DENY"));
    headers.insert(
        header::REFERRER_POLICY,
        HeaderValue::from_static("same-origin"),
    );
    headers.insert(
        HeaderName::from_static("permissions-policy"),
        HeaderValue::from_static("camera=(), microphone=(), geolocation=()"),
    );
    headers.insert(
        HeaderName::from_static("cross-origin-resource-policy"),
        HeaderValue::from_static("same-origin"),
    );
    if etag_matches(req_headers, &etag) {
        return (StatusCode::NOT_MODIFIED, headers).into_response();
    }
    let compressible =
        bytes.len() >= 512 && (content_type.starts_with("text/") || content_type.contains("svg"));
    if let Ok(ct) = HeaderValue::from_str(&content_type) {
        headers.insert(header::CONTENT_TYPE, ct);
    }
    if compressible
        && accepts_gzip(req_headers)
        && let Some(compressed) = gzip_bytes(bytes)
    {
        headers.insert(header::CONTENT_ENCODING, HeaderValue::from_static("gzip"));
        return (StatusCode::OK, headers, Body::from(compressed)).into_response();
    }
    (StatusCode::OK, headers, make_body()).into_response()
}

async fn asset_with_headers(
    req_headers: HeaderMap,
    kind: &'static str,
    body: &'static str,
) -> Response {
    cached_response(
        &req_headers,
        format!("{kind}; charset=utf-8"),
        CACHE_REVALIDATE,
        body.as_bytes(),
        || Body::from(body),
    )
}

/// Fonts travel inside the binary: an app shows the same text with no network.
async fn font(req_headers: HeaderMap, body: &'static [u8]) -> Response {
    cached_response(
        &req_headers,
        "font/woff2".into(),
        CACHE_IMMUTABLE,
        body,
        || Body::from(body),
    )
}

fn random_hex_nonzero<const N: usize>() -> String {
    static FALLBACK_SEQ: AtomicU64 = AtomicU64::new(1);
    let mut bytes = [0u8; N];
    if getrandom::fill(&mut bytes).is_err() {
        let n = FALLBACK_SEQ.fetch_add(1, Ordering::Relaxed);
        for (i, slot) in bytes.iter_mut().enumerate() {
            *slot = ((n >> ((i % 8) * 8)) as u8) ^ (i as u8).wrapping_mul(31);
        }
    }
    if bytes.iter().all(|&b| b == 0) {
        bytes[N - 1] = 1;
    }
    let mut out = String::with_capacity(N * 2);
    for b in bytes {
        let _ = write!(&mut out, "{b:02x}");
    }
    out
}

fn is_nonzero_hex(s: &str, expected_len: usize) -> bool {
    s.len() == expected_len
        && s.bytes().all(|b| b.is_ascii_hexdigit())
        && s.bytes().any(|b| b != b'0')
}

fn is_safe_request_id(s: &str) -> bool {
    let len = s.len();
    (1..=64).contains(&len)
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
}

fn parse_w3c_traceparent(raw: &str) -> Option<(String, String)> {
    let mut parts = raw.trim().split('-');
    let version = parts.next()?;
    let trace_id = parts.next()?;
    let parent_id = parts.next()?;
    let flags = parts.next()?;
    if parts.next().is_some() {
        return None;
    }
    if version != "00"
        || !is_nonzero_hex(trace_id, 32)
        || !is_nonzero_hex(parent_id, 16)
        || flags.len() != 2
        || !flags.bytes().all(|b| b.is_ascii_hexdigit())
    {
        return None;
    }
    Some((trace_id.to_ascii_lowercase(), flags.to_ascii_lowercase()))
}

fn extract_safe_request_id(headers: &HeaderMap) -> Option<&str> {
    let raw = headers.get(&HEADER_REQUEST_ID)?.to_str().ok()?.trim();
    is_safe_request_id(raw).then_some(raw)
}

/// Extract or generate W3C trace context `(trace_id_32hex, traceparent_header)`.
pub fn extract_or_generate_trace(headers: &HeaderMap) -> (String, String) {
    if let Some(raw) = headers
        .get(&HEADER_TRACEPARENT)
        .and_then(|v| v.to_str().ok())
        && let Some((trace_id, flags)) = parse_w3c_traceparent(raw)
    {
        let span_id = random_hex_nonzero::<8>();
        let header = format!("00-{trace_id}-{span_id}-{flags}");
        return (trace_id, header);
    }
    if let Some(req_id) = extract_safe_request_id(headers) {
        let trace_id = if is_nonzero_hex(req_id, 32) {
            req_id.to_ascii_lowercase()
        } else {
            random_hex_nonzero::<16>()
        };
        let span_id = random_hex_nonzero::<8>();
        let header = format!("00-{trace_id}-{span_id}-01");
        return (trace_id, header);
    }
    let trace_id = random_hex_nonzero::<16>();
    let span_id = random_hex_nonzero::<8>();
    let header = format!("00-{trace_id}-{span_id}-01");
    (trace_id, header)
}

fn resolve_request_trace(headers: &HeaderMap) -> (String, String, String) {
    let (trace_id, traceparent) = extract_or_generate_trace(headers);
    let request_id = extract_safe_request_id(headers)
        .map(str::to_owned)
        .unwrap_or_else(|| trace_id.clone());
    (request_id, trace_id, traceparent)
}

fn is_probe_path(path: &str, base_path: &str) -> bool {
    let rel = if base_path.is_empty() {
        path
    } else {
        match path.strip_prefix(base_path) {
            Some(rest) => rest,
            None => return false,
        }
    };
    matches!(rel, "/health" | "/ready")
}

/// A local app answers only to local names, so that a web page cannot reach it
/// by pointing its own domain at 127.0.0.1. Also attaches W3C `traceparent`
/// and `X-Request-Id` to every HTTP response.
async fn check_host(State(app): State<Arc<App>>, mut request: Request, next: Next) -> Response {
    // Health and readiness probes must remain responsive even when connection
    // permits are saturated so orchestrators do not trigger restart loops.
    let probe = is_probe_path(request.uri().path(), &app.config.base_path);
    let permit_holder = if probe {
        None
    } else {
        let Some(conn_permit) = app.try_acquire_connection() else {
            return (
                StatusCode::SERVICE_UNAVAILABLE,
                [(header::RETRY_AFTER, "5")],
                "too many connections",
            )
                .into_response();
        };
        Some(ConnPermit::new(conn_permit))
    };
    let peer_ip = request
        .extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ci| ci.0.ip());
    let (request_id, trace_id, traceparent) = resolve_request_trace(request.headers());
    request.extensions_mut().insert(PeerIp(peer_ip));
    if let Some(ref holder) = permit_holder {
        request.extensions_mut().insert(holder.clone());
    }
    request.extensions_mut().insert(RequestTrace { trace_id });
    let host = host_of(request.headers()).unwrap_or_default();
    let local_ok = name_of(host).is_some_and(|name| {
        name.eq_ignore_ascii_case("localhost") || name == "127.0.0.1" || name == "[::1]"
    });
    let mut response = if app.local_only && !local_ok {
        (StatusCode::FORBIDDEN, "unknown host").into_response()
    } else {
        next.run(request).await
    };
    if let Some(parents) = &app.config.frame_ancestors
        && response
            .headers()
            .get(header::CONTENT_SECURITY_POLICY)
            .is_some_and(|v| v == POLICY)
        && let Ok(policy) = HeaderValue::from_str(&POLICY.replace(
            "frame-ancestors 'none'",
            &format!("frame-ancestors {parents}"),
        ))
    {
        response
            .headers_mut()
            .insert(header::CONTENT_SECURITY_POLICY, policy);
        response.headers_mut().remove(header::X_FRAME_OPTIONS);
    }
    drop(permit_holder);
    if let Ok(val) = HeaderValue::from_str(&request_id) {
        response.headers_mut().insert(HEADER_REQUEST_ID, val);
    }
    if let Ok(val) = HeaderValue::from_str(&traceparent) {
        response.headers_mut().insert(HEADER_TRACEPARENT, val);
    }
    response
}

fn host_of(headers: &HeaderMap) -> Option<&str> {
    headers.get(header::HOST)?.to_str().ok()
}

fn name_of(host: &str) -> Option<&str> {
    if host.is_empty() {
        return None;
    }
    if let Some(rest) = host.strip_prefix('[') {
        let (addr, after) = rest.split_once(']')?;
        let bracketed = &host[..addr.len() + 2];
        if after.is_empty() {
            return Some(bracketed);
        }
        let port = after.strip_prefix(':')?;
        return (!port.is_empty() && port.parse::<u16>().is_ok()).then_some(bracketed);
    }
    match host.rsplit_once(':') {
        Some((name, port)) => {
            (!name.is_empty() && !port.is_empty() && port.parse::<u16>().is_ok()).then_some(name)
        }
        None => Some(host),
    }
}

/// Browsers let any site open a WebSocket: only accept our own page.
fn same_origin(headers: &HeaderMap) -> bool {
    let origin = headers.get(header::ORIGIN).and_then(|o| o.to_str().ok());
    match origin {
        None => true, // not a browser
        Some(origin) => {
            let Some((scheme, rest)) = origin.split_once("://") else {
                return false;
            };
            if !scheme.eq_ignore_ascii_case("http") && !scheme.eq_ignore_ascii_case("https") {
                return false;
            }
            if rest.contains(['/', '?', '#', '@']) || name_of(rest).is_none() {
                return false;
            }
            let Some(host) = host_of(headers) else {
                return false;
            };
            rest.eq_ignore_ascii_case(host)
        }
    }
}

fn safe_filename(raw: &str) -> String {
    let cleaned: String = raw
        .chars()
        .filter(|c| !matches!(c, '"' | '\\' | '\r' | '\n' | '/' | '\0') && !c.is_control())
        .collect();
    if cleaned.is_empty() {
        "download.bin".into()
    } else {
        cleaned
    }
}

/// RFC 6266 + RFC 5987 attachment Content-Disposition with ASCII fallback and UTF-8 filename*.
fn content_disposition_attachment(raw: &str) -> HeaderValue {
    let clean = safe_filename(raw);
    let ascii: String = clean
        .chars()
        .map(|c| {
            if c.is_ascii() && !c.is_ascii_control() {
                c
            } else {
                '_'
            }
        })
        .collect();
    let fallback = if ascii.trim_matches('_').is_empty() {
        "download.bin"
    } else {
        ascii.as_str()
    };
    let header_str = if clean.is_ascii() {
        format!("attachment; filename=\"{fallback}\"")
    } else {
        let mut encoded = String::with_capacity(clean.len() * 3);
        for b in clean.as_bytes() {
            let safe = b.is_ascii_alphanumeric()
                || matches!(
                    b,
                    b'!' | b'#'
                        | b'$'
                        | b'&'
                        | b'+'
                        | b'-'
                        | b'.'
                        | b'^'
                        | b'_'
                        | b'`'
                        | b'|'
                        | b'~'
                );
            if safe {
                encoded.push(*b as char);
            } else {
                let _ = write!(encoded, "%{b:02X}");
            }
        }
        format!("attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}")
    };
    HeaderValue::from_str(&header_str)
        .unwrap_or_else(|_| HeaderValue::from_static("attachment; filename=\"download.bin\""))
}

fn parse_bool(raw: &str) -> bool {
    matches!(
        raw.trim().to_ascii_lowercase().as_str(),
        "1" | "true" | "yes" | "on"
    )
}

fn parse_col_filter_part(part: &str) -> Option<(usize, String)> {
    let (col_str, val) = part.split_once(':')?;
    let col = col_str.trim().parse::<usize>().ok()?;
    let val = val.trim();
    if val.is_empty() {
        return None;
    }
    Some((col, val.to_owned()))
}

fn push_filter_spec(raw: &str, out: &mut Vec<(usize, String)>) -> Result<(), String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Ok(());
    }
    if trimmed.contains(";;") {
        for part in trimmed.split(";;") {
            let parsed = parse_col_filter_part(part)
                .ok_or_else(|| format!("invalid filter specification: {part:?}"))?;
            out.push(parsed);
        }
        return Ok(());
    }
    if trimmed.contains(',') {
        let comma_parts: Vec<&str> = trimmed.split(',').collect();
        if comma_parts.len() > 1
            && comma_parts
                .iter()
                .all(|p| parse_col_filter_part(p).is_some())
        {
            for part in comma_parts {
                if let Some(parsed) = parse_col_filter_part(part) {
                    out.push(parsed);
                }
            }
            return Ok(());
        }
    }
    let parsed = parse_col_filter_part(trimmed)
        .ok_or_else(|| format!("invalid filter specification: {trimmed:?}"))?;
    out.push(parsed);
    Ok(())
}

pub(crate) struct ParsedTableParams {
    offset: usize,
    limit: usize,
    order: Option<Order>,
    filter: TableFilter,
    format: String,
    filename: Option<String>,
    safe_formulas: bool,
    native_excel_types: bool,
}

fn parse_table_params(params: Vec<(String, String)>) -> Result<ParsedTableParams, String> {
    let mut offset = 0usize;
    let mut limit = 0usize;
    let mut sort: Option<usize> = None;
    let mut desc = false;
    let mut query: Option<String> = None;
    let mut column_filters: Vec<(usize, String)> = Vec::new();
    let mut format = "csv".to_owned();
    let mut filename: Option<String> = None;
    let mut safe_formulas = false;
    let mut native_excel_types = false;

    for (k, v) in params {
        match k.as_str() {
            "offset" => {
                if let Ok(n) = v.parse() {
                    offset = n;
                }
            }
            "limit" => {
                if let Ok(n) = v.parse() {
                    limit = n;
                }
            }
            "sort" => {
                if let Ok(n) = v.parse() {
                    sort = Some(n);
                }
            }
            "desc" => desc = parse_bool(&v),
            "q" => {
                let t = v.trim();
                if !t.is_empty() {
                    query = Some(t.to_owned());
                }
            }
            "filter" => push_filter_spec(&v, &mut column_filters)?,
            "format" => {
                let t = v.trim().to_ascii_lowercase();
                if !t.is_empty() {
                    format = t;
                }
            }
            "filename" => {
                let t = v.trim();
                if !t.is_empty() {
                    filename = Some(t.to_owned());
                }
            }
            "safe_formulas" => safe_formulas = parse_bool(&v),
            "excel_types" => native_excel_types = v.trim().eq_ignore_ascii_case("native"),
            _ => {}
        }
    }

    let order = sort.map(|column| Order {
        column,
        descending: desc,
    });
    Ok(ParsedTableParams {
        offset,
        limit,
        order,
        filter: TableFilter {
            query,
            column_filters,
        },
        format,
        filename,
        safe_formulas,
        native_excel_types,
    })
}

async fn remote_response(
    app: Arc<App>,
    sid: String,
    name: String,
    parsed: ParsedTableParams,
    export: bool,
) -> Response {
    let Some(wire) = app.with_session(&sid, |s| s.remote_lease(&name)).flatten() else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let xlsx = export && parsed.format == "xlsx";
    if export && !xlsx && parsed.format != "csv" {
        return (StatusCode::BAD_REQUEST, "Expected csv or xlsx.").into_response();
    }
    let credit = serde_json::json!({
        "ref": name, "xlsx": xlsx, "offset": parsed.offset, "limit": parsed.limit.min(crate::tables::MAX_PAGE),
        "sort": parsed.order.map(|order| order.column),
        "desc": parsed.order.is_some_and(|order| order.descending),
        "q": parsed.filter.query, "filters": parsed.filter.predicates().collect::<Vec<_>>(),
    });
    let Ok(reader) = crate::remote::Read::new(app, sid, wire, credit, export) else {
        return too_many_requests(2);
    };
    let mut headers = HeaderMap::new();
    headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    headers.insert(
        header::X_CONTENT_TYPE_OPTIONS,
        HeaderValue::from_static("nosniff"),
    );
    if !export {
        return match reader.page().await {
            Ok(page) => (headers, Json(page)).into_response(),
            Err(e) if e.kind() == io::ErrorKind::NotFound => StatusCode::GONE.into_response(),
            Err(e) if e.kind() == io::ErrorKind::Unsupported => {
                (StatusCode::BAD_REQUEST, e.to_string()).into_response()
            }
            Err(e) => {
                if let Some(value) =
                    crate::remote::reference(&e).and_then(|v| HeaderValue::from_str(v).ok())
                {
                    headers.insert("x-palier-error-reference", value);
                }
                (StatusCode::BAD_GATEWAY, headers).into_response()
            }
        };
    }
    let (mime, name) = if xlsx {
        (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "export.xlsx",
        )
    } else {
        ("text/csv; charset=utf-8", "export.csv")
    };
    headers.insert(header::CONTENT_TYPE, HeaderValue::from_static(mime));
    headers.insert(
        header::CONTENT_DISPOSITION,
        content_disposition_attachment(parsed.filename.as_deref().unwrap_or(name)),
    );
    match reader
        .export(xlsx, parsed.safe_formulas, parsed.native_excel_types)
        .await
    {
        Ok(body) => (headers, body).into_response(),
        Err(e) if e.kind() == io::ErrorKind::Unsupported => {
            (StatusCode::BAD_REQUEST, e.to_string()).into_response()
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => (
            StatusCode::GONE,
            "This snapshot has expired. Refresh the table before exporting.",
        )
            .into_response(),
        Err(e) if e.kind() == io::ErrorKind::InvalidInput => (
            StatusCode::BAD_REQUEST,
            "This view exceeds XLSX limits or has unsupported cells. Filter it or use CSV.",
        )
            .into_response(),
        Err(_) => StatusCode::BAD_GATEWAY.into_response(),
    }
}

async fn table_page(
    State(app): State<Arc<App>>,
    Extension(PeerIp(peer_ip)): Extension<PeerIp>,
    Path((sid, name)): Path<(String, String)>,
    Query(params): Query<Vec<(String, String)>>,
    headers: HeaderMap,
) -> Response {
    if let Err(status) = check_session_owner(&app, &headers, peer_ip, &sid) {
        return status.into_response();
    }
    if let Err(retry_after) = app.check_rate_limit(&rate_limit_key(&app, &headers, peer_ip, &sid)) {
        return too_many_requests(retry_after);
    }
    let parsed = match parse_table_params(params) {
        Ok(p) => p,
        Err(msg) => return (StatusCode::BAD_REQUEST, msg).into_response(),
    };
    let Some(table) = app.table(&sid, &name) else {
        return remote_response(app, sid, name, parsed, false).await;
    };
    // Sorting/filtering millions of rows takes time: keep it away from the async threads.
    let page = tokio::task::spawn_blocking(move || {
        table.page_filtered(parsed.offset, parsed.limit, parsed.order, &parsed.filter)
    })
    .await;
    match page {
        Ok(Ok(page)) => {
            let mut resp_headers = HeaderMap::new();
            resp_headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
            resp_headers.insert(
                header::X_CONTENT_TYPE_OPTIONS,
                HeaderValue::from_static("nosniff"),
            );
            (resp_headers, Json(page)).into_response()
        }
        Ok(Err(error)) => (StatusCode::BAD_REQUEST, error.to_string()).into_response(),
        Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    }
}

/// Called on a blocking thread. Encode the first chunk before sending HTTP
/// headers so validation errors yield a normal 400. Afterwards the HTTP body's
/// polling drives production: no unbounded queue and no producer on disconnect.
fn streaming_export(
    mut export: TableExport,
    permit: Option<OwnedSemaphorePermit>,
) -> Result<Body, arrow_schema::ArrowError> {
    let first = export.next_chunk()?;
    if export.finished() {
        return Ok(Body::from(first));
    }
    let head = futures_util::stream::iter([Ok::<Bytes, io::Error>(Bytes::from(first))]);
    let rest = futures_util::stream::unfold(Some((export, permit)), |state| async move {
        let (mut export, permit) = state?;
        let result = tokio::task::spawn_blocking(move || {
            let bytes = export.next_chunk()?;
            Ok::<_, arrow_schema::ArrowError>((bytes, export))
        })
        .await;
        Some(match result {
            Ok(Ok((bytes, export))) => (
                Ok(Bytes::from(bytes)),
                (!export.finished()).then_some((export, permit)),
            ),
            Ok(Err(err)) => (Err(io::Error::other(err)), None),
            Err(err) => (Err(io::Error::other(err)), None),
        })
    });
    Ok(Body::from_stream(head.chain(rest)))
}

async fn table_export(
    State(app): State<Arc<App>>,
    Extension(PeerIp(peer_ip)): Extension<PeerIp>,
    Path((sid, name)): Path<(String, String)>,
    Query(params): Query<Vec<(String, String)>>,
    headers: HeaderMap,
) -> Response {
    if let Err(status) = check_session_owner(&app, &headers, peer_ip, &sid) {
        return status.into_response();
    }
    if let Err(retry_after) = app.check_rate_limit(&rate_limit_key(&app, &headers, peer_ip, &sid)) {
        return too_many_requests(retry_after);
    }
    let parsed = match parse_table_params(params) {
        Ok(p) => p,
        Err(msg) => return (StatusCode::BAD_REQUEST, msg).into_response(),
    };
    let Some(table) = app.table(&sid, &name) else {
        return remote_response(app, sid, name, parsed, true).await;
    };
    let Some(export_permit) = app.try_acquire_local_export() else {
        return too_many_requests(2);
    };
    let (content_type, default_name, is_xlsx) = match parsed.format.as_str() {
        "csv" => ("text/csv; charset=utf-8", "export.csv", false),
        "xlsx" => (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "export.xlsx",
            true,
        ),
        other => {
            return (
                StatusCode::BAD_REQUEST,
                format!("unsupported export format: {other}"),
            )
                .into_response();
        }
    };
    let raw_filename = parsed
        .filename
        .as_deref()
        .unwrap_or(default_name)
        .to_owned();
    let exported = tokio::task::spawn_blocking(move || {
        if is_xlsx {
            table
                .export_xlsx_with_options(parsed.order, &parsed.filter, parsed.native_excel_types)
                .and_then(|exp| streaming_export(exp, Some(export_permit)))
        } else {
            table
                .export_csv(parsed.order, &parsed.filter)
                .map(|exp| exp.with_safe_formulas(parsed.safe_formulas))
                .and_then(|exp| streaming_export(exp, Some(export_permit)))
        }
    })
    .await;

    match exported {
        Ok(Ok(bytes)) => {
            let mut headers = HeaderMap::new();
            headers.insert(header::CONTENT_TYPE, HeaderValue::from_static(content_type));
            headers.insert(
                header::X_CONTENT_TYPE_OPTIONS,
                HeaderValue::from_static("nosniff"),
            );
            headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
            headers.insert(
                header::CONTENT_DISPOSITION,
                content_disposition_attachment(&raw_filename),
            );
            (headers, bytes).into_response()
        }
        Ok(Err(error)) => (StatusCode::BAD_REQUEST, error.to_string()).into_response(),
        Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    }
}

async fn table_arrow(
    State(app): State<Arc<App>>,
    Extension(PeerIp(peer_ip)): Extension<PeerIp>,
    Path((sid, name)): Path<(String, String)>,
    Query(params): Query<Vec<(String, String)>>,
    headers: HeaderMap,
) -> Response {
    if let Err(status) = check_session_owner(&app, &headers, peer_ip, &sid) {
        return status.into_response();
    }
    if let Err(retry_after) = app.check_rate_limit(&rate_limit_key(&app, &headers, peer_ip, &sid)) {
        return too_many_requests(retry_after);
    }
    let parsed = match parse_table_params(params) {
        Ok(p) => p,
        Err(msg) => return (StatusCode::BAD_REQUEST, msg).into_response(),
    };
    let Some(table) = app.table(&sid, &name) else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let Some(export_permit) = app.try_acquire_local_export() else {
        return too_many_requests(2);
    };
    let exported = tokio::task::spawn_blocking(move || {
        let export = table.export_arrow_stream(parsed.order, &parsed.filter)?;
        let rows = export.rows();
        let morsels = export.morsels();
        streaming_export(export, Some(export_permit)).map(|body| (body, rows, morsels))
    })
    .await;

    match exported {
        Ok(Ok((bytes, rows, morsels))) => {
            let mut resp_headers = HeaderMap::new();
            resp_headers.insert(
                header::CONTENT_TYPE,
                HeaderValue::from_static("application/vnd.apache.arrow.stream"),
            );
            resp_headers.insert(
                header::X_CONTENT_TYPE_OPTIONS,
                HeaderValue::from_static("nosniff"),
            );
            resp_headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
            if let Ok(val) = HeaderValue::from_str(&rows.to_string()) {
                resp_headers.insert(HEADER_ARROW_ROWS, val);
            }
            if let Ok(val) = HeaderValue::from_str(&morsels.to_string()) {
                resp_headers.insert(HEADER_ARROW_MORSELS, val);
            }
            (resp_headers, bytes).into_response()
        }
        Ok(Err(error)) => (StatusCode::BAD_REQUEST, error.to_string()).into_response(),
        Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    }
}

async fn session_asset(
    State(app): State<Arc<App>>,
    Extension(PeerIp(peer_ip)): Extension<PeerIp>,
    Path((sid, name)): Path<(String, String)>,
    headers: HeaderMap,
) -> Response {
    if let Err(status) = check_session_owner(&app, &headers, peer_ip, &sid) {
        return status.into_response();
    }
    if let Err(retry_after) = app.check_rate_limit(&rate_limit_key(&app, &headers, peer_ip, &sid)) {
        return too_many_requests(retry_after);
    }
    let Some(asset) = app.asset(&sid, &name) else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let mut headers = HeaderMap::new();
    let mime = HeaderValue::from_str(&asset.mime)
        .unwrap_or_else(|_| HeaderValue::from_static("application/octet-stream"));
    headers.insert(header::CONTENT_TYPE, mime);
    headers.insert(
        header::X_CONTENT_TYPE_OPTIONS,
        HeaderValue::from_static("nosniff"),
    );
    // sandbox every served asset so active content (e.g. SVG/HTML) can NEVER execute scripts!
    headers.insert(
        header::CONTENT_SECURITY_POLICY,
        HeaderValue::from_static("default-src 'none'; sandbox"),
    );
    headers.insert(
        header::CACHE_CONTROL,
        HeaderValue::from_static("private, max-age=300"),
    );
    let lower_mime = asset.mime.to_ascii_lowercase();
    let active_content =
        lower_mime.contains("svg") || lower_mime.contains("html") || lower_mime.contains("xml");
    if let Some(ref filename) = asset.filename {
        headers.insert(
            header::CONTENT_DISPOSITION,
            content_disposition_attachment(filename),
        );
    } else if active_content {
        headers.insert(
            header::CONTENT_DISPOSITION,
            HeaderValue::from_static("attachment"),
        );
    }
    (headers, asset.data.clone()).into_response()
}

#[derive(Deserialize)]
struct UploadQuery {
    #[serde(default)]
    control: String,
    #[serde(default)]
    token: String,
    #[serde(default)]
    name: String,
    #[serde(default)]
    mime: String,
}

/// RAII guard that deletes a partial temp upload file on drop unless disarmed.
struct TempFileGuard(Option<PathBuf>);

impl TempFileGuard {
    fn new(path: PathBuf) -> Self {
        Self(Some(path))
    }

    fn disarm(&mut self) {
        self.0 = None;
    }
}

impl Drop for TempFileGuard {
    fn drop(&mut self) {
        if let Some(path) = self.0.take() {
            let _ = std::fs::remove_file(path);
        }
    }
}

/// RAII guard that refunds pre-reserved upload bytes on drop unless disarmed.
struct UploadQuotaGuard {
    app: Arc<App>,
    sid: String,
    reserved: usize,
}

impl UploadQuotaGuard {
    fn new(app: Arc<App>, sid: String) -> Self {
        Self {
            app,
            sid,
            reserved: 0,
        }
    }

    fn reserve(&mut self, bytes: usize) -> Result<(), StreamUploadError> {
        match self.app.try_reserve_upload_chunk(&self.sid, bytes) {
            UploadResult::Ok(_) => {
                self.reserved = self.reserved.saturating_add(bytes);
                Ok(())
            }
            UploadResult::NotFound => Err(StreamUploadError::NotFound),
            UploadResult::QuotaExceeded => Err(StreamUploadError::QuotaExceeded),
        }
    }

    fn disarm(&mut self) -> usize {
        std::mem::take(&mut self.reserved)
    }
}

impl Drop for UploadQuotaGuard {
    fn drop(&mut self) {
        if self.reserved > 0 {
            self.app
                .release_upload_reservation(&self.sid, self.reserved);
            self.reserved = 0;
        }
    }
}

#[derive(Debug)]
enum StreamUploadError {
    TooLarge,
    QuotaExceeded,
    NotFound,
    Read(String),
    Io(io::Error),
}

async fn next_body_chunk(
    stream: &mut Pin<&mut BodyDataStream>,
) -> Option<Result<Bytes, axum::Error>> {
    std::future::poll_fn(|cx| stream.as_mut().poll_next(cx)).await
}

/// Stream an HTTP upload body chunk by chunk without buffering large files in RAM.
/// - Reserves session and global upload quota incrementally BEFORE writing bytes to disk.
/// - Enforces `max_bytes` incrementally and immediately deletes any partial temp file on overflow or error.
/// - Buffers in a small `Vec<u8>` up to `DISK_UPLOAD_THRESHOLD` (256 KiB), then spills to a hardened
///   `0600` (`O_NOFOLLOW`, `create_new`) temp file and frees the buffer immediately.
async fn stream_upload_body(
    app: Arc<App>,
    sid: String,
    upload_dir: PathBuf,
    file_id: String,
    body: Body,
    max_bytes: usize,
) -> Result<(UploadPayload, usize), StreamUploadError> {
    let stream = body.into_data_stream();
    let mut stream = std::pin::pin!(stream);
    let mut buf: Vec<u8> = Vec::new();
    let mut total: usize = 0;
    let mut spooled: Option<std::fs::File> = None;
    let tmp_path = upload_dir.join(format!("{file_id}.tmp"));
    let final_path = upload_dir.join(format!("{file_id}.upload"));
    let mut guard: Option<TempFileGuard> = None;
    let mut quota = UploadQuotaGuard::new(app, sid);

    while let Some(chunk_res) = next_body_chunk(&mut stream).await {
        let chunk = chunk_res.map_err(|e| StreamUploadError::Read(e.to_string()))?;
        if chunk.is_empty() {
            continue;
        }
        let next_total = total
            .checked_add(chunk.len())
            .ok_or(StreamUploadError::TooLarge)?;
        if next_total > max_bytes {
            drop(spooled);
            return Err(StreamUploadError::TooLarge);
        }
        if let Err(err) = quota.reserve(chunk.len()) {
            drop(spooled);
            return Err(err);
        }

        if let Some(mut file) = spooled.take() {
            file = tokio::task::spawn_blocking(move || -> io::Result<std::fs::File> {
                file.write_all(&chunk)?;
                Ok(file)
            })
            .await
            .map_err(|e| StreamUploadError::Io(io::Error::other(e)))?
            .map_err(StreamUploadError::Io)?;
            spooled = Some(file);
        } else if next_total <= DISK_UPLOAD_THRESHOLD {
            buf.extend_from_slice(&chunk);
        } else {
            // Threshold crossed: open hardened 0600 temp file, flush initial buffer, and release RAM.
            let initial = std::mem::take(&mut buf);
            let dir_clone = upload_dir.clone();
            let tmp_clone = tmp_path.clone();
            guard = Some(TempFileGuard::new(tmp_path.clone()));
            let file = tokio::task::spawn_blocking(move || -> io::Result<std::fs::File> {
                let mut f = open_secure_temp_file(&dir_clone, &tmp_clone)?;
                if !initial.is_empty() {
                    f.write_all(&initial)?;
                }
                f.write_all(&chunk)?;
                Ok(f)
            })
            .await
            .map_err(|e| StreamUploadError::Io(io::Error::other(e)))?
            .map_err(StreamUploadError::Io)?;
            spooled = Some(file);
        }
        total = next_total;
    }

    if let Some(mut file) = spooled.take() {
        let tmp_clone = tmp_path.clone();
        let final_clone = final_path.clone();
        tokio::task::spawn_blocking(move || -> io::Result<()> {
            file.flush()?;
            drop(file);
            std::fs::rename(&tmp_clone, &final_clone)?;
            Ok(())
        })
        .await
        .map_err(|e| StreamUploadError::Io(io::Error::other(e)))?
        .map_err(StreamUploadError::Io)?;
        if let Some(ref mut g) = guard {
            g.disarm();
        }
        let pre_reserved = quota.disarm();
        Ok((
            UploadPayload::File {
                path: final_path,
                size: total,
            },
            pre_reserved,
        ))
    } else {
        let pre_reserved = quota.disarm();
        Ok((UploadPayload::Memory(buf), pre_reserved))
    }
}

async fn upload_file(
    State(app): State<Arc<App>>,
    Extension(PeerIp(peer_ip)): Extension<PeerIp>,
    Path(sid): Path<String>,
    Query(query): Query<UploadQuery>,
    headers: HeaderMap,
    body: Body,
) -> Response {
    if !same_origin(&headers) {
        return (StatusCode::FORBIDDEN, "cross-origin upload refused").into_response();
    }
    if let Err(status) = check_session_owner(&app, &headers, peer_ip, &sid) {
        return status.into_response();
    }
    if let Err(retry_after) = app.check_rate_limit(&rate_limit_key(&app, &headers, peer_ip, &sid)) {
        return too_many_requests(retry_after);
    }
    let Some(limit) = app
        .with_session(&sid, |s| s.upload_limit(&query.control, &query.token))
        .flatten()
    else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let limit = limit.min(MAX_UPLOAD);
    if let Some(cl) = headers
        .get(header::CONTENT_LENGTH)
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.trim().parse::<usize>().ok())
        && cl > limit
    {
        return (
            StatusCode::PAYLOAD_TOO_LARGE,
            "upload exceeds maximum allowed size",
        )
            .into_response();
    }
    let name = safe_filename(if query.name.is_empty() {
        "upload.bin"
    } else {
        &query.name
    });
    let mime = if query.mime.is_empty() {
        "application/octet-stream".into()
    } else {
        query.mime
    };
    let file_id = match app.new_upload_id() {
        Ok(id) => format!("{}-{id}", query.token),
        Err(error) => {
            return (StatusCode::INTERNAL_SERVER_ERROR, error.to_string()).into_response();
        }
    };
    let (payload, pre_reserved) = match stream_upload_body(
        app.clone(),
        sid.clone(),
        app.upload_dir().to_path_buf(),
        file_id.clone(),
        body,
        limit,
    )
    .await
    {
        Ok(p) => p,
        Err(StreamUploadError::TooLarge) => {
            return (
                StatusCode::PAYLOAD_TOO_LARGE,
                "upload exceeds maximum allowed size",
            )
                .into_response();
        }
        Err(StreamUploadError::QuotaExceeded) => {
            return (
                StatusCode::PAYLOAD_TOO_LARGE,
                "session upload quota exceeded",
            )
                .into_response();
        }
        Err(StreamUploadError::NotFound) => {
            return StatusCode::NOT_FOUND.into_response();
        }
        Err(StreamUploadError::Read(msg)) => {
            return (
                StatusCode::BAD_REQUEST,
                format!("upload stream error: {msg}"),
            )
                .into_response();
        }
        Err(StreamUploadError::Io(err)) => {
            return (StatusCode::INTERNAL_SERVER_ERROR, err.to_string()).into_response();
        }
    };
    let size = match &payload {
        UploadPayload::Memory(b) => b.len(),
        UploadPayload::File { size, .. } => *size,
    };
    match app
        .upload_streamed_reserved(
            &sid,
            file_id,
            name.clone(),
            mime.clone(),
            payload,
            pre_reserved,
        )
        .await
    {
        Ok(UploadResult::Ok(id)) => {
            Json(serde_json::json!({"id": id, "name": name, "size": size, "type": mime}))
                .into_response()
        }
        Ok(UploadResult::NotFound) => StatusCode::NOT_FOUND.into_response(),
        Ok(UploadResult::QuotaExceeded) => (
            StatusCode::PAYLOAD_TOO_LARGE,
            "session upload quota exceeded",
        )
            .into_response(),
        Err(error) => (StatusCode::INTERNAL_SERVER_ERROR, error.to_string()).into_response(),
    }
}

#[derive(Clone, Copy, Debug)]
struct ConnectionDeadline {
    exp_secs: u64,
    /// Monotonic anchor for timer waits; `None` if `exp_secs` exceeds `Instant` range.
    monotonic: Option<tokio::time::Instant>,
}

impl ConnectionDeadline {
    fn from_exp(exp_secs: u64, now_since_epoch: Duration) -> Self {
        let remaining = Duration::from_secs(exp_secs).saturating_sub(now_since_epoch);
        let monotonic = tokio::time::Instant::now().checked_add(remaining);
        Self {
            exp_secs,
            monotonic,
        }
    }

    fn is_expired(&self) -> bool {
        if let Some(deadline) = self.monotonic
            && tokio::time::Instant::now() >= deadline
        {
            return true;
        }
        let now_since_epoch = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or(Duration::ZERO);
        now_since_epoch >= Duration::from_secs(self.exp_secs)
    }

    async fn wait_expired(self) {
        loop {
            if self.is_expired() {
                return;
            }
            let remaining = match self.monotonic {
                Some(deadline) => deadline.saturating_duration_since(tokio::time::Instant::now()),
                None => {
                    let now_epoch = SystemTime::now()
                        .duration_since(UNIX_EPOCH)
                        .unwrap_or(Duration::ZERO);
                    Duration::from_secs(self.exp_secs).saturating_sub(now_epoch)
                }
            };
            if remaining.is_zero() {
                return;
            }
            // Cap each sleep to 24 h so very large `exp` values stay well inside
            // Tokio's timer-wheel limit and long-lived connections re-check wall time.
            tokio::time::sleep(remaining.min(MAX_EXPIRY_STEP)).await;
        }
    }
}

#[derive(Clone, Debug)]
enum ConnectionExpiry {
    Never,
    Deadline(ConnectionDeadline),
    #[cfg(test)]
    Manual(tokio::sync::watch::Receiver<bool>),
}

impl ConnectionExpiry {
    fn is_expired(&self) -> bool {
        match self {
            Self::Never => false,
            Self::Deadline(deadline) => deadline.is_expired(),
            #[cfg(test)]
            Self::Manual(rx) => *rx.borrow(),
        }
    }

    async fn wait_expired(&mut self) {
        match self {
            Self::Never => std::future::pending::<()>().await,
            Self::Deadline(deadline) => (*deadline).wait_expired().await,
            #[cfg(test)]
            Self::Manual(rx) => {
                let failed = rx.wait_for(|&expired| expired).await.is_err();
                if failed {
                    std::future::pending::<()>().await;
                }
            }
        }
    }
}

struct AuthContext {
    user: Option<UserInfo>,
    expiry: ConnectionExpiry,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum CloseReason {
    Normal,
    Oversize,
    TokenExpired,
}

/// Extract authenticated user metadata according to `config.auth_mode` and verified peer IP.
#[cfg(test)]
pub fn extract_user(
    config: &ServerConfig,
    headers: &HeaderMap,
) -> Result<Option<UserInfo>, StatusCode> {
    extract_user_with_peer(config, headers, None)
}

fn extract_auth_with_peer(
    config: &ServerConfig,
    headers: &HeaderMap,
    peer_ip: Option<IpAddr>,
) -> Result<AuthContext, StatusCode> {
    match config.auth_mode {
        AuthMode::None => Ok(AuthContext {
            user: None,
            expiry: ConnectionExpiry::Never,
        }),
        AuthMode::Headers => {
            if !config.trusts_proxy_headers(peer_ip) {
                return Err(StatusCode::FORBIDDEN);
            }
            if let Some(ref secret) = config.proxy_secret {
                let supplied =
                    header_str(headers, &["x-palier-proxy-secret"]).ok_or(StatusCode::FORBIDDEN)?;
                if !ct_eq(supplied.as_bytes(), secret.as_bytes()) {
                    return Err(StatusCode::FORBIDDEN);
                }
            }
            Ok(AuthContext {
                user: Some(extract_user_from_headers(headers)),
                expiry: ConnectionExpiry::Never,
            })
        }
        AuthMode::Jwt => {
            let token = extract_jwt_token(headers).ok_or(StatusCode::UNAUTHORIZED)?;
            let now_since_epoch = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap_or(Duration::ZERO);
            let (user, expires_at) = verify_jwt(&token, config, now_since_epoch.as_secs())?;
            let expiry = match expires_at {
                Some(exp_secs) => ConnectionExpiry::Deadline(ConnectionDeadline::from_exp(
                    exp_secs,
                    now_since_epoch,
                )),
                None => ConnectionExpiry::Never,
            };
            Ok(AuthContext {
                user: Some(user),
                expiry,
            })
        }
    }
}

pub fn extract_user_with_peer(
    config: &ServerConfig,
    headers: &HeaderMap,
    peer_ip: Option<IpAddr>,
) -> Result<Option<UserInfo>, StatusCode> {
    extract_auth_with_peer(config, headers, peer_ip).map(|auth| auth.user)
}

fn header_str<'a>(headers: &'a HeaderMap, names: &[&str]) -> Option<&'a str> {
    for name in names {
        if let Some(val) = headers.get(*name).and_then(|v| v.to_str().ok()) {
            let trimmed = val.trim();
            if !trimmed.is_empty() {
                return Some(trimmed);
            }
        }
    }
    None
}

fn extract_user_from_headers(headers: &HeaderMap) -> UserInfo {
    let raw_id = header_str(headers, &["x-forwarded-user", "x-auth-request-user"]);
    let raw_email = header_str(headers, &["x-forwarded-email", "x-auth-request-email"]);
    let raw_name = header_str(
        headers,
        &[
            "x-forwarded-preferred-username",
            "x-auth-request-preferred-username",
            "x-forwarded-name",
        ],
    );
    let raw_groups = header_str(
        headers,
        &[
            "x-forwarded-groups",
            "x-auth-request-groups",
            "x-forwarded-roles",
        ],
    );

    if raw_id.is_none() && raw_email.is_none() {
        return UserInfo::default();
    }

    let id = raw_id.or(raw_email).unwrap_or_default().to_owned();
    let email = raw_email.unwrap_or_default().to_owned();
    let name = raw_name.map(str::to_owned).unwrap_or_else(|| id.clone());
    let mut roles = Vec::new();
    if let Some(g) = raw_groups {
        for role in g.split([',', ';']).map(str::trim).filter(|s| !s.is_empty()) {
            let owned = role.to_owned();
            if !roles.contains(&owned) {
                roles.push(owned);
            }
        }
    }

    UserInfo {
        authenticated: true,
        id,
        email,
        name,
        roles,
    }
}

fn extract_jwt_token(headers: &HeaderMap) -> Option<String> {
    if let Some(auth) = headers
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
    {
        let trimmed = auth.trim();
        if trimmed.len() > 7 && trimmed[..7].eq_ignore_ascii_case("bearer ") {
            let tok = trimmed[7..].trim();
            if !tok.is_empty() {
                return Some(tok.to_owned());
            }
        }
    }
    if let Some(cookie_hdr) = headers.get(header::COOKIE).and_then(|v| v.to_str().ok()) {
        for part in cookie_hdr.split(';') {
            if let Some((k, v)) = part.trim().split_once('=')
                && k.trim() == "palier_token"
            {
                let tok = v.trim();
                if !tok.is_empty() {
                    return Some(tok.to_owned());
                }
            }
        }
    }
    None
}

#[cfg(test)]
fn hmac_sha256(key: &[u8], msg: &[u8]) -> [u8; 32] {
    let signing_key = hmac::Key::new(hmac::HMAC_SHA256, key);
    let tag = hmac::sign(&signing_key, msg);
    let mut out = [0u8; 32];
    out.copy_from_slice(tag.as_ref());
    out
}

fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    let key = hmac::Key::new(hmac::HMAC_SHA256, b"palier:ct-eq:v1");
    let tag = hmac::sign(&key, b);
    hmac::verify(&key, a, tag.as_ref()).is_ok()
}

fn base64url_decode(input: &str) -> Option<Vec<u8>> {
    // Reject non-canonical '=' padding per RFC 7515 / RFC 7519.
    base64::engine::general_purpose::URL_SAFE_NO_PAD
        .decode(input)
        .ok()
}

fn parse_numeric_date(val: &Value) -> Option<u64> {
    if let Some(u) = val.as_u64() {
        return Some(u);
    }
    if let Some(i) = val.as_i64() {
        return u64::try_from(i).ok();
    }
    let f = val.as_f64()?;
    if f.is_finite() && f >= 0.0 && f.fract() == 0.0 && f < (u64::MAX as f64) {
        return Some(f as u64);
    }
    None
}

fn verify_jwt(
    token: &str,
    config: &ServerConfig,
    now_secs: u64,
) -> Result<(UserInfo, Option<u64>), StatusCode> {
    let mut parts = token.split('.');
    let header_b64 = parts.next().ok_or(StatusCode::UNAUTHORIZED)?;
    let payload_b64 = parts.next().ok_or(StatusCode::UNAUTHORIZED)?;
    let sig_b64 = parts.next().ok_or(StatusCode::UNAUTHORIZED)?;
    if parts.next().is_some() {
        return Err(StatusCode::UNAUTHORIZED);
    }

    let header_bytes = base64url_decode(header_b64).ok_or(StatusCode::UNAUTHORIZED)?;
    let payload_bytes = base64url_decode(payload_b64).ok_or(StatusCode::UNAUTHORIZED)?;
    let sig_bytes = base64url_decode(sig_b64).ok_or(StatusCode::UNAUTHORIZED)?;

    let header_val: Value =
        serde_json::from_slice(&header_bytes).map_err(|_| StatusCode::UNAUTHORIZED)?;
    let denied = StatusCode::UNAUTHORIZED;
    if header_val.get("crit").is_some() {
        return Err(denied);
    }
    let input = format!("{header_b64}.{payload_b64}");
    match (&config.jwks, &config.jwt_secret, header_val["alg"].as_str()) {
        (None, Some(secret), Some("HS256")) if !secret.is_empty() => {
            let key = hmac::Key::new(hmac::HMAC_SHA256, secret.as_bytes());
            if hmac::verify(&key, input.as_bytes(), &sig_bytes).is_err() {
                return Err(denied);
            }
        }
        (Some(set), None, Some("RS256")) => {
            let kid = header_val["kid"]
                .as_str()
                .filter(|s| !s.is_empty())
                .ok_or(denied)?;
            let mut candidates = set["keys"]
                .as_array()
                .ok_or(denied)?
                .iter()
                .filter(|k| k["kid"] == kid);
            let key = candidates.next().ok_or(denied)?;
            if candidates.next().is_some()
                || key["kty"] != "RSA"
                || key.get("alg").is_some_and(|v| v != "RS256")
                || key.get("use").is_some_and(|v| v != "sig")
                || key.get("key_ops").is_some_and(|v| {
                    !v.as_array()
                        .is_some_and(|ops| ops.iter().any(|op| op == "verify"))
                })
            {
                return Err(denied);
            }
            let part = |name: &str| key[name].as_str().and_then(base64url_decode).ok_or(denied);
            ring::signature::RsaPublicKeyComponents {
                n: part("n")?,
                e: part("e")?,
            }
            .verify(
                &ring::signature::RSA_PKCS1_2048_8192_SHA256,
                input.as_bytes(),
                &sig_bytes,
            )
            .map_err(|_| denied)?;
        }
        _ => return Err(denied),
    }

    let claims: serde_json::Map<String, Value> =
        serde_json::from_slice(&payload_bytes).map_err(|_| StatusCode::UNAUTHORIZED)?;

    if (config.jwks.is_some() || config.jwt_require_exp) && !claims.contains_key("exp") {
        return Err(denied);
    }
    if let Some(issuer) = &config.jwt_issuer
        && claims.get("iss").and_then(Value::as_str) != Some(issuer)
    {
        return Err(denied);
    }
    if let Some(aud) = &config.jwt_audience
        && !claims
            .get("aud")
            .is_some_and(|v| v == aud || v.as_array().is_some_and(|a| a.iter().any(|s| s == aud)))
    {
        return Err(denied);
    }
    let leeway = config.jwt_leeway_s;
    let mut expires_at = None;
    if let Some(exp) = claims.get("exp") {
        let exp_secs = parse_numeric_date(exp).ok_or(StatusCode::UNAUTHORIZED)?;
        let effective_exp = exp_secs.saturating_add(leeway);
        if now_secs >= effective_exp {
            return Err(StatusCode::UNAUTHORIZED);
        }
        expires_at = Some(effective_exp);
    }
    if let Some(nbf) = claims.get("nbf") {
        let nbf_secs = parse_numeric_date(nbf).ok_or(StatusCode::UNAUTHORIZED)?;
        if now_secs.saturating_add(leeway) < nbf_secs {
            return Err(StatusCode::UNAUTHORIZED);
        }
    }

    let email = claims
        .get("email")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_owned();
    let id = claims
        .get("sub")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .unwrap_or_else(|| email.clone());
    let name = claims
        .get("name")
        .or_else(|| claims.get("preferred_username"))
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .unwrap_or_else(|| id.clone());
    if id.is_empty() {
        return Err(denied);
    }
    let roles = extract_jwt_roles(&claims);

    Ok((
        UserInfo {
            authenticated: true,
            id,
            email,
            name,
            roles,
        },
        expires_at,
    ))
}

fn extract_jwt_roles(claims: &serde_json::Map<String, Value>) -> Vec<String> {
    let source = claims
        .get("roles")
        .or_else(|| claims.get("groups"))
        .or_else(|| claims.get("realm_access").and_then(|r| r.get("roles")));
    match source {
        Some(Value::Array(arr)) => arr
            .iter()
            .filter_map(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned)
            .collect(),
        Some(Value::String(s)) => s
            .split([',', ';', ' '])
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned)
            .collect(),
        _ => Vec::new(),
    }
}

/// Ensures `app.leave(&sid)` always runs even if an HTTP upgrade is aborted before `serve()` begins.
struct AttachedSession {
    updates: Option<broadcast::Receiver<Arc<str>>>,
    app: Arc<App>,
    sid: String,
    cleaned_up: bool,
    _conn_permit: Option<OwnedSemaphorePermit>,
}

impl Drop for AttachedSession {
    fn drop(&mut self) {
        self.updates.take();
        if !self.cleaned_up {
            self.app.leave(&self.sid);
        }
    }
}

/// A failed WebSocket handshake hides its status from the browser. Confirm
/// an owner mismatch only after checking the JWT or trusted proxy, without
/// attaching to the session, touching its lifetime or exposing its contents.
async fn session_check(
    State(app): State<Arc<App>>,
    Extension(PeerIp(peer_ip)): Extension<PeerIp>,
    headers: HeaderMap,
) -> Response {
    let respond = |status: StatusCode, mismatch: bool| {
        let mut out = HeaderMap::new();
        out.insert(
            header::CACHE_CONTROL,
            HeaderValue::from_static(CACHE_NO_STORE),
        );
        if mismatch {
            out.insert(HEADER_SESSION_MISMATCH, HeaderValue::from_static("1"));
        }
        (status, out).into_response()
    };
    if !same_origin(&headers) {
        return respond(StatusCode::FORBIDDEN, false);
    }
    if app.config.auth_mode == AuthMode::None {
        return respond(StatusCode::NO_CONTENT, false);
    }
    if app.is_draining() {
        return respond(StatusCode::SERVICE_UNAVAILABLE, false);
    }
    let user = match extract_user_with_peer(&app.config, &headers, peer_ip) {
        Ok(u) => u,
        Err(status) => return respond(status, false),
    };
    let Some(sid) = headers
        .get(&HEADER_SESSION_ID)
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .filter(|s| !s.is_empty() && s.len() <= 128)
    else {
        return respond(StatusCode::NO_CONTENT, false);
    };
    let limit_key = user
        .as_ref()
        .filter(|u| u.authenticated && !u.id.is_empty())
        .map(|u| format!("user:{}", u.id))
        .unwrap_or_else(|| rate_limit_key(&app, &headers, peer_ip, "session-check"));
    if let Err(retry_after) = app.check_rate_limit(&limit_key) {
        let mut resp = too_many_requests(retry_after);
        resp.headers_mut().insert(
            header::CACHE_CONTROL,
            HeaderValue::from_static(CACHE_NO_STORE),
        );
        return resp;
    }
    let incoming_owner = user
        .as_ref()
        .filter(|u| u.authenticated && !u.id.is_empty())
        .map(|u| u.id.as_str());
    // Match `App::join` ownership semantics: same owner (including role changes),
    // missing/expired sessions, and unowned sessions all return 204.
    let mismatch = app
        .with_session(sid, |s| {
            s.owner_user_id
                .as_deref()
                .is_some_and(|owner| incoming_owner != Some(owner))
        })
        .unwrap_or(false);
    if mismatch {
        respond(StatusCode::FORBIDDEN, true)
    } else {
        respond(StatusCode::NO_CONTENT, false)
    }
}

async fn connect(
    State(app): State<Arc<App>>,
    Extension(PeerIp(peer_ip)): Extension<PeerIp>,
    Extension(conn_permit): Extension<ConnPermit>,
    Extension(req_trace): Extension<RequestTrace>,
    Query(params): Query<Vec<(String, String)>>,
    headers: HeaderMap,
    upgrade: WebSocketUpgrade,
) -> Response {
    if app.is_draining() {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            [(header::RETRY_AFTER, "5")],
            "draining",
        )
            .into_response();
    }
    if !same_origin(&headers) {
        return (StatusCode::FORBIDDEN, "cross-origin connection refused").into_response();
    }
    let auth = match extract_auth_with_peer(&app.config, &headers, peer_ip) {
        Ok(a) => a,
        Err(status) => return (status, "unauthorized").into_response(),
    };
    let user = auth.user;
    let expiry = auth.expiry;
    // Transfer the single connection permit already acquired by `check_host` (never double-charge!).
    let Some(ws_permit) = conn_permit.take().or_else(|| app.try_acquire_connection()) else {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            [(header::RETRY_AFTER, "5")],
            "too many connections",
        )
            .into_response();
    };
    let session_trace_id = req_trace.trace_id;
    let mut wanted: Option<String> = None;
    let mut query: HashMap<String, Vec<String>> = HashMap::new();
    for (k, v) in params {
        if k == "sid" {
            if !v.is_empty() {
                wanted = Some(v);
            }
        } else {
            query.entry(k).or_default().push(v);
        }
    }
    let (sid, resumed, snapshot, updates) = match app
        .join_with_peer(wanted, query, user, Some(session_trace_id.clone()), peer_ip)
        .await
    {
        Ok(joined) => joined,
        Err(err) if err.kind() == io::ErrorKind::WouldBlock => {
            let mut resp_headers = HeaderMap::new();
            resp_headers.insert(header::RETRY_AFTER, HeaderValue::from_static("5"));
            return (
                StatusCode::SERVICE_UNAVAILABLE,
                resp_headers,
                err.to_string(),
            )
                .into_response();
        }
        Err(err) if err.kind() == io::ErrorKind::PermissionDenied => {
            return (StatusCode::FORBIDDEN, "session belongs to another user").into_response();
        }
        Err(err) => {
            return (StatusCode::INTERNAL_SERVER_ERROR, err.to_string()).into_response();
        }
    };
    let mut attached = AttachedSession {
        updates: Some(updates),
        app: app.clone(),
        sid,
        cleaned_up: false,
        _conn_permit: Some(ws_permit),
    };
    if expiry.is_expired() {
        let sid = attached.sid.clone();
        attached.updates.take();
        attached.cleaned_up = true;
        app.leave(&sid);
        if app.config.cancel_on_disconnect {
            app.cancel_if_detached(&sid).await;
        }
        return (StatusCode::UNAUTHORIZED, "unauthorized").into_response();
    }
    upgrade
        .max_message_size(MAX_MESSAGE)
        .on_upgrade(move |socket| {
            serve(
                attached,
                resumed,
                snapshot,
                session_trace_id,
                expiry,
                socket,
            )
        })
}

async fn serve(
    attached: AttachedSession,
    resumed: bool,
    snapshot: Arc<str>,
    session_trace_id: String,
    expiry: ConnectionExpiry,
    socket: WebSocket,
) {
    let (writer, reader) = socket.split();
    serve_io(
        attached,
        resumed,
        snapshot,
        session_trace_id,
        expiry,
        writer,
        reader,
    )
    .await;
}

async fn serve_io<W, R, E>(
    mut attached: AttachedSession,
    resumed: bool,
    snapshot: Arc<str>,
    session_trace_id: String,
    expiry: ConnectionExpiry,
    mut writer: W,
    mut reader: R,
) where
    W: Sink<Message> + Unpin,
    R: Stream<Item = Result<Message, E>> + Unpin,
    E: std::fmt::Display,
{
    let app = attached.app.clone();
    let sid = attached.sid.clone();
    let mut updates = attached.updates.take().expect("receiver present");
    let mut shutdown = app.shutdown_watch();

    if expiry.is_expired() {
        let frame = CloseFrame {
            code: WS_CLOSE_TOKEN_EXPIRED,
            reason: "token expired".into(),
        };
        let _ = tokio::time::timeout(
            Duration::from_secs(1),
            writer.send(Message::Close(Some(frame))),
        )
        .await;
        drop(updates);
        attached.cleaned_up = true;
        app.leave(&sid);
        if app.config.cancel_on_disconnect {
            app.cancel_if_detached(&sid).await;
        }
        return;
    }

    let Some((chat, replay_context)) =
        app.with_session(&sid, |s| (s.chat.clone(), s.opened.replay_context.clone()))
    else {
        drop(updates);
        attached.cleaned_up = true;
        app.leave(&sid);
        return;
    };
    let (refresh, mut resync) = tokio::sync::mpsc::channel::<()>(1);
    let mut expiry_read = expiry.clone();
    let mut expiry_write = expiry.clone();

    enum WriteTick {
        Continue,
        Frame(Arc<str>),
        Ping,
        CloseShutdown,
        Stop,
    }

    let exit = {
        let read = async {
            let mut expired = std::pin::pin!(expiry_read.wait_expired());
            loop {
                let next = tokio::select! {
                    biased;
                    _ = &mut expired => return CloseReason::TokenExpired,
                    item = reader.next() => item,
                };
                let Some(result) = next else { break };
                if expiry.is_expired() {
                    return CloseReason::TokenExpired;
                }
                let message = match result {
                    Ok(message) => message,
                    Err(err) => {
                        let reason = err.to_string().to_ascii_lowercase();
                        return if ["too long", "size", "exceed", "capacity"]
                            .iter()
                            .any(|marker| reason.contains(marker))
                        {
                            CloseReason::Oversize
                        } else {
                            CloseReason::Normal
                        };
                    }
                };
                let text = match message {
                    Message::Text(text) => text,
                    Message::Close(_) => break,
                    _ => continue,
                };
                let Ok(Value::Object(mut map)) = serde_json::from_str::<Value>(&text) else {
                    continue;
                };
                if expiry.is_expired() {
                    return CloseReason::TokenExpired;
                }
                // Only the authenticated socket supplies the sid. Neither control is a view intent.
                match map.get("op").and_then(Value::as_str) {
                    Some("chat_stop") => {
                        if let (Some(Value::String(conversation)), Some(Value::String(run))) =
                            (map.get("conversation"), map.get("run"))
                            && chat.request_stop(conversation, run)
                        {
                            app.stop_chat(&sid, conversation, run).await;
                        }
                    }
                    Some("chat_resync") => {
                        let _ = refresh.try_send(());
                    }
                    Some(_) => continue,
                    None => {
                        let event_trace = map
                            .remove("_trace_id")
                            .and_then(|v| match v {
                                Value::String(s) => {
                                    let trimmed = s.trim();
                                    is_safe_request_id(trimmed).then(|| trimmed.to_owned())
                                }
                                _ => None,
                            })
                            .unwrap_or_else(|| session_trace_id.clone());
                        app.send_events(&sid, Value::Object(map), Some(event_trace))
                            .await;
                    }
                }
            }
            CloseReason::Normal
        };
        let write = async {
            let mut expired = std::pin::pin!(expiry_write.wait_expired());
            let (initial, mut deltas) = chat.subscribe(true);
            let hello = serde_json::json!({
                "op": "hello",
                "sid": sid,
                "resumed": resumed,
                "replay_context": replay_context,
            })
            .to_string();
            for initial_frame in [
                Some(Message::Text(hello.into())),
                Some(Message::Text(snapshot.as_ref().into())),
                initial.map(|frame| Message::Text(frame.as_ref().into())),
            ]
            .into_iter()
            .flatten()
            {
                if expiry.is_expired() {
                    return CloseReason::TokenExpired;
                }
                let sent = tokio::select! {
                    biased;
                    _ = &mut expired => return CloseReason::TokenExpired,
                    changed = shutdown.changed() => {
                        if changed.is_err() || *shutdown.borrow() {
                            return CloseReason::Normal;
                        }
                        continue;
                    }
                    _ = tokio::time::sleep(Duration::from_secs(30)) => return CloseReason::Normal,
                    res = writer.send(initial_frame) => res,
                };
                if sent.is_err() {
                    return CloseReason::Normal;
                }
            }

            let ping_every = app.config.ws_ping_interval.max(Duration::from_secs(1));
            let mut heartbeat = tokio::time::interval(ping_every);
            heartbeat.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
            heartbeat.tick().await;
            loop {
                if expiry.is_expired() {
                    return CloseReason::TokenExpired;
                }
                let tick = tokio::select! {
                    biased;
                    _ = &mut expired => return CloseReason::TokenExpired,
                    tick = async {
                        tokio::select! {
                            changed = shutdown.changed() => {
                                if changed.is_err() || *shutdown.borrow() {
                                    WriteTick::CloseShutdown
                                } else {
                                    WriteTick::Continue
                                }
                            }
                            update = updates.recv() => match update {
                                Ok(text) => WriteTick::Frame(text),
                                Err(RecvError::Lagged(_)) => match app.with_session(&sid, |session| {
                                    updates = updates.resubscribe();
                                    session.snapshot()
                                }) {
                                    Some(snap) => WriteTick::Frame(snap),
                                    None => WriteTick::Stop,
                                },
                                Err(RecvError::Closed) => WriteTick::Stop,
                            },
                            update = deltas.recv() => match update {
                                Ok(text) => WriteTick::Frame(text),
                                Err(RecvError::Lagged(_)) => {
                                    let (snapshot, tail) = chat.subscribe(false);
                                    deltas = tail;
                                    match snapshot {
                                        Some(snap) => WriteTick::Frame(snap),
                                        None => WriteTick::Stop,
                                    }
                                }
                                Err(RecvError::Closed) => WriteTick::Stop,
                            },
                            Some(()) = resync.recv() => {
                                let (snapshot, tail) = chat.subscribe(false);
                                deltas = tail;
                                match snapshot {
                                    Some(snap) => WriteTick::Frame(snap),
                                    None => WriteTick::Stop,
                                }
                            }
                            _ = heartbeat.tick() => WriteTick::Ping,
                        }
                    } => tick,
                };
                let outbound = match tick {
                    WriteTick::Continue => continue,
                    WriteTick::Stop => return CloseReason::Normal,
                    WriteTick::CloseShutdown => {
                        let _ = writer.send(Message::Close(None)).await;
                        return CloseReason::Normal;
                    }
                    WriteTick::Ping => Message::Ping(Vec::new().into()),
                    WriteTick::Frame(frame) => Message::Text(frame.as_ref().into()),
                };
                if expiry.is_expired() {
                    return CloseReason::TokenExpired;
                }
                let sent = tokio::select! {
                    biased;
                    _ = &mut expired => return CloseReason::TokenExpired,
                    changed = shutdown.changed() => {
                        if changed.is_err() || *shutdown.borrow() {
                            let _ = tokio::time::timeout(
                                Duration::from_secs(1),
                                writer.send(Message::Close(None)),
                            )
                            .await;
                            return CloseReason::Normal;
                        }
                        continue;
                    }
                    _ = tokio::time::sleep(Duration::from_secs(30)) => return CloseReason::Normal,
                    res = writer.send(outbound) => res,
                };
                if sent.is_err() {
                    return CloseReason::Normal;
                }
            }
        };
        // Two independently polled futures: a blocked socket write cannot starve Stop.
        let mut read = std::pin::pin!(read);
        let mut write = std::pin::pin!(write);
        tokio::select! {
            reason = &mut read => reason,
            reason = &mut write => {
                if reason == CloseReason::TokenExpired {
                    // Allow an already-admitted pre-expiry worker frame to complete
                    // before closing; `read` exits immediately on `expiry` right after.
                    let _ = tokio::time::timeout(Duration::from_millis(250), &mut read).await;
                }
                reason
            }
        }
    };
    match exit {
        CloseReason::Oversize => {
            let frame = CloseFrame {
                code: 1009,
                reason: "message too large".into(),
            };
            let _ = tokio::time::timeout(
                Duration::from_secs(1),
                writer.send(Message::Close(Some(frame))),
            )
            .await;
        }
        CloseReason::TokenExpired => {
            let frame = CloseFrame {
                code: WS_CLOSE_TOKEN_EXPIRED,
                reason: "token expired".into(),
            };
            let _ = tokio::time::timeout(
                Duration::from_secs(1),
                writer.send(Message::Close(Some(frame))),
            )
            .await;
        }
        CloseReason::Normal => {}
    }
    drop(updates);
    attached.cleaned_up = true;
    app.leave(&sid);
    if app.config.cancel_on_disconnect {
        app.cancel_if_detached(&sid).await;
    }
}

#[cfg(test)]
#[path = "http_tests.rs"]
mod tests;
