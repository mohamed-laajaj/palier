//! Pull protocol for result handles. A body poll is one credit, not a producer task.
use std::collections::HashMap;
use std::io;
use std::sync::{Arc, Mutex, Weak};
use std::time::Duration;

use axum::body::{Body, Bytes};
use futures_util::StreamExt;
use serde::Deserialize;
use serde_json::{Value, json, value::RawValue};
use tokio::sync::{OwnedSemaphorePermit, Semaphore, mpsc, oneshot};

use crate::app::{App, new_id};
use crate::tables::{Page, Table, TableExport};

pub const DEFAULT_REMOTE_EXPORTS: usize = 4;
pub const DEFAULT_REMOTE_PAGES: usize = 8;
const EXPORTS_PER_SESSION: usize = 2;
const MAX_BYTES: usize = 2 << 20;
type Payload = (Box<RawValue>, Vec<u8>);
type Pending = HashMap<String, (String, oneshot::Sender<Payload>)>;

pub struct Replies {
    waiting: Mutex<Pending>,
    // Independent capacity: stalled downloads cannot occupy the page queue.
    pages: Arc<Semaphore>,
    exports: Arc<Semaphore>,
    max_exports: usize,
    per_session: Mutex<HashMap<String, Weak<Semaphore>>>,
}

impl Replies {
    pub fn with_limits(max_exports: usize, max_pages: usize) -> Self {
        let max_exports = max_exports.max(1);
        let max_pages = max_pages.max(1);
        Self {
            waiting: Mutex::new(HashMap::new()),
            pages: Arc::new(Semaphore::new(max_pages)),
            exports: Arc::new(Semaphore::new(max_exports)),
            max_exports,
            per_session: Mutex::default(),
        }
    }

    pub fn active_exports(&self) -> usize {
        self.max_exports
            .saturating_sub(self.exports.available_permits())
    }

    fn session_permit(&self, sid: &str) -> io::Result<OwnedSemaphorePermit> {
        let mut pools = self.per_session.lock().unwrap_or_else(|p| p.into_inner());
        pools.retain(|_, pool| pool.strong_count() > 0);
        let entry = pools.entry(sid.to_owned()).or_default();
        let pool = entry.upgrade().unwrap_or_else(|| {
            let pool = Arc::new(Semaphore::new(EXPORTS_PER_SESSION));
            *entry = Arc::downgrade(&pool);
            pool
        });
        pool.try_acquire_owned().map_err(io::Error::other)
    }

    pub fn close_session(&self, sid: &str) {
        self.waiting
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .retain(|_, (owner, _)| owner != sid);
    }

    pub fn complete(&self, sid: &str, id: &str, meta: Box<RawValue>, bytes: Vec<u8>) {
        let mut waiting = self.waiting.lock().unwrap_or_else(|p| p.into_inner());
        if waiting.get(id).is_some_and(|(owner, _)| owner == sid)
            && let Some((_, tx)) = waiting.remove(id)
            && bytes.len() <= MAX_BYTES
        {
            let _ = tx.send((meta, bytes));
        }
    }
}

#[derive(Deserialize)]
struct Meta {
    done: bool,
    #[serde(default)]
    indices: Vec<usize>,
    #[serde(default)]
    offset: usize,
    #[serde(default)]
    total: usize,
    #[serde(default)]
    unfiltered_total: usize,
    error: Option<String>,
    reference: Option<String>,
}

// Only this worker field can cross the HTTP boundary, never the error text.
#[derive(Debug)]
struct Incident(String);

impl std::fmt::Display for Incident {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for Incident {}

pub fn reference(error: &io::Error) -> Option<&str> {
    let value = &error.get_ref()?.downcast_ref::<Incident>()?.0;
    let code = value.strip_prefix("E-")?;
    (code.len() == 8
        && code
            .bytes()
            .all(|b| b.is_ascii_digit() || matches!(b, b'A'..=b'F')))
    .then_some(value)
}

#[test]
fn only_a_well_formed_incident_can_be_forwarded() {
    let error = |value: &str| io::Error::other(Incident(value.to_owned()));
    assert_eq!(reference(&error("E-0123ABCD")), Some("E-0123ABCD"));
    assert_eq!(reference(&io::Error::other("E-0123ABCD")), None);
    for bad in [
        "E-0123abca",
        "E-0123456",
        "E-01234567\r\n",
        "E-0123456G",
        "message",
    ] {
        assert_eq!(reference(&error(bad)), None);
    }
}

pub struct Read {
    app: Arc<App>,
    sid: String,
    wire: Arc<str>,
    stream: String,
    credit: Value,
    sequence: usize,
    part: Option<TableExport>,
    done: bool,
    waiting: Option<String>,
    write: Option<tokio::task::JoinHandle<io::Result<()>>>,
    _permit: OwnedSemaphorePermit,
    _session: Option<OwnedSemaphorePermit>,
}

impl Read {
    pub fn new(
        app: Arc<App>,
        sid: String,
        wire: Arc<str>,
        mut credit: Value,
        export: bool,
    ) -> io::Result<Self> {
        let session = export
            .then(|| app.remote.session_permit(&sid))
            .transpose()?;
        let pool = if export {
            &app.remote.exports
        } else {
            &app.remote.pages
        };
        let permit = pool.clone().try_acquire_owned().map_err(io::Error::other)?;
        let stream = new_id()?;
        credit["stream"] = json!(stream);
        credit["max_bytes"] = json!(MAX_BYTES);
        credit["op"] = json!(if export { "export_next" } else { "page" });
        Ok(Self {
            app,
            sid,
            wire,
            stream,
            credit,
            sequence: 0,
            part: None,
            waiting: None,
            write: None,
            done: false,
            _permit: permit,
            _session: session,
        })
    }

    async fn pull(&mut self) -> io::Result<(Meta, Vec<u8>)> {
        let id = format!("{}:{}", self.stream, self.sequence);
        self.credit["seq"] = json!(self.sequence);
        self.credit["id"] = json!(id);
        let (tx, rx) = oneshot::channel();
        self.waiting = Some(id.clone());
        self.app
            .remote
            .waiting
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .insert(id, (self.sid.clone(), tx));
        // A dropped request must never leave half a length-prefixed pipe frame.
        let (app, wire, credit) = (self.app.clone(), self.wire.clone(), self.credit.clone());
        let task = self.write.insert(tokio::spawn(async move {
            app.remote_request(&wire, credit).await
        }));
        let sent = task.await;
        self.write = None;
        sent??;
        let (raw, bytes) = tokio::time::timeout(Duration::from_secs(60), rx)
            .await
            .map_err(io::Error::other)?
            .map_err(io::Error::other)?;
        self.waiting = None;
        let meta: Meta = serde_json::from_str(raw.get())?;
        if let Some(error) = meta.error {
            if error == "expired" {
                return Err(io::Error::new(
                    io::ErrorKind::NotFound,
                    "Remote snapshot expired.",
                ));
            }
            if error == "xlsx_limit" {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "Use CSV or a smaller projection.",
                ));
            }
            if error == "invalid_filter" {
                return Err(io::Error::new(
                    io::ErrorKind::Unsupported,
                    "Invalid column or unsupported filter.",
                ));
            }
            if let Some(reference) = meta.reference {
                return Err(io::Error::other(Incident(reference)));
            }
            return Err(io::Error::other("remote read failed"));
        }
        self.done = meta.done;
        self.sequence += 1;
        Ok((meta, bytes))
    }

    pub async fn page(mut self) -> io::Result<Page> {
        let (meta, data) = self.pull().await?;
        tokio::task::spawn_blocking(move || {
            let table = Table::from_ipc(data).map_err(io::Error::other)?;
            let page = table
                .page(0, meta.indices.len(), None)
                .map_err(io::Error::other)?;
            if page.rows.len() != meta.indices.len() {
                return Err(io::Error::other("incomplete remote page"));
            }
            Ok(Page {
                offset: meta.offset,
                total: meta.total,
                unfiltered_total: meta.unfiltered_total,
                indices: meta.indices,
                rows: page.rows,
            })
        })
        .await?
    }

    async fn block(
        &mut self,
        xlsx: bool,
        safe_formulas: bool,
        native_excel_types: bool,
    ) -> io::Result<Bytes> {
        let part = self.part.take();
        // One IPC frame can expand to several HTTP chunks (especially XML).
        // Drain those chunks before granting the next input credit.
        let frame = if part.as_ref().is_none_or(TableExport::finished) {
            Some(self.pull().await?)
        } else {
            None
        };
        let (part, bytes) = tokio::task::spawn_blocking(move || {
            let mut view = match frame {
                Some((meta, data)) => TableExport::remote_part_with_options(
                    Table::from_ipc(data)?,
                    part,
                    xlsx,
                    meta.total,
                    meta.done,
                    safe_formulas,
                    native_excel_types,
                )?,
                None => part.expect("an unfinished lot is still attached"),
            };
            let bytes = view.next_chunk()?;
            Ok::<_, arrow_schema::ArrowError>((view, bytes))
        })
        .await?
        .map_err(io::Error::other)?;
        self.part = Some(part);
        Ok(Bytes::from(bytes))
    }

    pub async fn export(
        mut self,
        xlsx: bool,
        safe_formulas: bool,
        native_excel_types: bool,
    ) -> io::Result<Body> {
        let first = self.block(xlsx, safe_formulas, native_excel_types).await?;
        let head = futures_util::stream::iter([Ok::<_, io::Error>(first)]);
        let finished =
            |reader: &Self| reader.done && reader.part.as_ref().is_none_or(TableExport::finished);
        if finished(&self) {
            return Ok(Body::from_stream(head));
        }
        // Hyper stops polling the body under backpressure. Keep the timer and
        // permits outside the body, but never pull a batch without a body poll.
        type Demand = oneshot::Sender<io::Result<(Bytes, bool)>>;
        let (tx, mut rx) = mpsc::channel::<Demand>(1);
        let idle = self.app.config.export_idle;
        tokio::spawn(async move {
            while let Ok(Some(mut reply)) = tokio::time::timeout(idle, rx.recv()).await {
                let bytes = tokio::select! {
                    _ = reply.closed() => break,
                    result = self.block(xlsx, safe_formulas, native_excel_types) => result,
                };
                let last = bytes.is_err() || finished(&self);
                if reply.send(bytes.map(|chunk| (chunk, last))).is_err() || last {
                    break;
                }
            }
        });
        let rest = futures_util::stream::unfold(Some(tx), |state| async move {
            let tx = state?;
            let (reply, response) = oneshot::channel();
            if tx.send(reply).await.is_ok()
                && let Ok(result) = response.await
            {
                return Some(match result {
                    Ok((chunk, last)) => (Ok(chunk), (!last).then_some(tx)),
                    Err(err) => (Err(err), None),
                });
            }
            // Never signal a successful EOF for an incomplete download.
            Some((
                Err(io::Error::new(
                    io::ErrorKind::TimedOut,
                    "Remote download idle",
                )),
                None,
            ))
        });
        Ok(Body::from_stream(head.chain(rest)))
    }
}

impl Drop for Read {
    fn drop(&mut self) {
        if let Some(id) = self.waiting.take() {
            self.app
                .remote
                .waiting
                .lock()
                .unwrap_or_else(|p| p.into_inner())
                .remove(&id);
        }
        if !self.done {
            let (app, wire, mut cancel) =
                (self.app.clone(), self.wire.clone(), self.credit.clone());
            cancel["op"] = json!("export_cancel");
            let write = self.write.take();
            tokio::spawn(async move {
                // A disconnection during the first write must not send
                // export_cancel before the corresponding reader exists.
                if let Some(task) = write {
                    let _ = task.await;
                }
                let _ = app.remote_request(&wire, cancel).await;
            });
        }
    }
}
