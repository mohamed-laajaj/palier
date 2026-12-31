"""One chat widget, one authenticated namespace. Only the visible thread goes on the wire."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from functools import partial
from typing import cast
from uuid import uuid4

from ..chat_store import ChatStore, Record
from ._chat_actions import Receipt, Status
from ._chat_meta import Source, check_text
from .chat import MAX_TURNS, ChatHub, ChatView, Conversation, Exchange

PAGE = 24
MAX_HIDDEN = 4


def _snapshot(entry: Exchange, *, wire: bool) -> Record:
    # Construct from a closed vocabulary, never vars(entry), the command
    # arguments, the upload objects, a renderer, or the handler's capture.
    parts: list[Record] = []
    placed: set[str] = set()

    def card(receipt: Receipt) -> None:
        part = dict(receipt.card, proposal_id=receipt.proposal_id, label=receipt.label, status=receipt.status)
        if not wire:
            part["key"] = receipt.key
        parts.append(part)
        placed.add(receipt.proposal_id)

    for item in entry.parts:
        if "proposal_id" in item:
            card(entry.actions[item["proposal_id"]])
        elif "summary" in item:
            parts.append({"block": item["block"], "summary": item["summary"], "frozen": True}
                         if wire else {"summary": item["summary"]})
        else:
            parts.append({"text": item["text"]})
    # On a crash midway through regeneration the earlier receipts still
    # belong to this logical turn. In a live reply end() places missing cards.
    if not wire or entry.status != "running":
        for ident, receipt in entry.actions.items():
            if ident not in placed:
                card(receipt)
    result: Record = {
        "turn": entry.turn, "run": entry.run, "question": entry.question, "files": list(entry.filenames),
        "status": entry.status, "parts": parts, "historical": entry.captured is None,
        "sources": [{"label": s.label, "detail": s.detail, "url": s.url} for s in entry.sources],
    }
    if wire and entry.status == "running":
        result["previous"] = [
            dict(r.card, proposal_id=r.proposal_id, label=r.label, status=r.status)
            for r in entry.actions.values() if r.proposal_id not in placed
        ]
    return result


def _restore(data: Record) -> Exchange:
    # A store read never conveys a live capability. Project transient states
    # conservatively without changing an in-flight writer in another session.
    status = data["status"]
    entry = Exchange(data["turn"], data["run"], data["question"], None,
                     status="interrupted" if status == "running" else status, filenames=data["files"])
    entry.sources = [Source(**item) for item in data["sources"]]
    for part in data["parts"]:
        if "text" in part:
            entry.content.append(part["text"])
            entry.parts.append({"text": part["text"]})
        elif "summary" in part:
            if part["summary"]:
                entry.summaries.append(part["summary"])
            entry.parts.append({"block": uuid4().hex, "summary": part["summary"]})
        else:
            ident = part["proposal_id"]
            state = {"running": "unknown", "proposed": "expired"}.get(part["status"], part["status"])
            if state not in ("unknown", "expired", "done", "failed", "rejected"):
                raise ValueError("Invalid stored action status.")
            entry.actions[ident] = Receipt(part["label"], part["key"],
                {k: part[k] for k in ("title", "detail", "tone")}, None, proposal_id=ident, status=cast(Status, state))
            entry.parts.append({"proposal_id": ident})
    return entry


class History:
    def __init__(self, hub: ChatHub, key: str, store: ChatStore):
        self.hub, self.key, self.store = hub, key, store
        user = hub.screen.jobs.user
        if user.authenticated:
            if not user.id.strip():
                raise ValueError("A persistent chat requires an authenticated user ID.")
            principal = ("user", user.id)
        else:
            if os.environ.get("PALIER_AUTH_MODE", "none").strip().lower() not in ("", "none"):
                raise ValueError("Anonymous chat storage is disabled when authentication is configured.")
            principal = ("local", "")
        self.scope = json.dumps([*principal, key], ensure_ascii=False, separators=(",", ":"))
        self.query = ""
        self.page = 0

    def first(self) -> Conversation:
        recent = self.store.list_threads(self.scope, "", limit=1, offset=0)
        if not recent:
            return Conversation(self.hub, self)
        chat = self.load(recent[0]["id"])
        self.project(chat)
        return chat

    def load(self, thread: str, offset: int = 0) -> Conversation:
        data = self.store.load(self.scope, thread, limit=MAX_TURNS, offset=offset)
        if offset and not data["turns"]:
            raise ValueError("No earlier turns.")
        chat = Conversation(self.hub, self)
        chat.thread, chat.version, chat.offset = thread, data["version"], offset
        chat.older = bool(data["turns"] and data["turns"][0]["pos"] > 1)
        chat.entries.extend(_restore(item) for item in data["turns"])
        return chat

    @staticmethod
    def project(chat: Conversation) -> None:
        for entry in chat.entries:
            chat.event("chat_restore", run=entry.run, record=_snapshot(entry, wire=True))

    def save(self, chat: Conversation) -> None:
        if not chat.thread:
            chat.thread = self.store.create(self.scope)
        chat.version = self.store.save(self.scope, chat.thread, chat.version, _snapshot(chat.exchange, wire=False))

    def bind(self, receipt: Receipt) -> None:
        # Keep the independent audit sink, not the view or conversation,
        # until an accepted command finishes (possibly after thread deletion).
        receipt.persist = partial(self.store.decide, self.scope)

    def directory(self, chat: Conversation) -> Record:
        rows = self.store.list_threads(self.scope, self.query, limit=PAGE + 1, offset=PAGE * self.page)
        active = next((r for r in rows if r["id"] == chat.thread), None)
        if chat.thread and active is None and not chat.conflict:
            active = self.store.load(self.scope, chat.thread, limit=0, offset=0)
        return {
            "thread": chat.thread, "title": active["title"] if active else "",
            "parent": active["parent"] if active else None, "page": self.page, "query": self.query,
            "items": [{k: row[k] for k in ("id", "title", "parent")} for row in rows[:PAGE]],
            "more": len(rows) > PAGE, "offset": chat.offset, "older": chat.older, "conflict": chat.conflict,
        }

    def refresh(self, view: ChatView) -> None:
        if view.directory is not None:
            if view.chat.conflict:
                # The backend may be down. Don't query it again just to
                # tell the reader that their answer couldn't be saved.
                view.directory.set({**view.directory.peek(), "conflict": True})
            else:
                view.directory.set(self.directory(view.chat))

    def _cached(self, thread: str) -> Conversation | None:
        return next((c for c in self.hub.hidden.values() if c.history is self and c.thread == thread), None)

    def _show(self, view: ChatView, chat: Conversation) -> None:
        hub = self.hub
        old = view.chat
        hub.hidden.pop(chat.id, None)
        # Detach the renderer, not its producer or accepted actions. An
        # invisible stream only updates the store and its bounded mailbox.
        old.freeze_blocks()
        hub.screen.uploads.pop(old.id, None)
        view.staged.clear()
        old.view = None
        hub.screen.chat_emit({"op": "chat", "params": {"op": "chat_clear", "conversation": old.id}})
        old.hidden = True
        if (old.thread and not old.offset and not old.conflict and (old.thread != chat.thread or chat.offset)
                and old.entries and old.exchange.captured is not None):
            hub.hidden[old.id] = old
        else:
            old.clear(closing=True)
        while len(hub.hidden) > MAX_HIDDEN:
            victim = next(c for c in hub.hidden.values() if c.output is None)
            del hub.hidden[victim.id]
            victim.clear(closing=True)

        # New transport identity on every mount, including back/forward.
        # The persistent identifier is never an upload or Stop token.
        with hub._lock:
            output = hub._active.pop(chat.id, None)
            chat.id = uuid4().hex
            if output is not None:
                hub._active[chat.id] = output
        chat.seq, chat.hidden = 0, False
        chat.view = view
        view.chat = hub.chats[self.key] = chat
        view.register_uploads()
        self.query, self.page = "", 0
        with hub.screen.runtime.batch():
            view.identity.set(chat.id)
            self.refresh(view)
        self.project(chat)

    def prepare(self, chat: Conversation, view: ChatView, request: Record) -> Callable[[], None]:
        action = request.get("action")
        fields = {
            "new": (), "open": ("thread",), "rename": ("thread", "title"), "delete": ("thread",),
            "branch": ("thread", "run"), "search": ("query",), "older": (), "newer": (), "clear": (),
        }
        if not isinstance(action, str) or action not in fields:
            raise ValueError("Invalid history action.")
        allowed = {"conversation", "action", *fields[action]}
        if action == "search" and "page" in request:
            allowed.add("page")
        if request.keys() != allowed:
            raise ValueError("Invalid history request.")
        if action == "search":
            query, page = request["query"], request.get("page", 0)
            check_text(query, 256, optional=True)
            if type(page) is not int or not 0 <= page <= 1_000_000:
                raise ValueError("Invalid search page.")

            def search() -> None:
                self.query, self.page = query, page
                self.refresh(view)
            return search

        target = request.get("thread", chat.thread)
        if action != "new":
            if not isinstance(target, str) or not target or len(target) > 64:
                raise ValueError("Unavailable conversation.")
            if action != "open" and target != chat.thread:
                raise ValueError("Not the displayed thread.")
            meta = self.store.load(self.scope, target, limit=0, offset=0)
        if action == "rename":
            title = request["title"]
            check_text(title, 256)

            def rename() -> None:
                self.store.rename(self.scope, target, title.strip())
                self.refresh(view)
            return rename
        if action in ("delete", "clear"):
            def remove() -> None:
                self.store.delete(self.scope, target)
                if cached := self._cached(target):
                    del self.hub.hidden[cached.id]
                    cached.conflict = True
                    cached.clear(closing=True)
                chat.conflict = True
                self._show(view, Conversation(self.hub, self))
            return remove
        if action == "branch":
            run = request["run"]
            if chat.conflict or not any(e.run == run and e.status != "running" for e in chat.entries):
                raise ValueError("Choose a completed turn to branch from.")

        cached = self._cached(target) if action in ("open", "newer") else None
        if (chat.output and len(self.hub.hidden) >= MAX_HIDDEN and cached is None
                and all(c.output for c in self.hub.hidden.values())):
            raise ValueError("Wait for a background response to finish.")
        if action in ("new", "branch"):
            def create() -> None:
                thread = self.store.create(self.scope, parent=target, through=run) if action == "branch" else ""
                self._show(view, self.load(thread) if thread else Conversation(self.hub, self))
            return create
        offset = chat.offset + MAX_TURNS if action == "older" else chat.offset - MAX_TURNS if action == "newer" else 0
        if offset < 0 or (action == "older" and not chat.older):
            raise ValueError("No further turns.")
        same = action == "open" and target == chat.thread and not chat.offset
        retained = chat if same else cached
        if retained and not offset and not retained.conflict and retained.version == meta["version"]:
            # A receipt is versioned independently of the transcript. Refresh
            # only inert projections, including a branch's inherited prefix.
            historical = [e for e in retained.entries if e.captured is None and e.actions]
            latest = self.load(target) if historical else None
            if latest is None or latest.version == retained.version:
                decisions = {e.run: e.actions for e in latest.entries} if latest else {}

                def resume() -> None:
                    for entry in historical:
                        for ident, receipt in entry.actions.items():
                            status = decisions[entry.run][ident].status
                            if receipt.status != status and receipt.status in ("expired", "unknown"):
                                receipt.status = status
                                retained.event("chat_decision", run=entry.run, proposal_id=ident, status=status)
                    if same:
                        self.refresh(view)
                    else:
                        self._show(view, retained)
                return resume
        loaded = self.load(target, offset)

        def switch() -> None:
            if cached and not offset:
                del self.hub.hidden[cached.id]
                cached.conflict = True
                cached.clear(closing=True)
            self._show(view, loaded)
        return switch
