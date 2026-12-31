//! The browser projection only. Never keep model context, callbacks or Arrow data here.
//! The lock is private to one session; no serialization under App.sessions.
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, VecDeque};
use std::sync::{Arc, Mutex};
use tokio::sync::broadcast;

const BACKLOG: usize = 64;
const MAX_CHATS: usize = 4;
const MAX_TURNS: usize = 16;
const MAX_TEXT: usize = 128 << 10;
const MAX_BLOCKS: usize = 8;
const MAX_SOURCES: usize = 8;
const MAX_PROPOSALS: usize = 8;

#[derive(Default, Serialize)]
struct Transcript {
    seq: u64,
    turns: VecDeque<Turn>,
}

#[derive(Serialize)]
struct Turn {
    turn: String,
    run: String,
    intent: String,
    question: String,
    files: Vec<String>,
    parts: Vec<Part>,
    status: String,
    historical: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    progress: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    reference: Option<String>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    sources: Vec<Source>,
    // Keep only the previous attempt's receipts until the stream places
    // them again. A retry may reorder cards, never rearm a consumed ID.
    #[serde(skip)]
    previous: Vec<Card>,
    #[serde(skip)]
    stopping: bool,
    #[serde(skip)]
    bytes: usize,
}

#[derive(Serialize)]
struct Source {
    label: String,
    detail: String,
    url: Option<String>,
}

#[derive(Serialize)]
#[serde(untagged)]
enum Part {
    Text {
        text: String,
    },
    Block {
        block: String,
        summary: String,
        after_seq: u64,
        frozen: bool,
    },
    Proposal(Card),
}

#[derive(Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
enum Decision {
    Proposed,
    Running,
    Rejected,
    Expired,
    Done,
    Failed,
    Unknown,
}

impl Decision {
    fn read(value: &Value) -> Option<Self> {
        value.as_str()?;
        Self::deserialize(value).ok()
    }

    fn permits(self, next: Self, answered: bool) -> bool {
        use Decision::*;
        match (self, next) {
            (Proposed, Running | Rejected) => answered,
            (Proposed, Expired) | (Running, Done | Failed | Unknown) => true,
            _ => false,
        }
    }
}

#[derive(Serialize, PartialEq)]
struct Card {
    proposal_id: String,
    label: String,
    title: String,
    detail: Value,
    tone: String,
    status: Decision,
    #[serde(skip_serializing_if = "Option::is_none")]
    reference: Option<String>,
}

// The label of a journal line, so that a visitor can quote it. Its narrow
// shape leaves no room for a message. The outer None refuses the event.
fn reference(e: &Value) -> Option<Option<String>> {
    let Some(value) = e.get("reference") else {
        return Some(None);
    };
    let text = value.as_str()?;
    let code = text.strip_prefix("E-")?;
    let valid = code.len() == 8 && code.bytes().all(|b| matches!(b, b'0'..=b'9' | b'A'..=b'F'));
    valid.then(|| Some(text.to_owned()))
}

// Events are broadcast as received. Never forward a command, arguments or
// an exception hidden in extra fields, even if the snapshot would omit them.
fn card_fields(e: &Value, extra: &[&str]) -> Option<()> {
    e.as_object()?
        .keys()
        .all(|k| {
            matches!(
                k.as_str(),
                "op" | "seq" | "conversation" | "run" | "proposal_id" | "status"
            ) || extra.contains(&k.as_str())
        })
        .then_some(())
}

impl Card {
    fn read(e: &Value) -> Option<Self> {
        card_fields(e, &["label", "title", "detail", "tone"])?;
        let tone = e["tone"].as_str()?;
        if !matches!(tone, "default" | "danger") {
            return None;
        }
        match &e["detail"] {
            Value::String(text) => {
                plain(text, 2048, true)?;
            }
            Value::Array(rows) if rows.len() <= 12 => {
                let mut bytes = 0;
                for row in rows {
                    let [key, value] = row.as_array()?.as_slice() else {
                        return None;
                    };
                    bytes += plain(key.as_str()?, 128, false)?.len();
                    bytes += plain(value.as_str()?, 512, true)?.len();
                    if bytes > 2048 {
                        return None;
                    }
                }
            }
            _ => return None,
        }
        Some(Self {
            proposal_id: field(e, "proposal_id", 64)?.into(),
            label: plain(e["label"].as_str()?, 256, false)?,
            title: plain(e["title"].as_str()?, 256, true)?,
            detail: e["detail"].clone(),
            tone: tone.into(),
            status: Decision::read(&e["status"])?,
            reference: None,
        })
    }
}

impl Source {
    fn read(e: &Value) -> Option<Self> {
        let label = plain(e["label"].as_str()?, 256, false)?;
        let detail = match e.get("detail") {
            None => String::new(),
            Some(value) => plain(value.as_str()?, 1024, true)?,
        };
        let url = match &e["url"] {
            Value::Null => None,
            value => Some(source_url(value.as_str()?)?),
        };
        Some(Self { label, detail, url })
    }
}

impl Turn {
    fn new(e: &Value) -> Option<Self> {
        let run = field(e, "run", 64)?;
        let turn = field(e, "turn", 64)?;
        let question = field(e, "question", 8192)?;
        let intent = e["intent"].as_str().unwrap_or_default();
        if intent.len() > 384 {
            return None;
        }
        let mut files = Vec::new();
        if let Some(names) = e.get("files") {
            for name in names.as_array()? {
                let name = name.as_str()?;
                if files.len() == 4 || name.len() > 1024 {
                    return None;
                }
                files.push(name.to_owned());
            }
        }
        Some(Self {
            turn: turn.into(),
            run: run.into(),
            intent: intent.into(),
            question: question.into(),
            files,
            parts: vec![],
            status: "running".into(),
            historical: false,
            progress: None,
            reference: None,
            sources: vec![],
            stopping: false,
            bytes: 0,
            previous: vec![],
        })
    }

    fn restore(record: &Value, seq: u64) -> Option<Self> {
        let mut turn = Self::new(record)?;
        turn.intent.clear();
        turn.historical = record["historical"].as_bool()?;
        let status = record["status"].as_str()?;
        if !matches!(
            status,
            "done" | "interrupted" | "failed" | "incomplete" | "refused" | "running"
        ) || (turn.historical && status == "running")
        {
            return None;
        }
        turn.status = status.into();
        for source in record["sources"].as_array()? {
            if turn.sources.len() == MAX_SOURCES {
                return None;
            }
            turn.sources.push(Source::read(source)?);
        }
        let mut blocks = 0;
        for part in record["parts"].as_array()? {
            if let Some(text) = part.get("text") {
                let text = text.as_str()?;
                turn.bytes += text.len();
                if text.is_empty()
                    || turn.bytes > MAX_TEXT
                    || matches!(turn.parts.last(), Some(Part::Text { .. }))
                {
                    return None;
                }
                turn.parts.push(Part::Text { text: text.into() });
            } else if part.get("block").is_some() {
                let block = field(part, "block", 64)?;
                let summary = part["summary"].as_str()?;
                if part["frozen"] != true
                    || blocks == MAX_BLOCKS
                    || summary.len() > 2048
                    || turn
                        .parts
                        .iter()
                        .any(|p| matches!(p, Part::Block { block: id, .. } if id == block))
                {
                    return None;
                }
                blocks += 1;
                turn.parts.push(Part::Block {
                    block: block.into(),
                    after_seq: seq,
                    frozen: true,
                    summary: summary.into(),
                });
            } else {
                let card = Card::read(part)?;
                if turn.cards().count() == MAX_PROPOSALS
                    || turn.cards().any(|c| c.proposal_id == card.proposal_id)
                    || (turn.historical
                        && matches!(card.status, Decision::Proposed | Decision::Running))
                    || (card.status == Decision::Proposed && !matches!(status, "done" | "running"))
                {
                    return None;
                }
                turn.parts.push(Part::Proposal(card));
            }
        }
        // While a retry is streaming, earlier receipts can be placed later.
        // Keep them for transition checks, not in the visible transcript.
        if let Some(previous) = record.get("previous") {
            if status != "running" {
                return None;
            }
            for item in previous.as_array()? {
                let card = Card::read(item)?;
                if turn.cards().count() + turn.previous.len() == MAX_PROPOSALS
                    || card.status == Decision::Proposed
                    || turn
                        .cards()
                        .chain(turn.previous.iter())
                        .any(|c| c.proposal_id == card.proposal_id)
                {
                    return None;
                }
                turn.previous.push(card);
            }
        }
        Some(turn)
    }

    fn cards(&self) -> impl Iterator<Item = &Card> {
        self.parts.iter().filter_map(|p| match p {
            Part::Proposal(card) => Some(card),
            _ => None,
        })
    }

    fn propose(&mut self, e: &Value) -> Option<()> {
        let card = Card::read(e)?;
        if self.cards().any(|c| c.proposal_id == card.proposal_id) {
            return None;
        }
        if let Some(i) = self
            .previous
            .iter()
            .position(|c| c.proposal_id == card.proposal_id)
        {
            let old = &self.previous[i];
            // A running job can finish while a replacement answer is streaming.
            if old.status != card.status && !old.status.permits(card.status, false) {
                return None;
            }
            if old.label != card.label
                || old.title != card.title
                || old.detail != card.detail
                || old.tone != card.tone
                || card.status == Decision::Proposed
            {
                return None;
            }
            self.previous.swap_remove(i);
        } else if card.status != Decision::Proposed
            || self.cards().count() + self.previous.len() >= MAX_PROPOSALS
        {
            return None;
        }
        self.parts.push(Part::Proposal(card));
        Some(())
    }
}

fn field<'a>(event: &'a Value, key: &str, max: usize) -> Option<&'a str> {
    event
        .get(key)?
        .as_str()
        .filter(|s| !s.is_empty() && s.len() <= max)
}

fn plain(text: &str, limit: usize, optional: bool) -> Option<String> {
    (text.len() <= limit
        && (optional || !text.trim().is_empty())
        && !text.chars().any(char::is_control))
    .then(|| text.to_owned())
}

// Same intentionally narrow URL vocabulary as ui/_chat_meta.py. A citation
// is a link for the reader, never a request made by the server.
fn source_url(url: &str) -> Option<String> {
    if url.len() > 2048 {
        return None;
    }
    let (scheme, rest) = url.split_once("://")?;
    if !scheme.eq_ignore_ascii_case("https") && !scheme.eq_ignore_ascii_case("http") {
        return None;
    }
    for (i, ch) in rest.bytes().enumerate() {
        if ch == b'%' {
            if !rest
                .as_bytes()
                .get(i + 1..i + 3)?
                .iter()
                .all(u8::is_ascii_hexdigit)
            {
                return None;
            }
        } else if !ch.is_ascii_alphanumeric() && !b"-._~:/?#[]@!$&'()*+,;=".contains(&ch) {
            return None;
        }
    }
    let authority = rest.split(['/', '?', '#']).next()?;
    let suffix = if let Some(bracket) = authority.strip_prefix('[') {
        let (addr, suffix) = bracket.split_once(']')?;
        addr.parse::<std::net::Ipv6Addr>().ok()?;
        suffix
    } else {
        let host = authority.split(':').next()?;
        if host.is_empty() || host.len() > 253 {
            return None;
        }
        if host.bytes().all(|b| b.is_ascii_digit() || b == b'.') {
            host.parse::<std::net::Ipv4Addr>().ok()?;
        } else if host.split('.').any(|s| {
            s.is_empty()
                || s.len() > 63
                || s.starts_with('-')
                || s.ends_with('-')
                || !s.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
        }) {
            return None;
        }
        &authority[host.len()..]
    };
    if !suffix.is_empty() {
        let port = suffix.strip_prefix(':')?;
        if !port.bytes().all(|b| b.is_ascii_digit()) || port.parse::<u16>().ok()? == 0 {
            return None;
        }
    }
    Some(url.to_owned())
}

impl Transcript {
    fn apply(&mut self, e: &Value) -> Option<()> {
        let seq = e["seq"].as_u64()?;
        if seq != self.seq + 1 {
            return None;
        }
        let run = field(e, "run", 64)?;
        let op = e["op"].as_str()?;
        if op == "chat_restore" {
            // Only initialize a fresh projection. A stored frame cannot
            // replace an existing turn or turn a terminal receipt into a button.
            if self.seq != self.turns.len() as u64
                || self.turns.len() >= MAX_TURNS
                || self.turns.back().is_some_and(|t| t.status == "running")
            {
                return None;
            }
            let turn = Turn::restore(&e["record"], seq)?;
            if turn.run != run
                || self
                    .turns
                    .iter()
                    .any(|t| t.run == run || t.turn == turn.turn)
            {
                return None;
            }
            self.turns.push_back(turn);
        } else if op == "chat_start" {
            if self.turns.back().is_some_and(|t| t.status == "running") {
                return None;
            }
            let mut next = Turn::new(e)?;
            if self.turns.back().is_some_and(|t| t.turn == next.turn) {
                if self.turns.back()?.historical {
                    return None;
                }
                let old = self.turns.pop_back()?;
                for part in old.parts {
                    if let Part::Proposal(mut card) = part {
                        if card.status == Decision::Proposed {
                            card.status = Decision::Expired;
                        }
                        next.previous.push(card);
                    }
                }
            } else if self.turns.len() == MAX_TURNS {
                self.turns.pop_front();
            }
            self.turns.push_back(next);
        } else if op == "chat_decision" {
            card_fields(e, &["reference"])?;
            let id = field(e, "proposal_id", 64)?;
            let cause = reference(e)?;
            let next = Decision::read(&e["status"])?;
            let turn = self.turns.iter_mut().find(|t| t.run == run)?;
            let card = turn.parts.iter_mut().find_map(|p| match p {
                Part::Proposal(c) if c.proposal_id == id => Some(c),
                _ => None,
            })?;
            // A historical projection can learn a later outcome, never a capability.
            let settled = turn.historical
                && matches!(
                    (card.status, next),
                    (
                        Decision::Expired,
                        Decision::Unknown | Decision::Rejected | Decision::Done | Decision::Failed
                    ) | (Decision::Unknown, Decision::Done | Decision::Failed)
                );
            if !settled && !card.status.permits(next, turn.status == "done") {
                return None;
            }
            card.status = next;
            card.reference = cause;
        } else if op == "chat_freeze" {
            let block = field(e, "block", 64)?;
            let previous = self.turns.iter_mut().find(|t| t.run == run)?;
            let frozen = previous.parts.iter_mut().find_map(|part| match part {
                Part::Block {
                    block: id, frozen, ..
                } if id == block => Some(frozen),
                _ => None,
            })?;
            *frozen = true;
        } else {
            let current = self.turns.back_mut()?;
            if current.run != run || current.status != "running" {
                return None;
            }
            match op {
                "chat_proposal" => current.propose(e)?,
                "chat_status" => {
                    current.progress = Some(plain(e["message"].as_str()?, 512, false)?);
                }
                "chat_source" => {
                    if current.sources.len() >= MAX_SOURCES {
                        return None;
                    }
                    current.sources.push(Source::read(e)?);
                }
                "chat_delta" => {
                    let text = field(e, "text", 16384)?;
                    if current.bytes + text.len() > MAX_TEXT {
                        return None;
                    }
                    current.bytes += text.len();
                    if let Some(Part::Text { text: tail }) = current.parts.last_mut() {
                        tail.push_str(text);
                    } else {
                        current.parts.push(Part::Text { text: text.into() });
                    }
                }
                "chat_block_reserve" => {
                    let block = field(e, "block", 64)?;
                    let summary = e["summary"].as_str()?;
                    let blocks = current.parts.iter().filter_map(|part| match part {
                        Part::Block { block, .. } => Some(block),
                        _ => None,
                    });
                    if summary.len() > 2048
                        || blocks.clone().count() >= MAX_BLOCKS
                        || blocks.into_iter().any(|id| id == block)
                    {
                        return None;
                    }
                    current.parts.push(Part::Block {
                        block: block.into(),
                        summary: summary.into(),
                        after_seq: seq,
                        frozen: false,
                    });
                }
                "chat_end" => {
                    let status = e["status"].as_str()?;
                    if !matches!(
                        status,
                        "done" | "interrupted" | "failed" | "incomplete" | "refused"
                    ) {
                        return None;
                    }
                    current.reference = reference(e)?;
                    current.progress = None;
                    current.status = status.into();
                }
                _ => return None,
            }
        }
        self.seq = seq;
        Some(())
    }
}

pub struct ChatBus {
    chats: Mutex<BTreeMap<String, Transcript>>,
    updates: broadcast::Sender<Arc<str>>,
}

impl Default for ChatBus {
    fn default() -> Self {
        Self {
            chats: Mutex::default(),
            updates: broadcast::channel(BACKLOG).0,
        }
    }
}

impl ChatBus {
    pub fn publish(&self, event: Value) {
        let Some(id) = field(&event, "conversation", 64) else {
            return;
        };
        let mut chats = self.chats.lock().unwrap_or_else(|p| p.into_inner());
        if event["op"] == "chat_clear" {
            if chats.remove(id).is_none() {
                return;
            }
        } else if let Some(chat) = chats.get_mut(id) {
            if chat.apply(&event).is_none() {
                return;
            }
        } else {
            let mut first = Transcript::default();
            if chats.len() >= MAX_CHATS || first.apply(&event).is_none() {
                return;
            }
            chats.insert(id.to_owned(), first);
        }
        // Never forward the store document directly: subscribers see only
        // the same validated, public Turn fields as on a reconnect.
        let wire = if event["op"] == "chat_restore" {
            serde_json::json!({"op":"chat_restore","conversation":id,"seq":event["seq"],
                               "run":event["run"],"record":chats[id].turns.back()})
            .to_string()
        } else {
            event.to_string()
        };
        let _ = self.updates.send(wire.into());
    }

    pub fn request_stop(&self, id: &str, run: &str) -> bool {
        let mut chats = self.chats.lock().unwrap_or_else(|p| p.into_inner());
        let Some(turn) = chats.get_mut(id).and_then(|t| t.turns.back_mut()) else {
            return false;
        };
        if turn.run != run || turn.status != "running" || turn.stopping {
            return false;
        }
        turn.stopping = true;
        true
    }

    pub fn reset(&self) {
        let mut chats = self.chats.lock().unwrap_or_else(|p| p.into_inner());
        if !chats.is_empty() {
            chats.clear();
            let _ = self
                .updates
                .send(r#"{"op":"chat_snapshot","chats":{}}"#.into());
        }
    }

    // Snapshot and tail are cut under the same lock, including after lag.
    pub fn subscribe(&self, initial: bool) -> (Option<Arc<str>>, broadcast::Receiver<Arc<str>>) {
        let chats = self.chats.lock().unwrap_or_else(|p| p.into_inner());
        let snapshot = (!initial || !chats.is_empty()).then(|| {
            let encoded = serde_json::to_string(&*chats).unwrap_or_else(|_| "{}".to_owned());
            format!(r#"{{"op":"chat_snapshot","chats":{encoded}}}"#).into()
        });
        (snapshot, self.updates.subscribe())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::session::Session;
    use serde_json::json;
    use tokio::sync::broadcast::error::TryRecvError;

    fn start(bus: &ChatBus, seq: u64, turn: &str, run: &str) {
        bus.publish(json!({"op":"chat_start","seq":seq,"conversation":"c","turn":turn,"run":run,"question":"why?"}));
    }

    fn snapshot(bus: &ChatBus) -> Value {
        serde_json::from_str(&bus.subscribe(false).0.unwrap()).unwrap()
    }

    fn annotation(bus: &ChatBus, seq: u64, mut event: Value) {
        event["conversation"] = json!("c");
        event["seq"] = json!(seq);
        event["run"] = json!("r");
        bus.publish(event);
    }

    fn proposal(id: &str) -> Value {
        json!({"op":"chat_proposal","proposal_id":id,"label":"Cancel","title":"AT-104",
               "detail":[["Places","2"]],"tone":"danger","status":"proposed"})
    }

    fn decision(id: &str, status: &str) -> Value {
        json!({"op":"chat_decision","proposal_id":id,"status":status})
    }

    fn archive() -> Value {
        json!({"turn":"t","run":"r","question":"why?","files":["a.csv"],"historical":true,
               "status":"interrupted","sources":[{"label":"Ledger","detail":"local","url":null}],
               "parts":[{"text":"start"},{"block":"b","frozen":true,"summary":"6 places"},
                        {"proposal_id":"id","label":"Apply","detail":"","title":"","tone":"default","status":"unknown"}]})
    }

    #[test]
    fn restored_turn_is_inert_and_only_its_public_fields_reach_the_wire() {
        let bus = ChatBus::default();
        let (_, mut reader) = bus.subscribe(true);
        let mut record = archive();
        record["intent"] = json!("private-intent");
        record["parts"][0]["args"] = json!("private-argument");
        annotation(
            &bus,
            1,
            json!({"op":"chat_restore","record":record,"scope":"private-id"}),
        );
        let wire = reader.try_recv().unwrap();
        assert!(!wire.contains("private"));
        let restored: Value = serde_json::from_str(&wire).unwrap();
        assert_eq!(restored["record"], snapshot(&bus)["chats"]["c"]["turns"][0]);
        assert_eq!(restored["record"]["parts"][1]["frozen"], true);
        assert_eq!(restored["record"]["parts"][2]["status"], "unknown");
        assert!(!bus.request_stop("c", "r"));
        annotation(&bus, 2, decision("id", "running"));
        annotation(&bus, 2, json!({"op":"chat_restore","record":archive()}));
        start(&bus, 2, "t", "retry");
        assert!(matches!(reader.try_recv(), Err(TryRecvError::Empty)));
        start(&bus, 2, "fresh", "new");
        assert_eq!(
            snapshot(&bus)["chats"]["c"]["turns"]
                .as_array()
                .unwrap()
                .len(),
            2
        );
    }

    #[test]
    fn historical_receipts_only_advance_to_an_inert_outcome() {
        for outcome in ["done", "failed"] {
            let bus = ChatBus::default();
            let (_, _reader) = bus.subscribe(true);
            annotation(&bus, 1, json!({"op":"chat_restore","record":archive()}));
            annotation(&bus, 2, decision("id", "proposed"));
            annotation(&bus, 2, decision("id", outcome));
            annotation(&bus, 3, decision("id", "running"));
            assert_eq!(
                snapshot(&bus)["chats"]["c"]["turns"][0]["parts"][2]["status"],
                outcome
            );
        }
    }

    #[test]
    fn a_failure_reference_survives_reconnection_and_cannot_carry_a_message() {
        for invalid in [
            json!("ValueError: private"),
            json!("E-0a1b2c3d"),
            json!("E-0A1B2C3D private"),
            json!(7),
            json!(null),
        ] {
            let bus = ChatBus::default();
            let (_, mut reader) = bus.subscribe(true);
            start(&bus, 1, "t", "r");
            annotation(&bus, 2, proposal("id"));
            reader.try_recv().unwrap();
            reader.try_recv().unwrap();
            annotation(
                &bus,
                3,
                json!({"op":"chat_end","status":"failed","reference":invalid}),
            );
            assert!(matches!(reader.try_recv(), Err(TryRecvError::Empty)));
            annotation(&bus, 3, json!({"op":"chat_end","status":"done"}));
            annotation(&bus, 4, decision("id", "running"));
            let mut failed = decision("id", "failed");
            failed["reference"] = invalid;
            annotation(&bus, 5, failed.clone());
            assert_eq!(
                snapshot(&bus)["chats"]["c"]["turns"][0]["parts"][0]["status"],
                "running"
            );
            failed["reference"] = json!("E-0A1B2C3D");
            annotation(&bus, 5, failed);
            assert_eq!(
                snapshot(&bus)["chats"]["c"]["turns"][0]["parts"][0]["reference"],
                "E-0A1B2C3D"
            );
        }
        let bus = ChatBus::default();
        let (_, _reader) = bus.subscribe(true);
        start(&bus, 1, "t", "r");
        assert!(
            snapshot(&bus)["chats"]["c"]["turns"][0]
                .get("reference")
                .is_none()
        );
        annotation(
            &bus,
            2,
            json!({"op":"chat_end","status":"failed","reference":"E-0A1B2C3D"}),
        );
        assert_eq!(
            snapshot(&bus)["chats"]["c"]["turns"][0]["reference"],
            "E-0A1B2C3D"
        );
    }

    #[test]
    fn invalid_history_never_mints_a_capability_or_advances_the_sequence() {
        let bus = ChatBus::default();
        let (_, mut reader) = bus.subscribe(true);
        for (path, value) in [
            ("/historical", json!(null)),
            ("/status", json!("running")),
            ("/parts/2/status", json!("proposed")),
            ("/parts/2/status", json!("running")),
            ("/parts/1/frozen", json!(false)),
            ("/parts/1/summary", json!("x".repeat(2049))),
            ("/parts/0/text", json!("x".repeat(MAX_TEXT + 1))),
            ("/sources/0/url", json!("file:///local")),
            ("/run", json!("different")),
            ("/files", json!(["a", "b", "c", "d", "e"])),
        ] {
            let mut record = archive();
            *record.pointer_mut(path).unwrap() = value;
            annotation(&bus, 1, json!({"op":"chat_restore","record":record}));
        }
        assert!(matches!(reader.try_recv(), Err(TryRecvError::Empty)));
        assert_eq!(snapshot(&bus)["chats"], json!({}));
    }

    #[test]
    fn switching_threads_retires_old_tokens_and_only_the_visible_stream_resumes() {
        let bus = ChatBus::default();
        for n in 0..100 {
            let id = format!("retired-{n}");
            bus.publish(
                json!({"op":"chat_restore","seq":1,"conversation":id,"run":"r","record":archive()}),
            );
            bus.publish(json!({"op":"chat_clear","conversation":id}));
        }
        let mut record = archive();
        record["historical"] = json!(false);
        record["status"] = json!("running");
        annotation(&bus, 1, json!({"op":"chat_restore","record":record}));
        assert!(!bus.request_stop("retired-99", "r"));
        annotation(&bus, 2, json!({"op":"chat_delta","text":" continued"}));
        annotation(&bus, 3, json!({"op":"chat_end","status":"done"}));
        let cut = snapshot(&bus);
        assert_eq!(cut["chats"].as_object().unwrap().len(), 1);
        let last = &cut["chats"]["c"]["turns"][0];
        assert_eq!(last["parts"][3]["text"], " continued");
        assert_eq!(last["status"], "done");
    }

    #[test]
    fn archive_windows_obey_the_same_limits_as_live_conversations() {
        let bus = ChatBus::default();
        for n in 1..=MAX_TURNS + 1 {
            let mut record = archive();
            record["turn"] = json!(format!("turn-{n}"));
            record["run"] = json!(format!("r{n}"));
            bus.publish(json!({"op":"chat_restore","seq":n,"conversation":"c","run":record["run"],"record":record}));
        }
        for id in 1..=MAX_CHATS {
            bus.publish(json!({"op":"chat_restore","seq":1,"conversation":format!("c{id}"),"run":"r","record":archive()}));
        }
        let cut = snapshot(&bus);
        assert_eq!(cut["chats"].as_object().unwrap().len(), MAX_CHATS);
        assert_eq!(
            cut["chats"]["c"]["turns"].as_array().unwrap().len(),
            MAX_TURNS
        );
    }

    #[test]
    fn decisions_follow_their_own_run_across_lag_reconnect_and_later_answers() {
        for outcome in ["done", "unknown", "failed", "rejected", "expired"] {
            let bus = ChatBus::default();
            let (_, mut slow) = bus.subscribe(true);
            start(&bus, 1, "t", "r");
            annotation(&bus, 2, json!({"op":"chat_delta","text":"before"}));
            annotation(
                &bus,
                3,
                json!({"op":"chat_block_reserve","block":"b","summary":"total"}),
            );
            annotation(&bus, 4, proposal("id"));
            annotation(&bus, 5, json!({"op":"chat_delta","text":"after"}));
            annotation(&bus, 6, decision("id", "running")); // not before chat_end
            annotation(&bus, 6, json!({"op":"chat_end","status":"done"}));
            let before = snapshot(&bus);
            let parts = &before["chats"]["c"]["turns"][0]["parts"];
            assert_eq!(parts[0]["text"], "before");
            assert_eq!(parts[1]["block"], "b");
            assert_eq!(parts[2]["status"], "proposed");
            assert_eq!(parts[3]["text"], "after");
            let executed = !matches!(outcome, "rejected" | "expired");
            annotation(
                &bus,
                7,
                decision("id", if executed { "running" } else { outcome }),
            );
            start(&bus, 8, "t2", "r2");
            for seq in 9..=90 {
                bus.publish(
                    json!({"op":"chat_delta","seq":seq,"conversation":"c","run":"r2","text":"a"}),
                );
            }
            assert!(matches!(slow.try_recv(), Err(TryRecvError::Lagged(_))));
            let (cut, mut next) = bus.subscribe(false);
            let resumed: Value = serde_json::from_str(&cut.unwrap()).unwrap();
            assert_eq!(
                resumed["chats"]["c"]["turns"][0]["parts"][2]["status"],
                if executed { "running" } else { outcome }
            );
            annotation(&bus, 91, decision("id", "running"));
            annotation(&bus, 91, decision("id", "proposed"));
            annotation(&bus, 91, decision("id", "rejected"));
            if executed {
                annotation(&bus, 91, decision("id", outcome));
                assert_eq!(
                    serde_json::from_str::<Value>(&next.try_recv().unwrap()).unwrap()["status"],
                    outcome
                );
                annotation(&bus, 92, decision("id", "done"));
            }
            assert!(matches!(next.try_recv(), Err(TryRecvError::Empty)));
            let log = &snapshot(&bus)["chats"]["c"]["turns"];
            assert_eq!(log[0]["parts"][2]["status"], outcome);
            assert_eq!(log[1]["parts"][0]["text"], "a".repeat(82));
        }
    }

    #[test]
    fn regenerating_can_move_receipts_but_never_rewrite_the_preview_or_rearm() {
        let bus = ChatBus::default();
        start(&bus, 1, "t", "r");
        annotation(&bus, 2, proposal("a"));
        annotation(&bus, 3, proposal("b"));
        annotation(&bus, 4, json!({"op":"chat_end","status":"done"}));
        annotation(&bus, 5, decision("a", "running"));
        annotation(&bus, 6, decision("b", "expired"));
        start(&bus, 7, "t", "retry");
        let show = |seq: u64, id: &str, status: &str, label: &str| {
            let mut item = proposal(id);
            item["conversation"] = json!("c");
            item["run"] = json!("retry");
            item["seq"] = json!(seq);
            item["status"] = json!(status);
            item["label"] = json!(label);
            bus.publish(item);
        };
        show(8, "a", "proposed", "Cancel");
        show(8, "b", "done", "Cancel");
        show(8, "b", "expired", "Cancel");
        show(9, "a", "done", "Changed");
        show(9, "a", "done", "Cancel");
        annotation(&bus, 10, decision("a", "failed"));
        let log = &snapshot(&bus)["chats"]["c"];
        assert_eq!(log["seq"], 9);
        assert_eq!(log["turns"].as_array().unwrap().len(), 1);
        let parts = &log["turns"][0]["parts"];
        assert_eq!(parts[0]["status"], "expired");
        assert_eq!(parts[1]["status"], "done");
        assert_eq!(parts[1]["label"], "Cancel");
        assert!(log["turns"][0].get("previous").is_none());
    }

    #[test]
    fn only_bounded_preview_fields_and_legal_transitions_reach_subscribers() {
        let bus = ChatBus::default();
        start(&bus, 1, "t", "r");
        let (_, mut rx) = bus.subscribe(false);
        for (field, bad) in [
            ("label", json!("é".repeat(129))),
            ("title", json!("a\n")),
            ("tone", json!("link")),
            ("args", json!([123])),
            ("command", json!("fn")),
            ("proposal_id", json!("")),
            ("status", json!("done")),
            ("status", json!({"proposed":null})),
            ("detail", json!("a".repeat(2049))),
            ("detail", json!([["a", 3]])),
            ("detail", json!(vec![["a", "b"]; 13])),
            ("detail", json!(vec![["a", &"b".repeat(512)]; 4])),
        ] {
            let mut item = proposal("a");
            item[field] = bad;
            annotation(&bus, 2, item);
        }
        assert!(matches!(rx.try_recv(), Err(TryRecvError::Empty)));
        for seq in 2..10 {
            annotation(&bus, seq, proposal(&seq.to_string()));
            annotation(&bus, seq + 1, proposal(&seq.to_string())); // duplicate
        }
        annotation(&bus, 10, proposal("ninth"));
        annotation(&bus, 10, json!({"op":"chat_end","status":"done"}));
        let mut bad = decision("2", "running");
        bad["args"] = json!([7]);
        annotation(&bus, 11, bad);
        annotation(&bus, 11, decision("2", "done"));
        annotation(&bus, 11, decision("missing", "running"));
        let log = &snapshot(&bus)["chats"]["c"];
        assert_eq!(log["seq"], 10);
        assert_eq!(log["turns"][0]["status"], "done");
        assert_eq!(
            log["turns"][0]["parts"].as_array().unwrap().len(),
            MAX_PROPOSALS
        );
    }

    #[test]
    fn progress_resumes_at_the_latest_value_and_only_sources_survive_the_end() {
        let bus = ChatBus::default();
        let (_, mut slow) = bus.subscribe(true);
        start(&bus, 1, "t", "r");
        annotation(&bus, 2, json!({"op":"chat_delta","text":"a"}));
        annotation(
            &bus,
            3,
            json!({"op":"chat_source","label":"Orders","detail":"June",
                                   "url":"https://example.org:443/a%20b?x=3#t"}),
        );
        for seq in 4..=100 {
            annotation(
                &bus,
                seq,
                json!({"op":"chat_status","message":seq.to_string()}),
            );
        }
        assert!(matches!(slow.try_recv(), Err(TryRecvError::Lagged(_))));
        let (cut, mut next) = bus.subscribe(false);
        let resumed: Value = serde_json::from_str(&cut.unwrap()).unwrap();
        let turn = &resumed["chats"]["c"]["turns"][0];
        assert_eq!(turn["progress"], "100");
        assert_eq!(turn["sources"][0]["detail"], "June");
        annotation(&bus, 101, json!({"op":"chat_delta","text":"b"}));
        annotation(&bus, 102, json!({"op":"chat_end","status":"interrupted"}));
        annotation(&bus, 103, json!({"op":"chat_status","message":"late"}));
        annotation(&bus, 103, json!({"op":"chat_source","label":"late"}));
        assert_eq!(
            serde_json::from_str::<Value>(&next.try_recv().unwrap()).unwrap()["seq"],
            101
        );
        let final_log = snapshot(&bus);
        let last = &final_log["chats"]["c"]["turns"][0];
        assert!(last.get("progress").is_none());
        assert_eq!(last["sources"], turn["sources"]);
        assert_eq!(last["parts"], json!([{"text":"ab"}]));
        start(&bus, 103, "t", "second");
        annotation(&bus, 104, json!({"op":"chat_source","label":"stale run"}));
        let retry = snapshot(&bus);
        assert_eq!(retry["chats"]["c"]["seq"], 103);
        assert!(retry["chats"]["c"]["turns"][0].get("sources").is_none());
    }

    #[test]
    fn invalid_or_excess_annotations_neither_advance_nor_broadcast() {
        let bus = ChatBus::default();
        start(&bus, 1, "t", "r");
        let (_, mut updates) = bus.subscribe(false);
        for event in [
            json!({"op":"chat_status","message":"é".repeat(257)}),
            json!({"op":"chat_status","message":"  "}),
            json!({"op":"chat_status","message":1}),
            json!({"op":"chat_source","label":"\n"}),
            json!({"op":"chat_source","label":"a".repeat(257)}),
            json!({"op":"chat_source","label":"ok","detail":true}),
            json!({"op":"chat_source","label":"ok","detail":"a".repeat(1025)}),
            json!({"op":"chat_source","label":"ok","url":123}),
        ] {
            annotation(&bus, 2, event);
        }
        for url in [
            "javascript:x",
            "data:image/png;base64,abc",
            "//example.org",
            "/img",
            "http:",
            "https:///x",
            "https://a@b",
            "http://host:65536",
            "https://host/%",
            "http://a\\b",
            "https://a/<img>",
            "https://a/\t",
            &format!("http://a/{}", "a".repeat(2040)),
        ] {
            annotation(&bus, 2, json!({"op":"chat_source","label":"a","url":url}));
        }
        assert!(matches!(updates.try_recv(), Err(TryRecvError::Empty)));
        annotation(
            &bus,
            2,
            json!({"op":"chat_status","message":"é".repeat(256)}),
        );
        for seq in 3..=11 {
            annotation(
                &bus,
                seq,
                json!({"op":"chat_source","label":"a".repeat(256),
                "detail":"é".repeat(512),"url":"http://[::1]:8000/"}),
            );
        }
        let log = &snapshot(&bus)["chats"]["c"];
        assert_eq!(log["seq"], 10);
        assert_eq!(
            log["turns"][0]["sources"].as_array().unwrap().len(),
            MAX_SOURCES
        );
    }

    #[test]
    fn slow_chat_resumes_at_the_snapshot_cut_without_lagging_the_view() {
        let mut session = Session::new();
        let (before, mut view) = session.attach();
        let bus = &session.chat;
        let (initial, mut slow) = bus.subscribe(true);
        assert!(initial.is_none());
        start(bus, 1, "t", "r");
        for seq in 2..=10_001 {
            bus.publish(
                json!({"op":"chat_delta","conversation":"c","seq":seq,"run":"r","text":"é"}),
            );
        }
        assert!(
            matches!(slow.try_recv(), Err(TryRecvError::Lagged(n)) if n == 10_001 - BACKLOG as u64)
        );
        let (cut, mut next) = bus.subscribe(false);
        bus.publish(
            json!({"op":"chat_end","conversation":"c","seq":10002,"run":"r","status":"done"}),
        );
        let projection: Value = serde_json::from_str(&cut.unwrap()).unwrap();
        let log = &projection["chats"]["c"];
        assert_eq!(log["seq"], 10001);
        assert_eq!(
            log["turns"][0]["parts"],
            json!([{"text":"é".repeat(10_000)}])
        );
        let tail: Value = serde_json::from_str(&next.try_recv().unwrap()).unwrap();
        assert_eq!(tail["seq"], 10002);
        assert!(matches!(next.try_recv(), Err(TryRecvError::Empty)));
        assert!(matches!(view.try_recv(), Err(TryRecvError::Empty)));
        assert_eq!(session.snapshot(), before);
    }

    #[test]
    fn slots_survive_snapshot_and_stale_stop_or_text_cannot_touch_a_retry() {
        let bus = ChatBus::default();
        start(&bus, 1, "t", "r");
        for (i, event) in [
            json!({"op":"chat_delta","text":"before"}),
            json!({"op":"chat_block_reserve","block":"b","summary":"KPI"}),
            json!({"op":"chat_delta","text":"after"}),
            json!({"op":"chat_end","status":"done"}),
            json!({"op":"chat_freeze","block":"b"}),
        ]
        .iter_mut()
        .enumerate()
        {
            event["seq"] = json!(i + 2);
            event["run"] = json!("r");
            event["conversation"] = json!("c");
            bus.publish(event.take());
        }
        assert_eq!(
            snapshot(&bus)["chats"]["c"]["turns"][0]["parts"],
            json!([
                {"text":"before"},{"block":"b","summary":"KPI","after_seq":3,"frozen":true},{"text":"after"}
            ])
        );
        start(&bus, 7, "t", "r2");
        assert!(!bus.request_stop("c", "r"));
        assert!(!bus.request_stop("other", "r2"));
        assert!(bus.request_stop("c", "r2"));
        assert!(!bus.request_stop("c", "r2"));
        bus.publish(json!({"op":"chat_delta","seq":8,"conversation":"c","run":"r","text":"late"}));
        bus.publish(
            json!({"op":"chat_end","seq":8,"conversation":"c","run":"r2","status":"interrupted"}),
        );
        let now = snapshot(&bus);
        let turns = now["chats"]["c"]["turns"].as_array().unwrap();
        assert_eq!(turns.len(), 1);
        assert_eq!(turns[0]["status"], "interrupted");
        assert_eq!(turns[0]["parts"], json!([]));
        bus.publish(json!({"op":"chat_clear","conversation":"c"}));
        assert_eq!(snapshot(&bus)["chats"], json!({}));
    }

    #[test]
    fn chat_bus_recovers_from_poisoned_mutex_without_panicking() {
        let bus = std::sync::Arc::new(ChatBus::default());
        let poison = bus.clone();
        let _ = std::thread::spawn(move || {
            let _guard = poison.chats.lock().unwrap();
            panic!("intentional poison");
        })
        .join();
        assert!(bus.chats.is_poisoned());
        start(&bus, 1, "t", "r");
        assert!(bus.request_stop("c", "r"));
        assert!(bus.subscribe(false).0.is_some());
        bus.reset();
        assert_eq!(snapshot(&bus)["chats"], json!({}));
    }
}
