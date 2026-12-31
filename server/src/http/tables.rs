//! HTTP endpoints for Arrow table paging, streaming CSV/XLSX/IPC exports, and session assets.

use std::fmt::Write as _;
use std::io;
use std::sync::Arc;

use axum::body::{Body, Bytes};
use axum::extract::{Extension, Path, Query, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode, header};
use axum::response::{IntoResponse, Response};
use axum::Json;
use futures_util::StreamExt;

use crate::app::App;
use crate::tables::{Order, TableExport, TableFilter};

use super::{
    HEADER_ARROW_MORSELS, HEADER_ARROW_ROWS, PeerIp, check_session_owner, rate_limit_key,
    too_many_requests,
};

pub(super) fn safe_filename(raw: &str) -> String {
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
pub(super) fn content_disposition_attachment(raw: &str) -> HeaderValue {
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
    pub(super) offset: usize,
    pub(super) limit: usize,
    pub(super) order: Option<Order>,
    pub(super) filter: TableFilter,
    pub(super) format: String,
    pub(super) filename: Option<String>,
}

pub(super) fn parse_table_params(params: Vec<(String, String)>) -> Result<ParsedTableParams, String> {
    let mut offset = 0usize;
    let mut limit = 0usize;
    let mut sort: Option<usize> = None;
    let mut desc = false;
    let mut query: Option<String> = None;
    let mut column_filters: Vec<(usize, String)> = Vec::new();
    let mut format = "csv".to_owned();
    let mut filename: Option<String> = None;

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
    })
}

async fn remote_response(
    app: Arc<App>,
    sid: String,
    name: String,
    parsed: ParsedTableParams,
    export: bool,
) -> Response {
    if !app
        .with_session(&sid, |s| s.remote_result(&name))
        .unwrap_or(false)
    {
        return StatusCode::NOT_FOUND.into_response();
    }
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
    let Ok(reader) = crate::remote::Read::new(app, sid, credit, export) else {
        return StatusCode::TOO_MANY_REQUESTS.into_response();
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
    match reader.export(xlsx).await {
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

pub(super) async fn table_page(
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
fn streaming_export(mut export: TableExport) -> Result<Body, arrow_schema::ArrowError> {
    let first = export.next_chunk()?;
    if export.finished() {
        return Ok(Body::from(first));
    }
    let head = futures_util::stream::iter([Ok::<Bytes, io::Error>(Bytes::from(first))]);
    let rest = futures_util::stream::unfold(Some(export), |state| async move {
        let mut export = state?;
        let result = tokio::task::spawn_blocking(move || {
            let bytes = export.next_chunk()?;
            Ok::<_, arrow_schema::ArrowError>((bytes, export))
        })
        .await;
        Some(match result {
            Ok(Ok((bytes, export))) => (
                Ok(Bytes::from(bytes)),
                (!export.finished()).then_some(export),
            ),
            Ok(Err(err)) => (Err(io::Error::other(err)), None),
            Err(err) => (Err(io::Error::other(err)), None),
        })
    });
    Ok(Body::from_stream(head.chain(rest)))
}

pub(super) async fn table_export(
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
                .export_xlsx(parsed.order, &parsed.filter)
                .and_then(streaming_export)
        } else {
            table
                .export_csv(parsed.order, &parsed.filter)
                .and_then(streaming_export)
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

pub(super) async fn table_arrow(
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
    let exported = tokio::task::spawn_blocking(move || {
        let export = table.export_arrow_stream(parsed.order, &parsed.filter)?;
        let rows = export.rows();
        let morsels = export.morsels();
        streaming_export(export).map(|body| (body, rows, morsels))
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

pub(super) async fn session_asset(
    State(app): State<Arc<App>>,
    Extension(PeerIp(peer_ip)): Extension<PeerIp>,
    Path((sid, name)): Path<(String, String)>,
    headers: HeaderMap,
) -> Response {
    if let Err(status) = check_session_owner(&app, &headers, peer_ip, &sid) {
        return status.into_response();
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

