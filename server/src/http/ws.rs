//! WebSocket session lifecycle, per-connection JWT expiry enforcement, and `/session-check`.

use std::collections::HashMap;
use std::io;
use std::sync::Arc;
use std::time::Duration;

use axum::extract::ws::{CloseFrame, Message, WebSocket, WebSocketUpgrade};
use axum::extract::{Extension, Query, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode, header};
use axum::response::{IntoResponse, Response};
use futures_util::{Sink, SinkExt, Stream, StreamExt};
use serde_json::Value;
use tokio::sync::broadcast::error::RecvError;
use tokio::sync::{OwnedSemaphorePermit, broadcast};

use crate::app::{App, AuthMode};

use super::auth::{CloseReason, ConnectionExpiry, extract_auth_with_peer, extract_user_with_peer};
use super::trace::is_safe_request_id;
use super::{
    CACHE_NO_STORE, ConnPermit, HEADER_SESSION_ID, HEADER_SESSION_MISMATCH, MAX_MESSAGE, PeerIp,
    RequestTrace, WS_CLOSE_TOKEN_EXPIRED, rate_limit_key, same_origin, too_many_requests,
};

/// Ensures `app.leave(&sid)` always runs even if an HTTP upgrade is aborted before `serve()` begins.
pub(super) struct AttachedSession {
    pub(super) updates: Option<broadcast::Receiver<Arc<str>>>,
    pub(super) app: Arc<App>,
    pub(super) sid: String,
    pub(super) cleaned_up: bool,
    pub(super) _conn_permit: Option<OwnedSemaphorePermit>,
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
pub(super) async fn session_check(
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

pub(super) async fn connect(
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
        .join(wanted, query, user, Some(session_trace_id.clone()))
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

pub(super) async fn serve_io<W, R, E>(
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

