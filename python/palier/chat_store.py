"""Opt-in transcript store. The session, not the browser, supplies every scope."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from time import monotonic, sleep, time_ns
from typing import Any, Protocol
from uuid import uuid4

Record = dict[str, Any]


class ChatStore(Protocol):
    """Synchronous scoped repository. See docs/CHAT.md for the record and CAS contracts."""

    def list_threads(self, scope: str, query: str, *, limit: int, offset: int) -> list[Record]:
        """Most recently active first; return metadata only."""
        ...

    def load(self, scope: str, thread: str, *, limit: int, offset: int) -> Record:
        """Read an inert window from the tail in chronological order. Missing/foreign: ValueError."""
        ...

    def create(self, scope: str, *, parent: str | None = None, through: str | None = None) -> str:
        """Create an empty thread or copy a parent's prefix through the given run, inclusively."""
        ...

    def rename(self, scope: str, thread: str, title: str) -> None: ...

    def delete(self, scope: str, thread: str) -> None:
        """Delete the conversation, never the independent action journal."""
        ...

    def save(self, scope: str, thread: str, version: int, turn: Record) -> int:
        """Atomically append/update the tail and register new receipts; return the new version."""
        ...

    def decide(self, scope: str, proposal_id: str, previous: str, status: str) -> None:
        """Commit a conditional transition before returning. A conflict must raise."""
        ...


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS chat_threads (
        scope TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, created INTEGER NOT NULL,
        updated INTEGER NOT NULL, parent TEXT, fork TEXT, version INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(scope,id))""",
    "CREATE INDEX IF NOT EXISTS chat_recent ON chat_threads(scope,updated DESC,id)",
    """CREATE TABLE IF NOT EXISTS chat_turns (
        scope TEXT NOT NULL, thread TEXT NOT NULL, pos INTEGER NOT NULL, turn TEXT NOT NULL,
        run TEXT NOT NULL, question TEXT NOT NULL, status TEXT NOT NULL, body TEXT NOT NULL,
        search TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL,
        PRIMARY KEY(scope,thread,pos), UNIQUE(scope,thread,run),
        FOREIGN KEY(scope,thread) REFERENCES chat_threads(scope,id) ON DELETE CASCADE)""",
    # Deliberately no cascade to this table. Copies in branches reference the
    # very same decision, and an accepted write can complete after deletion.
    """CREATE TABLE IF NOT EXISTS chat_actions (
        scope TEXT NOT NULL, id TEXT NOT NULL, thread TEXT NOT NULL, turn TEXT NOT NULL,
        preview TEXT NOT NULL, status TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL,
        PRIMARY KEY(scope,id))""",
    "CREATE INDEX IF NOT EXISTS chat_action_owner ON chat_actions(scope,thread,status)",
)


def _require(found: object) -> None:
    if not found:
        raise ValueError("Unavailable or changed conversation.")


def _encode(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _initialize(db: sqlite3.Connection) -> None:
    # Concurrent workers opening a new file can both hold a read lock
    # before switching it to WAL. SQLite returns BUSY immediately in
    # that case, even with a busy timeout. Retry only this idempotent
    # initialization, outside any transaction. Never replay a decision.
    deadline = monotonic() + 5
    delay = 0.005
    while True:
        try:
            db.execute("PRAGMA journal_mode=WAL").fetchone()
            break
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                raise
            sleep(delay)
            delay = min(delay * 2, 0.1)
    db.execute("PRAGMA synchronous=NORMAL")
    with db:
        db.execute("BEGIN IMMEDIATE")
        for statement in _SCHEMA:
            db.execute(statement)
        if db.execute("PRAGMA user_version").fetchone()[0] == 0:
            db.execute("PRAGMA user_version=1")


class _SQLite:
    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path).expanduser().absolute()
        self._ready = False

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if not self._ready and not self.path.exists():
            self.path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if not self._ready:
                _initialize(db)
                self._ready = True
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db

    def list_threads(self, scope: str, query: str, *, limit: int, offset: int) -> list[Record]:
        # Literal substring, including punctuation, wildcards and accents.
        # Neither query text nor a conversation identifier is SQL syntax.
        with self._transaction() as db:
            db.create_function("fold", 1, str.casefold)
            rows = db.execute("""
                SELECT id,title,created,updated,parent,fork,version FROM chat_threads AS t
                WHERE scope=:scope AND (:q='' OR instr(fold(title),:q) OR EXISTS (
                    SELECT 1 FROM chat_turns AS u WHERE u.scope=t.scope AND u.thread=t.id
                    AND instr(u.search,:q)))
                ORDER BY updated DESC,id LIMIT :n OFFSET :skip
            """, {"scope": scope, "q": query.casefold(), "n": max(0, min(limit, 51)), "skip": max(0, offset)})
            return [dict(row) for row in rows]

    def load(self, scope: str, thread: str, *, limit: int, offset: int) -> Record:
        with self._transaction() as db:
            meta = db.execute("SELECT id,title,created,updated,parent,fork,version FROM chat_threads "
                              "WHERE scope=? AND id=?", (scope, thread)).fetchone()
            _require(meta)
            turns = []
            # A second reader (including a fork) has no claim on the live
            # worker's lease. Never change its CAS state just to read history.
            for row in db.execute("""
                SELECT pos,turn,run,question,body,created,updated,
                       CASE WHEN status='running' THEN 'interrupted' ELSE status END AS status FROM chat_turns
                WHERE scope=? AND thread=? ORDER BY pos DESC LIMIT ? OFFSET ?
            """, (scope, thread, max(0, min(limit, 16)), max(0, offset))):
                turn = dict(row)
                turn.update(json.loads(turn.pop("body")))
                for part in turn["parts"]:
                    if "proposal_id" in part:
                        receipt = db.execute("""
                            SELECT preview,CASE status WHEN 'proposed' THEN 'expired'
                                WHEN 'running' THEN 'unknown' ELSE status END AS status
                            FROM chat_actions WHERE scope=? AND id=?
                        """, (scope, part["proposal_id"])).fetchone()
                        _require(receipt)
                        part.update(json.loads(receipt["preview"]), status=receipt["status"])
                turns.append(turn)
            return {**dict(meta), "turns": turns[::-1]}

    def create(self, scope: str, *, parent: str | None = None, through: str | None = None) -> str:
        _require((parent is None) == (through is None))
        ident = uuid4().hex
        with self._transaction(write=True) as db:
            title = ""
            if parent is not None:
                source = db.execute("SELECT pos,question FROM chat_turns WHERE scope=? AND thread=? "
                                    "AND run=?", (scope, parent, through)).fetchone()
                _require(source)
                title = "↳ " + " ".join(source["question"].split())[:72]
            now = time_ns()
            db.execute("INSERT INTO chat_threads(scope,id,title,created,updated,parent,fork) VALUES(?,?,?,?,?,?,?)",
                       (scope, ident, title, now, now, parent, through))
            if parent is not None:
                db.execute("""INSERT INTO chat_turns(scope,thread,pos,turn,run,question,status,body,search,created,updated)
                    SELECT scope,?,pos,turn,run,question,
                        CASE WHEN status='running' THEN 'interrupted' ELSE status END,
                        body,search,created,updated FROM chat_turns
                    WHERE scope=? AND thread=? AND pos<=?""", (ident, scope, parent, source["pos"]))
        return ident

    def rename(self, scope: str, thread: str, title: str) -> None:
        if type(title) is not str:
            raise ValueError("Conversation title must be a string.")
        if any(not ch.isprintable() for ch in title):
            raise ValueError("Conversation title must contain only printable characters.")
        cleaned = title.strip()
        if not cleaned or len(cleaned) > 200:
            raise ValueError("Conversation title must be 1 to 200 printable characters.")
        with self._transaction(write=True) as db:
            _require(db.execute("UPDATE chat_threads SET title=?,updated=? WHERE scope=? AND id=?",
                                (cleaned, time_ns(), scope, thread)).rowcount)

    def delete(self, scope: str, thread: str) -> None:
        with self._transaction(write=True) as db:
            _require(db.execute("DELETE FROM chat_threads WHERE scope=? AND id=?", (scope, thread)).rowcount)
            db.execute("UPDATE chat_actions SET status='expired',updated=? "
                       "WHERE scope=? AND thread=? AND status='proposed'", (time_ns(), scope, thread))
            db.execute("UPDATE chat_threads SET parent=NULL WHERE scope=? AND parent=?", (scope, thread))

    def save(self, scope: str, thread: str, version: int, turn: Record) -> int:
        parts = []
        text = [turn["question"]]
        with self._transaction(write=True) as db:
            now = time_ns()
            title = " ".join(turn["question"].split())[:72]
            _require(db.execute("""
                UPDATE chat_threads SET version=version+1,updated=?,title=CASE WHEN title='' THEN ? ELSE title END
                WHERE scope=? AND id=? AND version=?
            """, (now, title, scope, thread, version)).rowcount)
            last = db.execute("SELECT pos,turn,status FROM chat_turns WHERE scope=? AND thread=? ORDER BY pos DESC LIMIT 1",
                              (scope, thread)).fetchone()
            pos = last["pos"] + int(last["turn"] != turn["turn"]) if last else 1
            # Only a successful CAS can retire a predecessor left by a crash.
            # A reader alone must not interrupt another session's writer.
            if last and pos != last["pos"] and last["status"] == "running":
                db.execute("UPDATE chat_turns SET status='interrupted',updated=? WHERE scope=? AND thread=? AND pos=?",
                           (now, scope, thread, last["pos"]))
            for part in turn["parts"]:
                if "proposal_id" in part:
                    preview = {k: part[k] for k in ("key", "label", "detail", "tone", "title")}
                    db.execute("""INSERT INTO chat_actions(scope,id,thread,turn,preview,status,created,updated)
                        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(scope,id) DO NOTHING""",
                               (scope, part["proposal_id"], thread, turn["turn"], _encode(preview),
                                part["status"], now, now))
                    parts.append({"proposal_id": part["proposal_id"]})
                elif "summary" in part:
                    parts.append({"summary": part["summary"]})
                    text.append(part["summary"])
                else:
                    parts.append({"text": part["text"]})
                    text.append(part["text"])
            body = _encode({"parts": parts, "files": turn["files"], "sources": turn["sources"]})
            db.execute("""INSERT INTO chat_turns(scope,thread,pos,turn,run,question,status,body,search,created,updated)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(scope,thread,pos) DO UPDATE SET run=excluded.run,status=excluded.status,
                body=excluded.body,search=excluded.search,updated=excluded.updated""",
                       (scope, thread, pos, turn["turn"], turn["run"], turn["question"], turn["status"], body,
                        "\n".join(text).casefold(), now, now))
        return version + 1

    def decide(self, scope: str, proposal_id: str, previous: str, status: str) -> None:
        transitions = {"proposed": ("running", "expired", "rejected"), "running": ("done", "unknown", "failed")}
        _require(status in transitions.get(previous, ()))
        with self._transaction(write=True) as db:
            now = time_ns()
            _require(db.execute("UPDATE chat_actions SET status=?,updated=? WHERE scope=? AND id=? AND status=?",
                                (status, now, scope, proposal_id, previous)).rowcount)
            if status != "expired":
                db.execute("UPDATE chat_threads SET updated=? WHERE scope=? AND id=("
                           "SELECT thread FROM chat_actions WHERE scope=? AND id=?)",
                           (now, scope, scope, proposal_id))


def chat_store(path: str | os.PathLike[str]) -> ChatStore:
    """Open an opt-in SQLite transcript store. Schema creation is lazy, on the first chat mount."""
    if not os.fspath(path) or os.fspath(path) == ":memory:":
        raise ValueError("Use a SQLite file for persistence or store=None for an in-memory chat.")
    return _SQLite(path)
