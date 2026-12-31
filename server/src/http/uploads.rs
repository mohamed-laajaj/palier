//! Streaming file uploads with per-session/global quotas and 0600 disk spooling.

use std::io::{self, Write};
use std::path::PathBuf;
use std::pin::Pin;
use std::sync::Arc;

use axum::body::{Body, BodyDataStream, Bytes};
use axum::extract::{Extension, Path, Query, State};
use axum::http::{HeaderMap, StatusCode, header};
use axum::response::{IntoResponse, Response};
use axum::Json;
use futures_util::Stream;
use serde::Deserialize;

use crate::app::{App, DISK_UPLOAD_THRESHOLD, UploadPayload, UploadResult, open_secure_temp_file};

use super::{
    MAX_UPLOAD, PeerIp, check_session_owner, rate_limit_key, safe_filename, same_origin,
    too_many_requests,
};

#[derive(Deserialize)]
pub(super) struct UploadQuery {
    #[serde(default)]
    pub(super) control: String,
    #[serde(default)]
    pub(super) token: String,
    #[serde(default)]
    pub(super) name: String,
    #[serde(default)]
    pub(super) mime: String,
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

#[derive(Debug)]
pub(super) enum StreamUploadError {
    TooLarge,
    Read(String),
    Io(io::Error),
}

async fn next_body_chunk(
    stream: &mut Pin<&mut BodyDataStream>,
) -> Option<Result<Bytes, axum::Error>> {
    std::future::poll_fn(|cx| stream.as_mut().poll_next(cx)).await
}

/// Stream an HTTP upload body chunk by chunk without buffering large files in RAM.
/// - Enforces `max_bytes` incrementally and immediately deletes any partial temp file on overflow or error.
/// - Buffers in a small `Vec<u8>` up to `DISK_UPLOAD_THRESHOLD` (256 KiB), then spills to a hardened
///   `0600` (`O_NOFOLLOW`, `create_new`) temp file and frees the buffer immediately.
pub(super) async fn stream_upload_body(
    upload_dir: PathBuf,
    file_id: String,
    body: Body,
    max_bytes: usize,
) -> Result<UploadPayload, StreamUploadError> {
    let stream = body.into_data_stream();
    let mut stream = std::pin::pin!(stream);
    let mut buf: Vec<u8> = Vec::new();
    let mut total: usize = 0;
    let mut spooled: Option<std::fs::File> = None;
    let tmp_path = upload_dir.join(format!("{file_id}.tmp"));
    let final_path = upload_dir.join(format!("{file_id}.upload"));
    let mut guard: Option<TempFileGuard> = None;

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
        Ok(UploadPayload::File {
            path: final_path,
            size: total,
        })
    } else {
        Ok(UploadPayload::Memory(buf))
    }
}

pub(super) async fn upload_file(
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
    let payload = match stream_upload_body(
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
        .upload_streamed(&sid, file_id, name.clone(), mime.clone(), payload)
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

