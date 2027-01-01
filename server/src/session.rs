//! What each user currently sees, kept so a lost connection costs nothing.
//!
//! Elements are stored pre-serialized using `RawValue` (zero inner JSON re-parsing),
//! and tables/assets are `Arc` handles shared across sessions via the global CAS store.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Instant;

use bytes::Bytes;
use serde_json::value::RawValue;
use serde_json::{Map, Value, json};
use tokio::sync::broadcast;

use crate::frames::{UserInfo, extract_asset_ref, extract_ref};
use crate::tables::Table;

const BACKLOG: usize = 1024;
const MAX_CHECKPOINT_BYTES: usize = 1 << 20;
const MAX_WS_PER_SESSION: usize = 16;

#[derive(Clone, Default)]
pub struct OpenContext {
    pub user: Option<UserInfo>,
    pub trace_id: Option<String>,
    pub replay_context: Option<String>,
}

#[derive(Clone, Copy, PartialEq, Eq, Default)]
enum Recovery {
    #[default]
    Running,
    Waiting,
    Hibernated,
    Restoring,
}

pub struct Asset {
    pub mime: String,
    pub filename: Option<String>,
    pub data: Bytes,
}

#[derive(Clone)]
struct StoredElement {
    /// Pre-serialized element JSON object (for instant snapshot assembly).
    json: Arc<str>,
    /// Optional table/remote content hash referenced by this element.
    blob_ref: Option<String>,
    /// Optional asset hash owned by this element (kept across spinner/error states).
    asset_ref: Option<String>,
}

#[derive(Default)]
struct Retiring {
    tables: HashSet<String>,
    assets: HashSet<String>,
}

/// Native workers publish a coherent view at the end of a pass. While a
/// computation is pending, new subscribers can only see the last committed view.
#[derive(Default)]
struct PendingView {
    edits: Vec<ViewEdit>,
}

enum ViewEdit {
    Set(String, Box<RawValue>, String, String, bool, Box<RawValue>),
    Del(String),
    Page(Map<String, Value>),
    Query(Box<RawValue>),
}

pub struct Session {
    pub chat: Arc<crate::chat::ChatBus>,
    pending: Option<PendingView>,
    // Release only after the entire native diff: names may move between elements.
    retiring: Option<Retiring>,
    pub owner_user_id: Option<String>,
    pub opened: OpenContext,
    checkpoint: Option<Box<RawValue>>,
    recovery: Recovery,
    elements: BTreeMap<String, StoredElement>,
    tables: HashMap<String, Arc<Table>>,
    // View payloads per session, excluding control messages and HTTP pages.
    view_bytes: usize,
    assets: HashMap<String, Arc<Asset>>,
    upload_files: HashMap<String, PathBuf>,
    page: Value,
    last_run: Value,
    query: Box<RawValue>,
    updates: broadcast::Sender<Arc<str>>,
    /// When the last browser left. `None` while one is connected.
    left_at: Option<Instant>,
    /// Last activity timestamp for LRU / governance telemetry.
    last_touched: Instant,
    /// When the current active worker run started (`None` when idle).
    run_started_at: Option<Instant>,
    /// Cumulative upload bytes received in this session (bounded for DoS protection).
    upload_bytes: usize,
}

impl Session {
    #[allow(dead_code)]
    pub fn new() -> Self {
        Self::with_owner(None)
    }

    pub fn with_owner(owner_user_id: Option<String>) -> Self {
        Self {
            owner_user_id,
            chat: Arc::default(),
            pending: None,
            retiring: None,
            opened: OpenContext::default(),
            checkpoint: None,
            recovery: Recovery::Running,
            elements: BTreeMap::new(),
            tables: HashMap::new(),
            view_bytes: 0,
            assets: HashMap::new(),
            upload_files: HashMap::new(),
            page: Value::Null,
            last_run: Value::Null,
            query: RawValue::from_string("null".into()).expect("valid json"),
            updates: broadcast::channel(BACKLOG).0,
            left_at: None,
            last_touched: Instant::now(),
            run_started_at: None,
            upload_bytes: 0,
        }
    }

    pub fn remote_result(&self, name: &str) -> bool {
        !self.recovering()
            && name.starts_with("result-")
            && self
                .elements
                .values()
                .any(|e| e.blob_ref.as_deref() == Some(name))
    }

    pub fn upload_limit(&self, id: &str, token: &str) -> Option<usize> {
        let element: Value = serde_json::from_str(&self.elements.get(id)?.json).ok()?;
        let props = &element["props"];
        if props["disabled"] != false {
            return None;
        }
        let limit = usize::try_from(props["max_bytes"].as_u64()?).ok()?;
        match element["kind"].as_str()? {
            "upload" if props["token"] == token => Some(limit),
            // clear() rotates the conversation, invalidating pending HTTP receipts.
            "chat" if props["conversation"] == token && limit > 0 => Some(limit.min(8 << 20)),
            _ => None,
        }
    }

    pub fn is_attached(&self) -> bool {
        self.left_at.is_none()
    }

    pub fn detached_since(&self) -> Option<Instant> {
        self.left_at
    }

    #[allow(dead_code)]
    pub fn last_touched(&self) -> Instant {
        self.last_touched
    }

    pub fn run_started_at(&self) -> Option<Instant> {
        self.run_started_at
    }

    pub fn has_cancellable_work(&self) -> bool {
        // A reserved block still belongs to the accepted conversation on F5.
        // Keep the normal run timer, but don't kill a child just for detaching.
        if self.last_run.pointer("/native/chat_mount") == Some(&Value::Bool(true)) {
            return false;
        }
        self.run_started_at.is_some()
            || self.last_run.pointer("/native/pending") == Some(&Value::Bool(true))
    }

    pub fn clear_run_started_at(&mut self) {
        self.run_started_at = None;
    }

    /// Opaque worker JSON, never exposed in snapshot() or sent to the browser.
    /// A rejected checkpoint invalidates the previous one rather than silently
    /// restoring state from before the last successful user action.
    pub fn checkpoint(&mut self, state: Option<Box<RawValue>>) {
        self.checkpoint =
            state.filter(|s| s.get().len() <= MAX_CHECKPOINT_BYTES && s.get().starts_with('{'));
    }

    pub fn checkpoint_bytes(&self) -> usize {
        self.checkpoint.as_ref().map_or(0, |s| s.get().len())
    }

    pub fn recovering(&self) -> bool {
        self.recovery != Recovery::Running
    }

    pub fn waiting_for_worker(&self) -> bool {
        matches!(self.recovery, Recovery::Waiting | Recovery::Hibernated)
    }

    pub fn is_hibernated(&self) -> bool {
        self.recovery == Recovery::Hibernated
    }

    pub fn should_hibernate(&self, after: std::time::Duration) -> bool {
        self.recovery == Recovery::Running
            && self.checkpoint.is_some()
            && !self.has_cancellable_work()
            && self.left_at.is_some_and(|left| left.elapsed() >= after)
    }

    /// Release heavy UI/table/asset memory after the short live detach grace while
    /// retaining the bounded checkpoint so returning browsers restore seamlessly.
    pub fn hibernate(&mut self) -> usize {
        let freed_uploads = self.clear_uploads();
        self.pending = None;
        self.retiring = None;
        self.chat.reset();
        self.elements.clear();
        self.tables.clear();
        self.view_bytes = 0;
        self.assets.clear();
        self.page = Value::Null;
        self.query = RawValue::from_string("null".into()).expect("valid json");
        self.recovery = Recovery::Hibernated;
        self.run_started_at = None;
        self.last_run = json!({"busy": true, "recovering": true});
        freed_uploads
    }

    pub fn prepare_recovery(&mut self) -> bool {
        if self.checkpoint.is_none() || self.recovery == Recovery::Restoring {
            // A second interpreter loss before a successful restore must not
            // schedule the same crashing startup indefinitely.
            return false;
        }
        self.recovery = Recovery::Waiting;
        self.run_started_at = None;
        self.last_run = json!({"busy":true, "recovering":true});
        self.publish(json!({"op":"run", "run": self.last_run}));
        true
    }

    pub fn start_restore(&mut self) -> Option<(OpenContext, Box<RawValue>)> {
        if !self.is_attached() || !self.waiting_for_worker() {
            return None;
        }
        let state = self.checkpoint.take()?;
        self.reset_screen();
        Some((self.opened.clone(), state))
    }

    /// Keep the browser subscription and session identity, but never mix UI
    /// elements or file handles from two generations of an interpreter.
    pub fn reset_screen(&mut self) {
        // A failed recovery (including an isolated subprocess reset) must
        // never make the same checkpoint eligible for another replay.
        self.checkpoint = None;
        self.pending = None;
        self.chat.reset();
        self.elements.clear();
        self.tables.clear();
        self.view_bytes = 0;
        self.assets.clear();
        self.page = Value::Null;
        self.query = RawValue::from_string("null".into()).expect("valid json");
        self.recovery = Recovery::Restoring;
        self.run_started_at = None;
        self.last_run = json!({"busy":true, "recovering":true});
        self.publish_arc(self.snapshot());
    }

    pub fn clear_uploads(&mut self) -> usize {
        for path in self.upload_files.drain().map(|(_, p)| p) {
            let _ = std::fs::remove_file(path);
        }
        std::mem::take(&mut self.upload_bytes)
    }

    pub fn try_reserve_upload(&mut self, bytes: usize, limit: usize) -> bool {
        if self.upload_bytes.saturating_add(bytes) > limit {
            return false;
        }
        self.upload_bytes = self.upload_bytes.saturating_add(bytes);
        self.last_touched = Instant::now();
        true
    }

    pub fn upload_bytes(&self) -> usize {
        self.upload_bytes
    }

    pub fn release_upload(&mut self, bytes: usize) -> usize {
        let actual = bytes.min(self.upload_bytes);
        self.upload_bytes -= actual;
        actual
    }

    pub fn add_upload_file(&mut self, file_id: String, path: PathBuf) {
        self.last_touched = Instant::now();
        if let Some(old) = self.upload_files.insert(file_id, path) {
            let _ = std::fs::remove_file(old);
        }
    }

    pub fn remove_upload_file(&mut self, file_id: &str) -> Option<PathBuf> {
        self.last_touched = Instant::now();
        self.upload_files.remove(file_id)
    }

    /// The full screen, and the stream of changes that follow it.
    pub fn attach(&mut self) -> (Arc<str>, broadcast::Receiver<Arc<str>>) {
        self.left_at = None;
        self.last_touched = Instant::now();
        (self.snapshot(), self.updates.subscribe())
    }

    /// Bounded attach: prevents a single session ID from exhausting file descriptors / memory.
    pub fn needs_sync(&self, has_params: bool) -> bool {
        !self.recovering()
            && (has_params
                || self.query.get() != "null"
                || self.elements.values().any(|e| {
                    e.blob_ref
                        .as_deref()
                        .is_some_and(|r| r.starts_with("result-"))
                }))
    }

    pub fn try_attach(&mut self, sync: bool) -> Option<(Arc<str>, broadcast::Receiver<Arc<str>>)> {
        if self.updates.receiver_count() >= MAX_WS_PER_SESSION {
            return None;
        }
        self.left_at = None;
        self.last_touched = Instant::now();
        Some((self.compose_snapshot(sync), self.updates.subscribe()))
    }

    pub fn snapshot(&self) -> Arc<str> {
        self.compose_snapshot(false)
    }

    fn compose_snapshot(&self, sync: bool) -> Arc<str> {
        let mut out = String::with_capacity(self.elements.len() * 128 + 96);
        out.push_str(r#"{"op":"snapshot","elements":["#);
        for (i, el) in self.elements.values().enumerate() {
            if i > 0 {
                out.push(',');
            }
            out.push_str(&el.json);
        }
        out.push_str(r#"],"page":"#);
        out.push_str(&self.page.to_string());
        out.push_str(r#","run":"#);
        if sync {
            // Do not commit the old URL or declare an expired table ready on F5.
            let mut run = self.last_run.clone();
            run["busy"] = json!(true);
            out.push_str(&run.to_string());
            out.push_str(r#","query":null"#);
        } else {
            out.push_str(&self.last_run.to_string());
            out.push_str(r#","query":"#);
            out.push_str(self.query.get());
        }
        out.push('}');
        out.into()
    }

    pub fn detach(&mut self) {
        if self.updates.receiver_count() == 0 {
            self.left_at = Some(Instant::now());
        }
    }

    pub fn is_abandoned(&self, after: std::time::Duration) -> bool {
        self.left_at.is_some_and(|left| left.elapsed() > after)
    }

    pub fn set(
        &mut self,
        id: String,
        parent: String,
        order: Box<RawValue>,
        kind: String,
        widget: bool,
        props: Box<RawValue>,
    ) {
        self.last_touched = Instant::now();
        if let Some(pending) = self.pending.as_mut() {
            pending
                .edits
                .push(ViewEdit::Set(id, order, parent, kind, widget, props));
            return;
        }
        let blob_ref = extract_ref(&kind, &props);
        // A reused key can now point at an unrelated spinner or error.
        // Only the producing element knows whether it still owns an asset.
        let asset_ref = extract_asset_ref(&kind, &props);
        let id_json = serde_json::to_string(&id).unwrap_or_else(|_| "\"\"".into());
        let parent_json = serde_json::to_string(&parent).unwrap_or_else(|_| "\"main\"".into());
        let kind_json = serde_json::to_string(&kind).unwrap_or_else(|_| "\"text\"".into());
        let props_raw = props.get();
        let order_raw = order.get();

        // Inline small table's initial page directly into WS `set` so the browser renders
        // synchronously with zero extra HTTP `/table` round-trips.
        let inline_props: Option<String> = if kind == "dataframe" {
            blob_ref
                .as_deref()
                .and_then(|r| self.tables.get(r))
                .and_then(|t| t.inline_page())
                .and_then(|page_json| {
                    let trimmed = props_raw.trim_end();
                    trimmed
                        .strip_suffix('}')
                        .map(|head| format!(r#"{head},"initial_page":{page_json}}}"#))
                })
        } else {
            None
        };
        let effective_props = inline_props.as_deref().unwrap_or(props_raw);

        // Build element object once; prepend `"op":"set",` for the wire message.
        let fields = format!(
            r#""id":{id_json},"parent":{parent_json},"order":{order_raw},"kind":{kind_json},"widget":{widget},"props":{effective_props}"#
        );
        let elem_json: Arc<str> = format!("{{{fields}}}").into();
        let wire_json: Arc<str> = format!(r#"{{"op":"set",{fields}}}"#).into();

        let previous = self.elements.insert(
            id,
            StoredElement {
                json: elem_json,
                blob_ref,
                asset_ref,
            },
        );
        self.release_replaced(previous);
        self.publish_view(wire_json);
    }

    pub fn delete(&mut self, id: &str) {
        if let Some(pending) = self.pending.as_mut() {
            pending.edits.push(ViewEdit::Del(id.to_owned()));
            return;
        }
        self.last_touched = Instant::now();
        let previous = self.elements.remove(id);
        self.release_replaced(previous);
        let wire: Arc<str> = json!({"op": "del", "id": id}).to_string().into();
        self.publish_view(wire);
    }

    pub fn set_page(&mut self, page: Map<String, Value>) {
        if let Some(pending) = self.pending.as_mut() {
            pending.edits.push(ViewEdit::Page(page));
            return;
        }
        self.last_touched = Instant::now();
        self.page = Value::Object(page);
        self.publish_view(json!({"op": "page", "page": self.page}).to_string().into());
    }

    fn commit_view(&mut self, batch: PendingView) {
        // A cancelled pass leaves a delta, not a screen. Deliver only the last
        // value for each identity, preserving order among the surviving edits.
        let mut seen = HashSet::new();
        let mut last_page = false;
        let mut last_query = false;
        let mut retiring = Retiring::default();
        let mut edits = Vec::new();
        for edit in batch.edits.into_iter().rev() {
            let keep = match &edit {
                ViewEdit::Set(id, _, _, kind, _, props) => {
                    let keep = seen.insert(id.clone());
                    if !keep {
                        if let Some(name) = extract_ref(kind, props) {
                            retiring.tables.insert(name);
                        }
                        if let Some(name) = extract_asset_ref(kind, props) {
                            retiring.assets.insert(name);
                        }
                    }
                    keep
                }
                ViewEdit::Del(id) => seen.insert(id.clone()),
                ViewEdit::Page(_) => !std::mem::replace(&mut last_page, true),
                ViewEdit::Query(_) => !std::mem::replace(&mut last_query, true),
            };
            if keep {
                edits.push(edit);
            }
        }
        self.retiring = Some(retiring);
        for edit in edits.into_iter().rev() {
            match edit {
                ViewEdit::Set(id, order, parent, kind, widget, props) => {
                    self.set(id, parent, order, kind, widget, props)
                }
                ViewEdit::Del(id) => self.delete(&id),
                ViewEdit::Page(page) => self.set_page(page),
                ViewEdit::Query(params) => self.set_query(params),
            }
        }
        if let Some(mut retiring) = self.retiring.take() {
            if !retiring.tables.is_empty() {
                for name in self.elements.values().filter_map(|e| e.blob_ref.as_ref()) {
                    retiring.tables.remove(name);
                }
                for name in retiring.tables {
                    self.tables.remove(&name);
                }
            }
            if !retiring.assets.is_empty() {
                for name in self.elements.values().filter_map(|e| e.asset_ref.as_ref()) {
                    retiring.assets.remove(name);
                }
                for name in retiring.assets {
                    self.assets.remove(&name);
                }
            }
        }
    }

    pub fn set_run(&mut self, mut run: Map<String, Value>) {
        self.last_touched = Instant::now();
        // A refusal is a notification, not a new view. An attaching browser
        // still needs the metadata and generation of the committed view.
        if run.contains_key("rejected") && self.last_run.get("native").is_some() {
            self.publish(json!({"op": "run", "run": run}));
            return;
        }
        match run.get("busy").and_then(Value::as_bool) {
            Some(true) => {
                if run.get("native").is_some() {
                    self.pending.get_or_insert_with(PendingView::default);
                }
                if self.recovering() {
                    run.insert("recovering".into(), Value::Bool(true));
                }
                self.run_started_at = Some(Instant::now());
            }
            Some(false) => {
                // A cancelled pass is resumed by the same interpreter. Its
                // unpublished deltas remain pending until resume or reset_screen.
                if run.get("native").is_some()
                    && run.get("cancelled") != Some(&Value::Bool(true))
                    && !run.contains_key("rejected")
                {
                    if run.get("execution").and_then(|e| e.get("mounted"))
                        == Some(&Value::Bool(true))
                    {
                        self.view_bytes = 0;
                    }
                    let before = self.view_bytes;
                    if let Some(batch) = self.pending.take() {
                        self.commit_view(batch);
                    }
                    if let Some(trace) = run.get_mut("execution")
                        && trace.get("schema").and_then(Value::as_str) == Some("palier-reactive/v1")
                    {
                        if let Some(work) = trace.get_mut("work").and_then(Value::as_object_mut) {
                            work.insert("browser_bytes".into(), json!(self.view_bytes));
                        }
                        if let Some(last) =
                            trace.get_mut("last_work").and_then(Value::as_object_mut)
                        {
                            last.insert("browser_bytes".into(), json!(self.view_bytes - before));
                        }
                        trace["resident_table_bytes"] = json!(self.table_bytes());
                        trace["logical_table_bytes"] = json!(self.table_logical_bytes());
                    }
                }
                self.run_started_at = None;
                self.recovery = Recovery::Running;
            }
            None => {}
        }
        self.last_run = Value::Object(run);
        self.publish(json!({"op": "run", "run": self.last_run}));
    }

    pub fn set_query(&mut self, params: Box<RawValue>) {
        if let Some(pending) = self.pending.as_mut() {
            pending.edits.push(ViewEdit::Query(params));
            return;
        }
        self.last_touched = Instant::now();
        let wire: Arc<str> = format!(r#"{{"op":"query","params":{}}}"#, params.get()).into();
        self.query = params;
        self.publish_view(wire);
    }

    pub fn toast(&self, body: String, icon: Option<String>) {
        self.publish(json!({"op": "toast", "body": body, "icon": icon}));
    }

    pub fn add_table(&mut self, name: String, table: Arc<Table>) {
        self.last_touched = Instant::now();
        self.tables.insert(name, table);
    }

    pub fn table(&self, name: &str) -> Option<Arc<Table>> {
        self.tables.get(name).cloned()
    }

    /// Never resolve a projection through the cross-session content cache.
    pub fn slice_source(&self, previous: &str, base: &str) -> Option<Arc<Table>> {
        let table = self.tables.get(previous)?;
        match &table.parent {
            None if previous == base => Some(Arc::clone(table)),
            Some((name, root)) if name == base => Some(Arc::clone(root)),
            _ => None,
        }
    }

    pub fn table_bytes(&self) -> usize {
        let mut seen = HashSet::new();
        let mut allocs = HashMap::new();
        let mut extra = 0usize;
        for table in self
            .tables
            .values()
            .flat_map(|t| std::iter::once(t).chain(t.parent.iter().map(|(_, root)| root)))
        {
            if seen.insert(Arc::as_ptr(table)) {
                extra = extra.saturating_add(table.account_memory(&mut allocs));
            }
        }
        allocs.values().copied().fold(extra, usize::saturating_add)
    }

    pub fn table_logical_bytes(&self) -> usize {
        let mut seen = HashSet::new();
        self.tables
            .values()
            .flat_map(|t| std::iter::once(t).chain(t.parent.iter().map(|(_, root)| root)))
            .filter(|t| seen.insert(Arc::as_ptr(t)))
            .map(|t| t.logical_bytes())
            .fold(0usize, usize::saturating_add)
    }

    pub fn add_asset(&mut self, name: String, asset: Arc<Asset>) {
        self.last_touched = Instant::now();
        self.assets.insert(name, asset);
    }

    pub fn asset(&self, name: &str) -> Option<Arc<Asset>> {
        self.assets.get(name).cloned()
    }

    /// Only the replaced reference can have become unused. An unrelated blob
    /// may already be in the session while its first `set` is still in transit.
    fn release_replaced(&mut self, previous: Option<StoredElement>) {
        let Some(previous) = previous else { return };
        if let Some(name) = previous.blob_ref {
            if let Some(retiring) = self.retiring.as_mut() {
                retiring.tables.insert(name);
            } else if !self
                .elements
                .values()
                .any(|e| e.blob_ref.as_ref() == Some(&name))
            {
                self.tables.remove(&name);
            }
        }
        if let Some(name) = previous.asset_ref {
            if let Some(retiring) = self.retiring.as_mut() {
                retiring.assets.insert(name);
            } else if !self
                .elements
                .values()
                .any(|e| e.asset_ref.as_ref() == Some(&name))
            {
                self.assets.remove(&name);
            }
        }
    }

    fn publish_view(&mut self, message: Arc<str>) {
        self.view_bytes = self.view_bytes.saturating_add(message.len());
        self.publish_arc(message);
    }

    fn publish(&self, message: Value) {
        self.publish_arc(message.to_string().into());
    }

    fn publish_arc(&self, message: Arc<str>) {
        // An error only means that nobody is connected: the snapshot has it all.
        let _ = self.updates.send(message);
    }
}

impl Drop for Session {
    fn drop(&mut self) {
        for path in self.upload_files.values() {
            let _ = std::fs::remove_file(path);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pending_native_reads_are_cancellable_outside_script_runs() {
        let mut session = Session::new();
        let run = |pending: bool| {
            json!({"busy":false, "native":{"pending":pending}})
                .as_object()
                .unwrap()
                .clone()
        };
        session.set_run(run(true));
        assert!(session.run_started_at().is_none());
        assert!(session.has_cancellable_work());
        session.set_run(run(false));
        assert!(!session.has_cancellable_work());
    }

    #[test]
    fn block_mount_keeps_its_deadline_but_not_the_disconnect_watchdog() {
        let mut session = Session::new();
        session.set_run(
            json!({"busy":true, "native":{"chat_mount":true}})
                .as_object()
                .unwrap()
                .clone(),
        );
        assert!(session.run_started_at().is_some());
        assert!(!session.has_cancellable_work());
    }

    #[test]
    fn native_snapshots_contain_only_committed_edits() {
        let mut s = Session::new();
        let event = |busy: bool, cancelled: bool| {
            json!({"native":{"v":1},"busy":busy,"cancelled":cancelled})
                .as_object()
                .unwrap()
                .clone()
        };
        s.set_run(event(true, false));
        s.set(
            "one".into(),
            "main".into(),
            raw("[0]"),
            "text".into(),
            false,
            raw(r#"{"body":"draft"}"#),
        );
        assert!(!s.snapshot().contains("draft"));
        s.set_run(event(false, true));
        assert!(!s.snapshot().contains("draft"));
        s.set_run(event(true, false));
        s.set(
            "one".into(),
            "main".into(),
            raw("[0]"),
            "text".into(),
            false,
            raw(r#"{"body":"committed"}"#),
        );
        s.set_run(event(false, false));
        assert!(s.snapshot().contains("committed"));
        assert!(!s.snapshot().contains("draft"));
        s.set_run(
            json!({"busy":false,"rejected":"stale_view"})
                .as_object()
                .unwrap()
                .clone(),
        );
        assert!(!s.snapshot().contains("stale_view"));
        assert!(s.snapshot().contains("native"));
        s.set_run(event(true, false));
        s.delete("one");
        assert!(s.snapshot().contains("committed"));
        s.set_run(event(false, false));
        assert!(!s.snapshot().contains("committed"));
    }

    #[test]
    fn native_resume_never_emits_abandoned_values_even_to_attached_clients() {
        let mut s = Session::new();
        let mut rx = s.updates.subscribe();
        let event = |busy: bool, cancelled: bool| {
            json!({"native":{"v":1},"busy":busy,"cancelled":cancelled})
                .as_object()
                .unwrap()
                .clone()
        };
        s.set_run(event(true, false));
        s.set(
            "a".into(),
            "main".into(),
            raw("[0]"),
            "text".into(),
            false,
            raw(r#"{"body":"abandoned"}"#),
        );
        s.set_query(raw(r#"{"q":["abandoned"]}"#));
        s.set_run(event(false, true));
        s.set_run(event(true, false));
        s.set(
            "a".into(),
            "main".into(),
            raw("[0]"),
            "text".into(),
            false,
            raw(r#"{"body":"final"}"#),
        );
        s.set_query(raw(r#"{"q":["current"]}"#));
        s.set_run(event(false, false));
        let mut seen = 0;
        while let Ok(message) = rx.try_recv() {
            assert!(!message.contains("abandoned"));
            if message.contains("final") || message.contains("current") {
                seen += 1;
            }
        }
        assert_eq!(seen, 2);
    }

    fn raw(s: &str) -> Box<RawValue> {
        RawValue::from_string(s.into()).unwrap()
    }

    #[test]
    fn a_checkpoint_is_private_bounded_and_restored_at_most_once() {
        let mut session = Session::new();
        let (_, _updates) = session.attach();
        session.set(
            "a".into(),
            "main".into(),
            raw("[0,0]"),
            "text".into(),
            false,
            raw("{}"),
        );
        session.checkpoint(Some(raw(r#"{"values":{"private_field":124}}"#)));
        assert!(!session.snapshot().contains("private_field"));
        assert!(session.prepare_recovery());
        let (_, state) = session.start_restore().unwrap();
        assert!(state.get().contains("private_field"));
        let snapshot: Value = serde_json::from_str(&session.snapshot()).unwrap();
        assert_eq!(snapshot["elements"], json!([]));
        assert_eq!(snapshot["run"]["recovering"], true);
        assert!(session.start_restore().is_none());
        assert!(!session.prepare_recovery());
        session.set_run(
            json!({"busy":false,"restored":true})
                .as_object()
                .unwrap()
                .clone(),
        );
        assert!(!session.recovering());
        assert!(!session.prepare_recovery());
        session.checkpoint(Some(raw(r#"{"values":{"new_generation":true}}"#)));
        let too_large = format!(r#"{{"data":"{}"}}"#, "x".repeat(MAX_CHECKPOINT_BYTES));
        session.checkpoint(Some(raw(&too_large)));
        assert_eq!(session.checkpoint_bytes(), 0);
        assert!(!session.prepare_recovery());
    }

    #[test]
    fn detached_sessions_restore_only_when_a_browser_returns() {
        let mut session = Session::new();
        let (_, updates) = session.attach();
        session.checkpoint(Some(raw(r#"{"state":{"counter":3}}"#)));
        drop(updates);
        session.detach();
        assert!(session.prepare_recovery());
        assert!(session.start_restore().is_none());
        assert!(session.waiting_for_worker());
        let (_, _updates) = session.attach();
        assert!(session.start_restore().is_some());
    }

    #[test]
    fn editor_refs_are_retained_without_injecting_an_initial_page() {
        let mut session = Session::new();
        session.set(
            "e".into(),
            "main".into(),
            raw("[0,0]"),
            "data_editor".into(),
            true,
            raw(r#"{"ref":"arrow-ref","rows":[[1]]}"#),
        );
        assert_eq!(session.elements["e"].blob_ref.as_deref(), Some("arrow-ref"));
        assert!(!session.snapshot().contains("initial_page"));
    }

    #[test]
    fn a_new_connection_gets_the_current_screen() {
        let mut session = Session::new();
        session.set(
            "a".into(),
            "main".into(),
            raw("[0,0]"),
            "text".into(),
            false,
            raw("{}"),
        );
        session.set(
            "b".into(),
            "main".into(),
            raw("[1,0]"),
            "text".into(),
            false,
            raw("{}"),
        );
        session.delete("a");
        let (snapshot, mut updates) = session.attach();
        let value: Value = serde_json::from_str(&snapshot).unwrap();
        assert_eq!(value["elements"].as_array().unwrap().len(), 1);
        assert_eq!(value["elements"][0]["id"], "b");
        session.set(
            "c".into(),
            "main".into(),
            raw("[2,0]"),
            "text".into(),
            false,
            raw("{}"),
        );
        assert!(updates.try_recv().unwrap().contains(r#""id":"c""#));
    }

    #[test]
    fn assets_are_served_and_cleaned_up_when_element_is_deleted() {
        let mut session = Session::new();
        let asset = Arc::new(Asset {
            mime: "text/csv".into(),
            filename: Some("a.csv".into()),
            data: b"a,b".to_vec().into(),
        });
        session.add_asset("r1".into(), asset);
        session.set(
            "w1".into(),
            "main".into(),
            raw("[0,0]"),
            "download_button".into(),
            true,
            raw(r#"{"ref":"r1"}"#),
        );
        assert!(session.asset("r1").is_some());
        session.delete("w1");
        assert!(session.asset("r1").is_none());
    }

    #[test]
    fn replacing_an_image_releases_only_the_last_reference() {
        let mut session = Session::new();
        for key in ["old", "new", "pending"] {
            session.add_asset(
                key.into(),
                Arc::new(Asset {
                    mime: "image/png".into(),
                    filename: None,
                    data: vec![0; 5].into(),
                }),
            );
        }
        for id in ["a", "b"] {
            session.set(
                id.into(),
                "main".into(),
                raw("[0,0]"),
                "image".into(),
                false,
                raw(r#"{"ref":"old"}"#),
            );
        }
        session.set(
            "a".into(),
            "main".into(),
            raw("[0,0]"),
            "image".into(),
            false,
            raw(r#"{"ref":"new"}"#),
        );
        assert!(session.asset("old").is_some());
        session.set(
            "b".into(),
            "main".into(),
            raw("[0,0]"),
            "text".into(),
            false,
            raw("{}"),
        );
        assert!(session.asset("old").is_none());
        assert!(session.asset("new").is_some());
        assert!(session.asset("pending").is_some());
    }

    #[test]
    fn a_session_is_abandoned_only_once_everyone_left() {
        let mut session = Session::new();
        let (_, first) = session.attach();
        let (_, second) = session.attach();
        assert!(session.is_attached());
        assert!(session.detached_since().is_none());
        drop(first);
        session.detach();
        assert!(session.is_attached());
        assert!(!session.is_abandoned(std::time::Duration::ZERO));
        drop(second);
        session.detach();
        assert!(!session.is_attached());
        assert!(session.detached_since().is_some());
        std::thread::sleep(std::time::Duration::from_millis(2));
        assert!(session.is_abandoned(std::time::Duration::ZERO));
    }

    #[test]
    fn upload_files_unlink_on_drop() {
        let tmp_path = std::env::temp_dir().join(format!(
            "palier-session-drop-test-{}.tmp",
            std::process::id()
        ));
        std::fs::write(&tmp_path, b"payload").unwrap();
        assert!(tmp_path.exists());
        {
            let mut session = Session::new();
            session.add_upload_file("f1".into(), tmp_path.clone());
        }
        assert!(!tmp_path.exists());
    }

    #[test]
    fn remove_upload_file_returns_path_by_file_id() {
        let mut session = Session::with_owner(Some("alice".into()));
        assert_eq!(session.owner_user_id.as_deref(), Some("alice"));
        let p = PathBuf::from("/tmp/nonexistent-palier-test.upload");
        session.add_upload_file("f42".into(), p.clone());
        assert_eq!(session.remove_upload_file("f42"), Some(p));
        assert_eq!(session.remove_upload_file("f42"), None);
    }

    #[test]
    fn transient_spinner_and_error_retain_assets_until_last_owner_unmounts() {
        let mut session = Session::new();
        let event = |busy: bool, cancelled: bool| {
            json!({"native":{"v":1},"busy":busy,"cancelled":cancelled})
                .as_object()
                .unwrap()
                .clone()
        };
        let js = || {
            Arc::new(Asset {
                mime: "text/javascript".into(),
                filename: None,
                data: b"export function mount(){}".to_vec().into(),
            })
        };

        // 1. Wait -> success -> wait -> success -> error -> success (single holder, native commits).
        session.add_asset("m1".into(), js());
        session.set_run(event(true, false));
        session.set(
            "k:a".into(),
            "main".into(),
            raw("[0]"),
            "spinner".into(),
            false,
            raw(r#"{"body":"Loading","target":"component","asset_ref":"m1"}"#),
        );
        session.set_run(event(false, false));
        assert!(session.asset("m1").is_some());

        session.set_run(event(true, false));
        session.set(
            "k:a".into(),
            "main".into(),
            raw("[0]"),
            "component".into(),
            true,
            raw(r#"{"ref":"m1","data":{"v":1}}"#),
        );
        session.set_run(event(false, false));
        assert!(session.asset("m1").is_some());

        session.set_run(event(true, false));
        session.set(
            "k:a".into(),
            "main".into(),
            raw("[0]"),
            "spinner".into(),
            false,
            raw(r#"{"body":"Loading","target":"component","asset_ref":"m1"}"#),
        );
        session.set_run(event(false, false));
        assert!(session.asset("m1").is_some());

        session.set_run(event(true, false));
        session.set(
            "k:a".into(),
            "main".into(),
            raw("[0]"),
            "component".into(),
            true,
            raw(r#"{"ref":"m1","data":{"v":2}}"#),
        );
        session.set_run(event(false, false));
        assert!(session.asset("m1").is_some());

        session.set_run(event(true, false));
        session.set(
            "k:a".into(),
            "main".into(),
            raw("[0]"),
            "error".into(),
            false,
            raw(r#"{"body":"Failed","asset_ref":"m1"}"#),
        );
        session.set_run(event(false, false));
        assert!(session.asset("m1").is_some());

        // 2. Shared asset: second holder arrives, first is deleted while second is pending/errored,
        //    then last holder is deleted and the asset is freed.
        session.set_run(event(true, false));
        session.set(
            "k:b".into(),
            "main".into(),
            raw("[1]"),
            "spinner".into(),
            false,
            raw(r#"{"body":"Loading","target":"component","asset_ref":"m1"}"#),
        );
        session.delete("k:a");
        session.set_run(event(false, false));
        assert!(session.asset("m1").is_some());

        session.set_run(event(true, false));
        session.delete("k:b");
        session.set_run(event(false, false));
        assert!(session.asset("m1").is_none());

        // 3. Initial spinner unmounted before first success frees the asset (no leak).
        session.add_asset("early".into(), js());
        session.set_run(event(true, false));
        session.set(
            "k:early".into(),
            "main".into(),
            raw("[2]"),
            "spinner".into(),
            false,
            raw(r#"{"body":"Loading","target":"plotly","asset_ref":"early"}"#),
        );
        session.set_run(event(false, false));
        assert!(session.asset("early").is_some());
        session.set_run(event(true, false));
        session.delete("k:early");
        session.set_run(event(false, false));
        assert!(session.asset("early").is_none());

        // 4. Cancelled pass followed by deletion frees the abandoned asset.
        session.add_asset("abandoned".into(), js());
        session.set_run(event(true, false));
        session.set(
            "k:tmp".into(),
            "main".into(),
            raw("[3]"),
            "spinner".into(),
            false,
            raw(r#"{"body":"Loading","target":"plotly","asset_ref":"abandoned"}"#),
        );
        session.set_run(event(false, true));
        session.set_run(event(true, false));
        session.delete("k:tmp");
        session.set_run(event(false, false));
        assert!(session.asset("abandoned").is_none());

        // 5. Tables (dataframe) do not acquire asset_ref and are not retained across spinner/error.
        session.set(
            "k:tbl".into(),
            "main".into(),
            raw("[4]"),
            "dataframe".into(),
            false,
            raw(r#"{"ref":"tbl1"}"#),
        );
        assert_eq!(session.elements["k:tbl"].blob_ref.as_deref(), Some("tbl1"));
        assert!(session.elements["k:tbl"].asset_ref.is_none());
        session.set(
            "k:tbl".into(),
            "main".into(),
            raw("[4]"),
            "spinner".into(),
            false,
            raw(r#"{"body":"Loading","target":"dataframe"}"#),
        );
        assert!(session.elements["k:tbl"].blob_ref.is_none());
        assert!(session.elements["k:tbl"].asset_ref.is_none());

        // 6. A replacement with no asset must not inherit the previous binding,
        // even when both edits use the same key and the same target kind.
        session.add_asset("fb".into(), js());
        session.set(
            "k:fb".into(),
            "main".into(),
            raw("[5]"),
            "plotly".into(),
            false,
            raw(r#"{"ref":"fb"}"#),
        );
        session.set(
            "k:fb".into(),
            "main".into(),
            raw("[5]"),
            "spinner".into(),
            false,
            raw(r#"{"body":"Loading","target":"plotly"}"#),
        );
        assert!(session.asset("fb").is_none());
        session.delete("k:fb");
        assert!(session.asset("fb").is_none());
    }
}
