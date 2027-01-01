//! Wire format shared with the Python worker.
//!
//! A frame is `u32 json length, u32 blob length, json, blob`, big endian.
//! Deserializes via a flat struct (no `#[serde(tag)]` buffering) so large
//! payloads (`props`, `params`) remain `Box<RawValue>` without inner parsing.

use std::collections::HashMap;
use std::io;

use serde::{Deserialize, Serialize};
use serde_json::Value;
use serde_json::value::RawValue;
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};

const MAX_FRAME: u32 = 1 << 30;

/// Authenticated (or anonymous) user metadata forwarded to the Python worker.
#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq, Eq)]
pub struct UserInfo {
    pub authenticated: bool,
    pub id: String,
    pub email: String,
    pub name: String,
    pub roles: Vec<String>,
}

/// Sent to the worker.
#[derive(Debug, Serialize)]
#[serde(tag = "type", rename_all = "lowercase")]
pub enum ToWorker<'a> {
    Open {
        sid: &'a str,
        query: &'a HashMap<String, Vec<String>>,
        #[serde(skip_serializing_if = "Option::is_none")]
        user: Option<&'a UserInfo>,
        #[serde(skip_serializing_if = "Option::is_none")]
        trace_id: Option<String>,
    },
    /// Restoring is a fresh interpreter, not an Events replay. The checkpoint
    /// travels only on the private worker pipe, never in the browser snapshot.
    #[serde(rename = "open")]
    Restore {
        sid: &'a str,
        query: &'a HashMap<String, Vec<String>>,
        #[serde(skip_serializing_if = "Option::is_none")]
        user: Option<&'a UserInfo>,
        #[serde(skip_serializing_if = "Option::is_none")]
        trace_id: Option<String>,
        restore: &'a RawValue,
    },
    Events {
        sid: &'a str,
        values: Value,
        #[serde(skip_serializing_if = "Option::is_none")]
        trace_id: Option<String>,
    },
    Remote {
        sid: &'a str,
        request: Value,
    },
    Upload {
        sid: &'a str,
        id: &'a str,
        name: &'a str,
        mime: &'a str,
        #[serde(skip_serializing_if = "Option::is_none")]
        path: Option<&'a str>,
    },
    #[serde(rename = "chat_stop")]
    ChatStop {
        sid: &'a str,
        conversation: &'a str,
        run: &'a str,
    },
    Cancel {
        sid: &'a str,
    },
    /// The browser is back: finish a run that was cancelled when it left.
    Resume {
        sid: &'a str,
        values: Option<&'a HashMap<String, Vec<String>>>,
    },
    /// Ordered after the last admitted event. This is not a request to cancel.
    Drain {
        sid: &'a str,
    },
    Close {
        sid: &'a str,
    },
    Invalidate {
        sid: &'a str,
    },
}

/// Received from the worker.
#[derive(Debug)]
pub enum FromWorker {
    Set {
        sid: String,
        id: String,
        parent: String,
        order: Box<RawValue>,
        kind: String,
        widget: bool,
        props: Box<RawValue>,
    },
    Chat {
        sid: String,
        event: Value,
    },
    Del {
        sid: String,
        id: String,
    },
    Remote {
        sid: String,
        id: String,
        params: Box<RawValue>,
    },
    Table {
        sid: String,
        name: String,
    },
    TableSlice {
        sid: String,
        name: String,
        previous: String,
        base: String,
    },
    Asset {
        sid: String,
        name: String,
        mime: String,
        filename: Option<String>,
    },
    Page {
        sid: String,
        rest: serde_json::Map<String, Value>,
    },
    Run {
        sid: String,
        rest: serde_json::Map<String, Value>,
    },
    Checkpoint {
        sid: String,
        state: Option<Box<RawValue>>,
    },
    Reset {
        sid: String,
    },
    Query {
        sid: String,
        params: Box<RawValue>,
    },
    Toast {
        sid: String,
        body: String,
        icon: Option<String>,
    },
    UploadFreed {
        sid: String,
        bytes: usize,
        file_id: Option<String>,
        file_ids: Vec<String>,
    },
    /// One application failure. The worker already wrote its journal line:
    /// the reference and the position stay on the private pipe.
    AppError,
    Drained {
        sid: String,
    },
    Ready,
    Invalidate,
}

impl FromWorker {
    pub fn session_id(&self) -> Option<&str> {
        match self {
            Self::Set { sid, .. }
            | Self::Del { sid, .. }
            | Self::Chat { sid, .. }
            | Self::Remote { sid, .. }
            | Self::Table { sid, .. }
            | Self::TableSlice { sid, .. }
            | Self::Asset { sid, .. }
            | Self::Page { sid, .. }
            | Self::Run { sid, .. }
            | Self::Checkpoint { sid, .. }
            | Self::Reset { sid }
            | Self::Query { sid, .. }
            | Self::Toast { sid, .. }
            | Self::UploadFreed { sid, .. }
            | Self::Drained { sid } => Some(sid),
            Self::AppError | Self::Ready | Self::Invalidate => None,
        }
    }
}

/// Flat wire envelope: avoids `#[serde(tag)]` buffering so `Box<RawValue>` works zero-copy.
#[derive(Deserialize)]
struct WireEnvelope {
    op: String,
    #[serde(default)]
    sid: String,
    id: Option<String>,
    parent: Option<String>,
    order: Option<Box<RawValue>>,
    kind: Option<String>,
    widget: Option<bool>,
    props: Option<Box<RawValue>>,
    #[serde(rename = "ref")]
    ref_name: Option<String>,
    previous_table: Option<String>,
    base_table: Option<String>,
    mime: Option<String>,
    filename: Option<String>,
    params: Option<Box<RawValue>>,
    state: Option<Box<RawValue>>,
    body: Option<String>,
    icon: Option<String>,
    // Page / Run fields (small scalars only)
    title: Option<Value>,
    layout: Option<Value>,
    theme: Option<Value>,
    design_theme: Option<Value>,
    locale: Option<Value>,
    busy: Option<Value>,
    cancelled: Option<bool>,
    forced: Option<bool>,
    restored: Option<bool>,
    ms: Option<Value>,
    ran: Option<Value>,
    visited: Option<Value>,
    total: Option<Value>,
    native: Option<Value>,
    execution: Option<Value>,
    rejected: Option<Value>,
    #[serde(alias = "bytes_freed")]
    bytes: Option<usize>,
    #[serde(default)]
    file_id: Option<String>,
    #[serde(default)]
    file_ids: Vec<String>,
}

fn parse_worker_frame(bytes: &[u8]) -> io::Result<FromWorker> {
    let env: WireEnvelope = serde_json::from_slice(bytes)?;
    let missing = |field| io::Error::new(io::ErrorKind::InvalidData, format!("missing {field}"));
    match env.op.as_str() {
        "set" => Ok(FromWorker::Set {
            sid: env.sid,
            id: env.id.ok_or_else(|| missing("id"))?,
            parent: env.parent.ok_or_else(|| missing("parent"))?,
            order: env.order.ok_or_else(|| missing("order"))?,
            kind: env.kind.ok_or_else(|| missing("kind"))?,
            widget: env.widget.unwrap_or(false),
            props: env.props.ok_or_else(|| missing("props"))?,
        }),
        "del" => Ok(FromWorker::Del {
            sid: env.sid,
            id: env.id.ok_or_else(|| missing("id"))?,
        }),
        "chat" => Ok(FromWorker::Chat {
            sid: env.sid,
            event: serde_json::from_str(env.params.ok_or_else(|| missing("params"))?.get())?,
        }),
        "remote" => Ok(FromWorker::Remote {
            sid: env.sid,
            id: env.id.ok_or_else(|| missing("id"))?,
            params: env.params.ok_or_else(|| missing("params"))?,
        }),
        "table" => Ok(FromWorker::Table {
            sid: env.sid,
            name: env.ref_name.ok_or_else(|| missing("ref"))?,
        }),
        "table_slice" => Ok(FromWorker::TableSlice {
            sid: env.sid,
            name: env.ref_name.ok_or_else(|| missing("ref"))?,
            previous: env
                .previous_table
                .ok_or_else(|| missing("previous_table"))?,
            base: env.base_table.ok_or_else(|| missing("base_table"))?,
        }),
        "asset" => Ok(FromWorker::Asset {
            sid: env.sid,
            name: env.ref_name.ok_or_else(|| missing("ref"))?,
            mime: env
                .mime
                .unwrap_or_else(|| "application/octet-stream".into()),
            filename: env.filename,
        }),
        "page" => {
            let mut rest = serde_json::Map::new();
            if let Some(v) = env.title {
                rest.insert("title".into(), v);
            }
            if let Some(v) = env.icon {
                rest.insert("icon".into(), Value::String(v));
            }
            if let Some(v) = env.layout {
                rest.insert("layout".into(), v);
            }
            if let Some(v) = env.theme {
                rest.insert("theme".into(), v);
            }
            if let Some(v) = env.design_theme {
                rest.insert("design_theme".into(), v);
            }
            if let Some(v) = env.locale {
                rest.insert("locale".into(), v);
            }
            Ok(FromWorker::Page { sid: env.sid, rest })
        }
        "run" => {
            let mut rest = serde_json::Map::new();
            if let Some(v) = env.busy {
                rest.insert("busy".into(), v);
            }
            if let Some(v) = env.cancelled {
                rest.insert("cancelled".into(), Value::Bool(v));
            }
            if let Some(v) = env.forced {
                rest.insert("forced".into(), Value::Bool(v));
            }
            if let Some(v) = env.restored {
                rest.insert("restored".into(), Value::Bool(v));
            }
            if let Some(v) = env.ms {
                rest.insert("ms".into(), v);
            }
            if let Some(v) = env.ran {
                rest.insert("ran".into(), v);
            }
            if let Some(v) = env.visited {
                rest.insert("visited".into(), v);
            }
            if let Some(v) = env.total {
                rest.insert("total".into(), v);
            }
            if let Some(v) = env.native {
                rest.insert("native".into(), v);
            }
            if let Some(v) = env.execution {
                rest.insert("execution".into(), v);
            }
            if let Some(v) = env.rejected {
                rest.insert("rejected".into(), v);
            }
            Ok(FromWorker::Run { sid: env.sid, rest })
        }
        "reset" => Ok(FromWorker::Reset { sid: env.sid }),
        "checkpoint" => Ok(FromWorker::Checkpoint {
            sid: env.sid,
            state: env.state,
        }),
        "query" => Ok(FromWorker::Query {
            sid: env.sid,
            params: env.params.ok_or_else(|| missing("params"))?,
        }),
        "toast" => Ok(FromWorker::Toast {
            sid: env.sid,
            body: env.body.unwrap_or_default(),
            icon: env.icon,
        }),
        "upload_freed" => Ok(FromWorker::UploadFreed {
            sid: env.sid,
            bytes: env.bytes.unwrap_or(0),
            file_id: env.file_id,
            file_ids: env.file_ids,
        }),
        "app_error" => Ok(FromWorker::AppError),
        "drained" => Ok(FromWorker::Drained { sid: env.sid }),
        "ready" => Ok(FromWorker::Ready),
        "invalidate" => Ok(FromWorker::Invalidate),
        other => Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("unknown op: {other}"),
        )),
    }
}

#[derive(Deserialize)]
struct RefOnly<'a> {
    #[serde(rename = "ref")]
    r: Option<&'a str>,
    asset_ref: Option<&'a str>,
}

/// Extract a table reference without parsing unrelated element props.
pub fn extract_ref(kind: &str, props: &RawValue) -> Option<String> {
    if !matches!(kind, "dataframe" | "data_editor" | "chart") {
        return None;
    }
    serde_json::from_str::<RefOnly<'_>>(props.get())
        .ok()
        .and_then(|found| found.r.map(str::to_owned))
}

/// Extract the session asset reference owned by an element, including across
/// transient `spinner` or `error` placeholders for that same element.
pub fn extract_asset_ref(kind: &str, props: &RawValue) -> Option<String> {
    if !matches!(
        kind,
        "component" | "plotly" | "download_button" | "image" | "logo" | "spinner" | "error"
    ) {
        return None;
    }
    let found = serde_json::from_str::<RefOnly<'_>>(props.get()).ok()?;
    match kind {
        "spinner" | "error" => found.asset_ref.map(str::to_owned),
        _ => found.r.or(found.asset_ref).map(str::to_owned),
    }
}

pub async fn write<W: AsyncWrite + Unpin>(out: &mut W, message: &ToWorker<'_>) -> io::Result<()> {
    write_with_blob(out, message, &[]).await
}

pub async fn write_with_blob<W: AsyncWrite + Unpin>(
    out: &mut W,
    message: &ToWorker<'_>,
    blob: &[u8],
) -> io::Result<()> {
    let json = serde_json::to_vec(message)?;
    let length = u32::try_from(json.len()).map_err(io::Error::other)?;
    let blob_length = u32::try_from(blob.len()).map_err(io::Error::other)?;
    out.write_u32(length).await?;
    out.write_u32(blob_length).await?;
    out.write_all(&json).await?;
    if !blob.is_empty() {
        out.write_all(blob).await?;
    }
    out.flush().await
}

/// Reads one frame. `None` means the worker closed the stream cleanly at a frame boundary.
/// Any truncated header (1..7 bytes before EOF) returns `UnexpectedEof`.
pub async fn read<R: AsyncRead + Unpin>(
    input: &mut R,
) -> io::Result<Option<(FromWorker, Vec<u8>)>> {
    let mut first = [0u8; 1];
    match input.read_exact(&mut first).await {
        Ok(_) => {}
        Err(error) if error.kind() == io::ErrorKind::UnexpectedEof => return Ok(None),
        Err(error) => return Err(error),
    }
    let mut rest_len = [0u8; 3];
    input.read_exact(&mut rest_len).await?;
    let json_length = u32::from_be_bytes([first[0], rest_len[0], rest_len[1], rest_len[2]]);
    let blob_length = input.read_u32().await?;
    if json_length > MAX_FRAME || blob_length > MAX_FRAME {
        return Err(io::Error::other("frame too large"));
    }
    let mut json = vec![0; json_length as usize];
    input.read_exact(&mut json).await?;
    let mut blob = vec![0; blob_length as usize];
    input.read_exact(&mut blob).await?;
    Ok(Some((parse_worker_frame(&json)?, blob)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn restoration_is_an_open_with_state_and_never_an_event() {
        let message = br#"{"op":"checkpoint","sid":"s1","state":{"count":3}}"#;
        let FromWorker::Checkpoint {
            sid,
            state: Some(state),
        } = parse_worker_frame(message).unwrap()
        else {
            panic!("expected state")
        };
        let query = HashMap::from([("tag".to_string(), vec!["hello".to_string()])]);
        let restore = ToWorker::Restore {
            sid: &sid,
            query: &query,
            user: None,
            trace_id: None,
            restore: &state,
        };
        let encoded = serde_json::to_value(restore).unwrap();
        assert_eq!(encoded["type"], "open");
        assert_eq!(encoded["sid"], "s1");
        assert_eq!(encoded["query"]["tag"][0], "hello");
        assert_eq!(encoded["restore"]["count"], 3);
        assert!(encoded.get("values").is_none());
    }

    #[test]
    fn an_app_error_carries_nothing_to_the_session() {
        let message = br#"{"op":"app_error","sid":"s1","reference":"E-0A1B2C3D","line":"ValueError at app.py:7 in fail"}"#;
        assert!(matches!(
            parse_worker_frame(message).unwrap(),
            FromWorker::AppError
        ));
    }

    #[test]
    fn run_preserves_visited_executed_and_cancelled_as_separate_fields() {
        let frame = parse_worker_frame(
            br#"{"op":"run","busy":false,"ran":3,"visited":5,"cancelled":true}"#,
        )
        .unwrap();
        let FromWorker::Run { rest, .. } = frame else {
            panic!("expected run")
        };
        assert_eq!(rest["ran"], 3);
        assert_eq!(rest["visited"], 5);
        assert_eq!(rest["cancelled"], true);
    }

    #[tokio::test]
    async fn reads_a_frame_with_its_blob_then_the_end() {
        let json = br#"{"op":"table","sid":"s","ref":"abc"}"#;
        let mut bytes = Vec::new();
        bytes.extend((json.len() as u32).to_be_bytes());
        bytes.extend(3u32.to_be_bytes());
        bytes.extend(json);
        bytes.extend([1, 2, 3]);
        let mut input = bytes.as_slice();
        let (message, blob) = read(&mut input).await.unwrap().unwrap();
        assert!(matches!(message, FromWorker::Table { name, .. } if name == "abc"));
        assert_eq!(blob, [1, 2, 3]);
        assert!(read(&mut input).await.unwrap().is_none());
    }

    #[tokio::test]
    async fn forwards_set_props_as_unparsed_raw_json() {
        let json = br#"{"op":"set","sid":"s","id":"e1","parent":"main","order":[1,0],"kind":"dataframe","widget":false,"props":{"ref":"abc123","rows":500}}"#;
        let mut bytes = Vec::new();
        bytes.extend((json.len() as u32).to_be_bytes());
        bytes.extend(0u32.to_be_bytes());
        bytes.extend(json);
        let (msg, _) = read(&mut bytes.as_slice()).await.unwrap().unwrap();
        match msg {
            FromWorker::Set { kind, props, .. } => {
                assert_eq!(extract_ref(&kind, &props).as_deref(), Some("abc123"));
                assert_eq!(props.get(), r#"{"ref":"abc123","rows":500}"#);
            }
            _ => panic!("expected Set"),
        }
    }

    #[tokio::test]
    async fn writes_upload_frame_with_binary_blob() {
        let mut buf = Vec::new();
        let msg = ToWorker::Upload {
            sid: "s1",
            id: "f1",
            name: "a.csv",
            mime: "text/csv",
            path: None,
        };
        write_with_blob(&mut buf, &msg, b"x,y\n1,2\n")
            .await
            .unwrap();
        let json_len = u32::from_be_bytes(buf[0..4].try_into().unwrap()) as usize;
        let blob_len = u32::from_be_bytes(buf[4..8].try_into().unwrap()) as usize;
        assert_eq!(blob_len, 8);
        assert_eq!(&buf[8 + json_len..], b"x,y\n1,2\n");
        let parsed: Value = serde_json::from_slice(&buf[8..8 + json_len]).unwrap();
        assert!(parsed.get("path").is_none());
    }

    #[tokio::test]
    async fn writes_spooled_upload_and_cancel_and_user_open_frames() {
        let mut buf = Vec::new();
        let msg = ToWorker::Upload {
            sid: "s1",
            id: "f2",
            name: "big.parquet",
            mime: "application/octet-stream",
            path: Some("/tmp/palier/f2.upload"),
        };
        write(&mut buf, &msg).await.unwrap();
        let json_len = u32::from_be_bytes(buf[0..4].try_into().unwrap()) as usize;
        let blob_len = u32::from_be_bytes(buf[4..8].try_into().unwrap()) as usize;
        assert_eq!(blob_len, 0);
        let parsed: Value = serde_json::from_slice(&buf[8..8 + json_len]).unwrap();
        assert_eq!(parsed["path"], "/tmp/palier/f2.upload");

        let mut cancel_buf = Vec::new();
        write(&mut cancel_buf, &ToWorker::Cancel { sid: "s1" })
            .await
            .unwrap();
        let clen = u32::from_be_bytes(cancel_buf[0..4].try_into().unwrap()) as usize;
        let cparsed: Value = serde_json::from_slice(&cancel_buf[8..8 + clen]).unwrap();
        assert_eq!(cparsed["type"], "cancel");
        assert_eq!(cparsed["sid"], "s1");

        let mut open_buf = Vec::new();
        let query = HashMap::new();
        let user = UserInfo {
            authenticated: true,
            id: "u1".into(),
            email: "u1@example.com".into(),
            name: "Alice".into(),
            roles: vec!["analyst".into()],
        };
        write(
            &mut open_buf,
            &ToWorker::Open {
                sid: "s1",
                query: &query,
                user: Some(&user),
                trace_id: None,
            },
        )
        .await
        .unwrap();
        let olen = u32::from_be_bytes(open_buf[0..4].try_into().unwrap()) as usize;
        let oparsed: Value = serde_json::from_slice(&open_buf[8..8 + olen]).unwrap();
        assert_eq!(oparsed["user"]["authenticated"], true);
        assert_eq!(oparsed["user"]["roles"][0], "analyst");
        assert!(oparsed.get("trace_id").is_none());
    }

    #[tokio::test]
    async fn parses_extended_page_frames() {
        let page = br##"{"op":"page","sid":"s1","title":"Demo","design_theme":{"accent":"#064E67","brand_title":"Northwind","hide_chrome":true,"sidebar_mode":"bar"},"locale":"fr-FR"}"##;
        let mut pbytes = Vec::new();
        pbytes.extend((page.len() as u32).to_be_bytes());
        pbytes.extend(0u32.to_be_bytes());
        pbytes.extend(page);
        let (pmsg, _) = read(&mut pbytes.as_slice()).await.unwrap().unwrap();
        match pmsg {
            FromWorker::Page { rest, .. } => {
                assert_eq!(rest["title"], "Demo");
                assert_eq!(rest["design_theme"]["accent"], "#064E67");
                assert_eq!(rest["locale"], "fr-FR");
                assert_eq!(rest["design_theme"]["brand_title"], "Northwind");
                assert_eq!(rest["design_theme"]["hide_chrome"], true);
                assert_eq!(rest["design_theme"]["sidebar_mode"], "bar");
            }
            _ => panic!("expected Page"),
        }
    }

    #[tokio::test]
    async fn parses_upload_freed_with_optional_file_ids_backcompat() {
        // Legacy format (only bytes)
        let legacy = br#"{"op":"upload_freed","sid":"s1","bytes":1024}"#;
        let mut b1 = Vec::new();
        b1.extend((legacy.len() as u32).to_be_bytes());
        b1.extend(0u32.to_be_bytes());
        b1.extend(legacy);
        let (m1, _) = read(&mut b1.as_slice()).await.unwrap().unwrap();
        assert!(matches!(
            m1,
            FromWorker::UploadFreed { sid, bytes: 1024, file_id: None, file_ids }
                if sid == "s1" && file_ids.is_empty()
        ));

        // New format with single file_id and bytes_freed alias
        let single = br#"{"op":"upload_freed","sid":"s1","bytes_freed":512,"file_id":"f1"}"#;
        let mut b2 = Vec::new();
        b2.extend((single.len() as u32).to_be_bytes());
        b2.extend(0u32.to_be_bytes());
        b2.extend(single);
        let (m2, _) = read(&mut b2.as_slice()).await.unwrap().unwrap();
        assert!(matches!(
            m2,
            FromWorker::UploadFreed { sid, bytes: 512, file_id: Some(fid), file_ids }
                if sid == "s1" && fid == "f1" && file_ids.is_empty()
        ));

        // Batch format with file_ids
        let batch = br#"{"op":"upload_freed","sid":"s1","bytes":2048,"file_ids":["f1","f2"]}"#;
        let mut b3 = Vec::new();
        b3.extend((batch.len() as u32).to_be_bytes());
        b3.extend(0u32.to_be_bytes());
        b3.extend(batch);
        let (m3, _) = read(&mut b3.as_slice()).await.unwrap().unwrap();
        assert!(matches!(
            m3,
            FromWorker::UploadFreed { sid, bytes: 2048, file_id: None, file_ids }
                if sid == "s1" && file_ids == vec!["f1".to_owned(), "f2".to_owned()]
        ));
    }

    #[tokio::test]
    async fn refuses_an_oversized_frame() {
        let mut bytes = u32::MAX.to_be_bytes().to_vec();
        bytes.extend(0u32.to_be_bytes());
        assert!(read(&mut bytes.as_slice()).await.is_err());
    }

    #[tokio::test]
    async fn distinguishes_clean_eof_from_truncated_header() {
        let empty: &[u8] = &[];
        assert!(read(&mut &empty[..]).await.unwrap().is_none());

        for len in 1..8 {
            let truncated = vec![0u8; len];
            let err = read(&mut truncated.as_slice()).await.unwrap_err();
            assert_eq!(err.kind(), io::ErrorKind::UnexpectedEof);
        }
    }

    #[test]
    fn extracts_asset_ref_for_assets_and_placeholders_only() {
        let raw = |s: &str| RawValue::from_string(s.into()).unwrap();
        assert_eq!(
            extract_asset_ref("component", &raw(r#"{"ref":"a1"}"#)).as_deref(),
            Some("a1")
        );
        assert_eq!(extract_ref("plotly", &raw(r#"{"ref":"p1"}"#)), None);
        assert_eq!(
            extract_asset_ref("plotly", &raw(r#"{"ref":"p1"}"#)).as_deref(),
            Some("p1")
        );
        assert_eq!(
            extract_asset_ref(
                "spinner",
                &raw(r#"{"body":"Loading","target":"plotly","asset_ref":"p1"}"#)
            )
            .as_deref(),
            Some("p1"),
        );
        assert_eq!(
            extract_asset_ref("error", &raw(r#"{"body":"Err","asset_ref":"a1"}"#)).as_deref(),
            Some("a1"),
        );
        assert_eq!(
            extract_asset_ref("spinner", &raw(r#"{"body":"Loading","ref":"t1"}"#)),
            None
        );
        assert_eq!(
            extract_asset_ref("error", &raw(r#"{"body":"Err","ref":"t1"}"#)),
            None
        );
        assert_eq!(
            extract_asset_ref("dataframe", &raw(r#"{"ref":"t1","asset_ref":"a1"}"#)),
            None
        );
    }
}
