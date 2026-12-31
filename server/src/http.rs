//! Routes: the page, its assets, the WebSocket, uploads, downloads, metrics and table pages.

use std::collections::HashMap;
use std::fmt::Write as _;
use std::net::{IpAddr, SocketAddr};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use axum::body::{Body, Bytes};
use axum::extract::connect_info::ConnectInfo;
use axum::extract::{DefaultBodyLimit, Extension, Query, Request, State};
use axum::http::{HeaderMap, HeaderName, HeaderValue, StatusCode, header};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use sha2::{Digest, Sha256};
use tokio::sync::OwnedSemaphorePermit;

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

use crate::app::{App, AuthMode};
use crate::session::Session;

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
            && let Some(ip) = header_str(headers, &["x-forwarded-for", "x-real-ip"])
                .and_then(|raw| raw.split(',').next())
                .map(str::trim)
                .filter(|s| !s.is_empty())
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
    if etag_matches(req_headers, &etag) {
        return (StatusCode::NOT_MODIFIED, headers).into_response();
    }
    if let Ok(ct) = HeaderValue::from_str(&content_type) {
        headers.insert(header::CONTENT_TYPE, ct);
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


mod auth;
mod tables;
mod trace;
mod uploads;
mod ws;

#[cfg(test)]
pub use auth::extract_user;
pub use auth::extract_user_with_peer;
use auth::{ct_eq, header_str};
#[cfg(test)]
pub use trace::extract_or_generate_trace;
use tables::{safe_filename, session_asset, table_arrow, table_export, table_page};
use trace::resolve_request_trace;
use uploads::upload_file;
use ws::{connect, session_check};

/// A local app answers only to local names, so that a web page cannot reach it
/// by pointing its own domain at 127.0.0.1. Also attaches W3C `traceparent`
/// and `X-Request-Id` to every HTTP response.
async fn check_host(State(app): State<Arc<App>>, mut request: Request, next: Next) -> Response {
    let Some(conn_permit) = app.try_acquire_connection() else {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            [(header::RETRY_AFTER, "5")],
            "too many connections",
        )
            .into_response();
    };
    let permit_holder = ConnPermit::new(conn_permit);
    let peer_ip = request
        .extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ci| ci.0.ip());
    let (request_id, trace_id, traceparent) = resolve_request_trace(request.headers());
    request.extensions_mut().insert(PeerIp(peer_ip));
    request.extensions_mut().insert(permit_holder.clone());
    request.extensions_mut().insert(RequestTrace { trace_id });
    let host = host_of(request.headers()).unwrap_or_default();
    let mut response =
        if app.local_only && !matches!(name_of(host), "localhost" | "127.0.0.1" | "[::1]") {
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

fn name_of(host: &str) -> &str {
    match host.rsplit_once(':') {
        Some((name, port)) if port.bytes().all(|b| b.is_ascii_digit()) => name,
        _ => host,
    }
}

/// Browsers let any site open a WebSocket: only accept our own page.
fn same_origin(headers: &HeaderMap) -> bool {
    let origin = headers.get(header::ORIGIN).and_then(|o| o.to_str().ok());
    match origin {
        None => true, // not a browser
        Some(origin) => origin.split_once("://").map(|(_, host)| host) == host_of(headers),
    }
}

#[cfg(test)]
mod tests;

