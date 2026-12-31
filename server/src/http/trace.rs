//! W3C `traceparent` and `X-Request-Id` extraction and generation.

use std::fmt::Write as _;
use std::sync::atomic::{AtomicU64, Ordering};

use axum::http::HeaderMap;

use super::{HEADER_REQUEST_ID, HEADER_TRACEPARENT};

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

pub(super) fn is_nonzero_hex(s: &str, expected_len: usize) -> bool {
    s.len() == expected_len
        && s.bytes().all(|b| b.is_ascii_hexdigit())
        && s.bytes().any(|b| b != b'0')
}

pub(super) fn is_safe_request_id(s: &str) -> bool {
    let len = s.len();
    (1..=64).contains(&len)
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
}

pub(super) fn parse_w3c_traceparent(raw: &str) -> Option<(String, String)> {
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

pub(super) fn resolve_request_trace(headers: &HeaderMap) -> (String, String, String) {
    let (trace_id, traceparent) = extract_or_generate_trace(headers);
    let request_id = extract_safe_request_id(headers)
        .map(str::to_owned)
        .unwrap_or_else(|| trace_id.clone());
    (request_id, trace_id, traceparent)
}

