"""Session-owned chat execution, independent of transcript storage and model SDKs."""

from __future__ import annotations

import inspect
import math
import threading
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeVar, overload
from uuid import uuid4

from .._cleanup import finish_all
from ..chat_store import ChatStore
from ..diagnostics import report, trace
from ..reactive import Derived, Owner, Signal, State
from ..reactive.owner import current_owner
from ..reactive.signal import _Pending
from ._chat_actions import ChatProposal, Journal, JournalFull, MessageField, Receipt
from ._chat_meta import Source, _freeze
from ._chat_run import ChatBlock, ChatTurn, Item, Output
from .extras import UploadedFile
from .jobs import Context, Jobs, Result
from .recovery import PackedLimitError
from .screen import Screen, current

if TYPE_CHECKING:
    from ._chat_history import History

MAX_TURNS = 16
MAX_LIVE = 5
LIVE_BYTES = 16 << 20
MAX_FILES = 4
MAX_FILE_BYTES = 8 << 20
Handler = TypeVar("Handler", bound=Callable[..., Any])
Renderer = TypeVar("Renderer", bound=Callable[..., None])


@dataclass
class Exchange:
    turn: str
    run: str
    question: str
    captured: str | None
    content: list[str] = field(default_factory=list)
    summaries: list[str] = field(default_factory=list)
    status: str = "running"
    actions: dict[str, Receipt] = field(default_factory=dict)
    position: int = 0
    parts: list[dict[str, Any]] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    filenames: list[str] = field(default_factory=list)
    reference: str = ""  # the journal line behind a failed answer


@dataclass
class Live:
    chat: Conversation
    exchange: Exchange
    owner: Owner
    size: int


class _Outbox:
    """Stage one durable batch, including its non-wire effects, until save()."""

    def __init__(self, chat: Conversation) -> None:
        entry = chat.exchange
        self.events: list[dict[str, Any]] = []
        self.seq, self.mounts = chat.seq, len(chat.hub._mounts)
        self.content, self.summaries, self.sources = len(entry.content), len(entry.summaries), len(entry.sources)
        # Text deltas coalesce into the last part. Keep its original value,
        # not a copy of the complete text stream or any block payload.
        self.parts = entry.parts.copy()
        if self.parts:
            self.parts[-1] = self.parts[-1].copy()
        self.position = entry.position
        self.actions = entry.actions.copy()

    def rollback(self, chat: Conversation) -> None:
        entry = chat.exchange
        chat.seq = self.seq
        mounts = chat.hub._mounts
        mounts[self.mounts:] = [mount for mount in mounts[self.mounts:] if mount[0] is not chat]
        del entry.content[self.content:]
        del entry.summaries[self.summaries:]
        del entry.sources[self.sources:]
        position = self.position
        for part in entry.parts[len(self.parts):]:
            if "proposal_id" in part:
                ident = part["proposal_id"]
                receipt = entry.actions[ident]
                if ident in self.actions:
                    receipt.unpublish(retry=True)  # retained receipt from an earlier attempt
                else:
                    chat.hub.journal.discard(entry.turn, position, receipt)
                position += 1
        entry.position = self.position
        entry.parts, entry.actions = self.parts, self.actions


class ChatHub:
    """One per screen, independent of lazy page owners and restartable queries."""

    def __init__(self, screen: Screen) -> None:
        self.screen = screen
        self.ready = threading.Event()
        self.jobs = Jobs(screen.runtime, screen.jobs.user, screen.jobs.broker, self.wake)
        self.jobs.resources = screen.resources
        self.chats: dict[str, Conversation] = {}
        self.hidden: OrderedDict[str, Conversation] = OrderedDict()
        self.live: OrderedDict[str, Live] = OrderedDict()
        self.journal = Journal()
        self._active: dict[str, Output] = {}
        self._lock = threading.Lock()
        self._mounts: list[tuple[Conversation, ChatBlock, str, int]] = []
        self.references: dict[str, str] = {}  # proposal -> the journal line behind its failed command

    def wake(self) -> None:
        if not self.ready.is_set():
            self.ready.set()
            self.screen.jobs.wake()

    def stop(self, conversation: str, run: str) -> None:
        with self._lock:
            output = self._active.get(conversation)
            if output is not None and output.id == run:
                output.stop()

    def pump(self) -> bool:
        """Only terminal outcomes use a Jobs mailbox. Text has its own accumulator."""
        self.ready.clear()
        directory_changed = False
        if self.jobs.ready:
            self.jobs.drain(reactive=False)
        for chat in (*self.chats.values(), *self.hidden.values()):
            output = chat.output
            if output is None:
                continue
            if not output.stopped.is_set():
                message, items = output.take()
                # Admit a batch to the durable store before publishing its
                # text, reservations or decisions. A crash after a visible
                # delta must not discard that delta on restart. Progress on
                # its own during a live stream never needs a database write.
                if chat.history and (items or (message is not None and output.status != "running")):
                    chat.outbox = _Outbox(chat)
                if message is not None:
                    chat.event("chat_status", message=message)
                try:
                    chat.consume(items)
                    if items and output.status == "running" and not chat.save():
                        output.status = "failed"
                        if output.ticket:
                            output.ticket.cancel()
                except JournalFull as exc:
                    chat.failed(exc)
                    output.status = "failed"
                    if output.ticket:
                        output.ticket.cancel()
            with self._lock:
                if output.stopped.is_set():
                    output.status = "interrupted"
                if output.status != "running":
                    self._active.pop(chat.id, None)
            if output.status != "running":
                if output.stopped.is_set() and output.ticket is not None:
                    output.ticket.cancel()
                output.ticket = None
                chat.end(output.status)
                directory_changed |= chat.conflict and chat.view is not None
        self.journal.settle()
        return bool(self._mounts) or directory_changed

    def commit(self) -> None:
        def render() -> None:
            mounts, self._mounts = self._mounts, []
            for chat, block, slot, seq in mounts:
                chat.mount(block, slot, seq)
        self.screen.runtime.mount_batch(render)

    def retire(self, slot: str) -> None:
        item = self.live.pop(slot)
        item.owner.dispose()
        item.chat.freeze(slot, item.exchange.run)

    def close(self) -> None:
        with finish_all() as step:
            step(self.journal.settle, failed=True)
            for chat in (*self.chats.values(), *self.hidden.values()):
                step(chat.clear, closing=True)
            self.hidden.clear()
            step(self.jobs.close)
            self._mounts.clear()
            self.live.clear()


class Conversation:
    def __init__(self, hub: ChatHub, history: History | None = None) -> None:
        self.hub = hub
        self.history = history
        self.thread = ""
        self.version = 0
        self.offset = 0
        self.older = False
        self.hidden = False
        self.outbox: _Outbox | None = None
        self.conflict = False
        self.id = uuid4().hex
        self.seq = 0
        self.entries: deque[Exchange] = deque(maxlen=MAX_TURNS)
        # Only the last turn can be regenerated. Prior messages keep no file bytes.
        self.files: tuple[UploadedFile, ...] = ()
        self.output: Output | None = None
        self.view: ChatView | None = None
        self.archived = False

    @property
    def exchange(self) -> Exchange:
        return self.entries[-1]

    def failed(self, error: BaseException) -> None:
        """The reader only sees that the answer failed. Say which journal line tells why."""
        report(error)
        if failure := trace(error):
            self.exchange.reference = failure.reference

    def event(self, op: str, **fields: Any) -> None:
        if op == "chat_decision" and (reference := self.hub.references.pop(fields["proposal_id"], "")):
            fields["reference"] = reference
        if self.hidden:
            return
        self.seq += 1
        emit = self.hub.screen.chat_emit if self.outbox is None else self.outbox.events.append
        emit({
            "op": "chat", "params": {"op": op, "conversation": self.id, "seq": self.seq,
                                     "run": self.exchange.run, **fields},
        })

    def freeze(self, slot: str, run: str) -> None:
        self.event("chat_freeze", block=slot, run=run)

    def save(self) -> bool:
        if self.history and not self.conflict:
            try:
                self.history.save(self)
            except Exception as exc:  # noqa: BLE001 - stop publishing a conflicted or unrecordable answer
                self.conflict = True
                self.failed(exc)
        if self.outbox is not None:
            pending, self.outbox = self.outbox, None
            if self.conflict:
                pending.rollback(self)
            else:
                for event in pending.events:
                    self.hub.screen.chat_emit(event)
        return not self.conflict

    def end(self, status: str) -> None:
        entry = self.exchange
        entry.status = status
        # A replacement answer cannot erase a decision, even if the new
        # stream omits the card or is interrupted before reaching it.
        if self.save():
            for receipt in entry.actions.values():
                if receipt.run != entry.run:
                    receipt.show(entry.run, self.event)
        else:
            entry.status = status = "failed"
            if self.history and self.view:
                self.history.refresh(self.view)
        if status != "done":
            for receipt in entry.actions.values():
                receipt.expire()
        reference = {"reference": entry.reference} if status == "failed" and entry.reference else {}
        self.event("chat_end", status=status, **reference)
        self.output = None

    def release(self, exchange: Exchange | None = None) -> None:
        for entry in self.entries if exchange is None else (exchange,):
            for receipt in entry.actions.values():
                receipt.expire()
        self.freeze_blocks(exchange)

    def freeze_blocks(self, exchange: Exchange | None = None) -> None:
        for slot, item in tuple(self.hub.live.items()):
            if item.chat is self and (exchange is None or exchange is item.exchange):
                self.hub.retire(slot)

    def detach(self) -> None:
        self.release()
        self.hub.screen.uploads.pop(self.id, None)
        if self.view is not None:
            self.view.staged.clear()
        self.view = None

    def clear(self, *, closing: bool = False) -> None:
        with self.hub._lock:
            if output := self.hub._active.pop(self.id, None):
                output.stop()
                if output.ticket is not None:
                    output.ticket.cancel()
                    output.ticket = None
        self.release()
        if (self.archived or self.history) and self.output:
            self.end("interrupted")
        for entry in self.entries:
            for receipt in entry.actions.values():
                receipt.unpublish()
        if not self.archived and not self.hidden:
            self.hub.screen.chat_emit({"op": "chat", "params": {"op": "chat_clear", "conversation": self.id}})
        self.output = None
        self.entries.clear()
        self.files = ()
        if self.view is not None:
            self.view.staged.clear()
        self.hub.screen.uploads.pop(self.id, None)
        self.seq = 0
        self.id = uuid4().hex
        if not closing and self.view is not None:
            self.view.register_uploads()
            self.view.identity.set(self.id)

    def messages(self) -> tuple[Mapping[str, MessageField], ...]:
        items: list[Mapping[str, MessageField]] = []
        for entry in self.entries:
            text = "".join(entry.content)
            omitted = entry.status in ("failed", "incomplete", "refused") or (
                entry.status == "interrupted" and not text.strip()
            )
            actions = tuple(receipt.message() for receipt in entry.actions.values())
            if omitted and not actions:
                continue
            question: dict[str, MessageField] = {"role": "user", "content": entry.question}
            if entry.status == "running" and actions:
                question["actions"] = actions  # a regeneration sees the existing decisions
            items.append(MappingProxyType(question))
            if entry.status != "running":
                message: dict[str, MessageField] = {
                    "role": "assistant", "content": "" if omitted else text, "status": entry.status,
                }
                if actions:
                    message["actions"] = actions
                if entry.summaries and not omitted:
                    message["summaries"] = tuple(entry.summaries)
                items.append(MappingProxyType(message))
        return tuple(items)

    def prepare(self, request: Any, intent: str) -> Callable[[], None]:
        view = self.view
        if not view or not isinstance(request, dict) or request.get("conversation") != self.id:
            raise ValueError("This conversation is not mounted.")
        kind = request.get("action")
        if self.history:
            if kind not in ("send", "regenerate", "confirm", "reject"):
                return self.history.prepare(self, view, request)
            if self.offset or self.conflict:
                raise ValueError("Reopen the latest conversation before interacting.")
        if kind in ("confirm", "reject"):
            if (request.keys() != {"conversation", "action", "run", "proposal_id"}
                    or not isinstance(request["proposal_id"], str)):
                raise ValueError("Invalid proposal decision.")
            entry = next((e for e in self.entries if e.run == request["run"]), None)
            if not entry or entry.status != "done" or request["proposal_id"] not in entry.actions:
                raise ValueError("Unavailable or stale proposal.")
            return self.hub.journal.prepare(entry.actions[request["proposal_id"]], run=entry.run,
                                            confirm=kind == "confirm", jobs=self.hub.screen.jobs)
        if kind == "clear":
            return self.clear
        if self.output is not None or view.handler is None:
            raise ValueError("Conversation unavailable.")
        retry = kind == "regenerate"
        if retry and self.entries and request.get("run") == self.exchange.run:
            turn, question, captured = self.exchange.turn, self.exchange.question, self.exchange.captured
            if captured is None:
                raise ValueError("Historical turns have no live capture. Ask a new question.")
            files = self.files
            if request.get("files") or (files and (not view.max_bytes or sum(f.size for f in files) > view.max_bytes)):
                raise ValueError("Attachments are no longer available for this turn.")
        elif kind == "send" and isinstance(request.get("text"), str):
            question = request["text"].strip()
            if not question or len(question.encode()) > 8192:
                raise ValueError("Invalid question.")
            turn, captured = uuid4().hex, view.capture()
            files = view.attachments(request.get("files", []))
        else:
            raise ValueError("Invalid chat intent.")
        handler, renderers, timeout = view.handler, frozenset(view.renderers), view.timeout
        asynchronous = inspect.isasyncgenfunction(handler) or inspect.iscoroutinefunction(handler)
        worker = None if asynchronous else self.hub.jobs.broker.worker

        def start() -> None:
            actions: dict[str, Receipt] = {}
            if retry:
                self.release(self.exchange)
                actions = self.entries.pop().actions
                for receipt in actions.values():
                    receipt.unpublish(retry=True)
            elif len(self.entries) == MAX_TURNS:
                self.older = True
                self.release(self.entries[0])
                for receipt in self.entries[0].actions.values():
                    receipt.unpublish()
            self.output = output = Output(self.hub.wake, self.hub.screen.jobs)
            self.files = files
            view.staged.clear()
            names = [f.name[:255] for f in files]
            self.entries.append(Exchange(turn, output.id, question, captured, actions=actions, filenames=names))
            recorded = self.save()
            if self.history and recorded:
                self.history.refresh(view)
            self.event("chat_start", turn=turn, question=question, intent=intent, files=names)
            if not recorded:
                self.end("failed")
                return
            messages = self.messages()

            async def compute(ctx: Context, publish: Callable[[Result], None]) -> None:
                await output.produce(handler, ChatTurn(question, messages, ctx, renderers, output, files),
                                     captured, timeout, worker=worker)

            def finish(result: Result) -> None:
                output.finish(result)
                if result.error and output.status == "failed" and not output.stopped.is_set():
                    self.failed(result.error)

            output.ticket = self.hub.jobs.start(compute, finish, user_async=asynchronous)
            with self.hub._lock:
                self.hub._active[self.id] = output

        return start

    def consume(self, items: list[Item]) -> None:
        for item in items:
            entry = self.exchange
            if isinstance(item, str):
                entry.content.append(item)
                if self.history:
                    if entry.parts and "text" in entry.parts[-1]:
                        entry.parts[-1]["text"] += item
                    else:
                        entry.parts.append({"text": item})
                for pos in range(0, len(item), 4096):
                    self.event("chat_delta", text=item[pos:pos + 4096])
            elif isinstance(item, Source):
                if self.history:
                    entry.sources.append(item)
                self.event("chat_source", label=item.label, detail=item.detail, url=item.url)
            elif isinstance(item, ChatProposal):
                receipt = self.hub.journal.reserve(entry.turn, entry.position, item, len(entry.actions))
                entry.position += 1
                entry.actions[receipt.proposal_id] = receipt
                if self.history:
                    entry.parts.append({"proposal_id": receipt.proposal_id})
                    if receipt.pending:
                        self.history.bind(receipt)
                receipt.show(entry.run, self.event)
                if (not self.hidden and self.view is None) or item._command.pending.owner.disposed:
                    receipt.expire()
            else:
                slot = uuid4().hex
                if self.history:
                    entry.parts.append({"block": slot, "summary": item.summary})
                self.event("chat_block_reserve", block=slot, summary=item.summary)
                if item.summary:
                    self.exchange.summaries.append(item.summary)
                if not self.view or item._renderer not in self.view.renderers:
                    self.freeze(slot, self.exchange.run)
                else:
                    self.hub._mounts.append((self, item, slot, self.seq))

    def mount(self, block: ChatBlock, slot: str, seq: int) -> None:
        view = self.view
        if view is None or block.size > LIVE_BYTES:
            self.freeze(slot, self.exchange.run)
            return
        live = self.hub.live
        while len(live) >= MAX_LIVE or sum(x.size for x in live.values()) + block.size > LIVE_BYTES:
            self.hub.retire(next(iter(live)))
        screen = self.hub.screen
        old = screen.prefix, screen.parents
        screen.prefix, screen.parents = screen.reserve(), [view.ident]
        try:
            with screen.mount(view.owner, island=slot, path=slot) as owner:
                live[slot] = Live(self, self.exchange, owner, block.size)
                container = screen.element("chat_slot", {
                    "conversation": self.id, "block": slot, "after_seq": seq,
                })
                screen.parents.append(container)
                try:
                    with screen.mount(owner, path=slot):
                        block._mount(slot)
                except (Exception, SystemExit) as exc:  # noqa: BLE001 - render only this block's error
                    screen.failure(exc)
        finally:
            screen.prefix, screen.parents = old


class ChatView:
    """A view owns declarations and pending uploads, not the accepted conversation."""

    def __init__(self, conversation: Conversation, key: str, timeout: float, *,
                 max_bytes: int, props: dict[str, Any], span: int | None) -> None:
        self.owner = current_owner()
        self.title = props["title"]
        self.chat = conversation
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.staged: dict[str, UploadedFile] = {}
        self.handler: Callable[..., Any] | None = None
        self.inputs: dict[str, Signal[Any]] = {}
        self.renderers: set[Callable[..., None]] = set()
        self.identity = State(conversation.id)
        self.conversation_id = Derived(lambda: self.identity())
        self.directory: State[dict[str, Any]] | None = None
        if conversation.history:
            self.directory = State(conversation.history.directory(conversation))
            props["history"] = self.directory
        # Pulled after declarations: the handler and its inputs are registered by then.
        def display(fields: dict[str, Any]) -> dict[str, Any]:
            fields["disabled"] = fields["context"] != "ready"
            return fields

        self.ident = current().element("chat", {
            **props, "conversation": self.identity, "context": Derived(self.availability),
            "max_bytes": max_bytes, "max_files": MAX_FILES if max_bytes else 0,
            "replayable": False,
        }, key=key, action=True, span=span, render=display)
        conversation.view = self
        self.register_uploads()
        self.owner._bindings.callback(self._detach)

    def _detach(self) -> None:
        self.chat.detach()

    def register_uploads(self) -> None:
        if self.max_bytes:
            self.chat.hub.screen.uploads[self.chat.id] = self.stage

    def stage(self, ident: str, file: UploadedFile) -> None:
        if file.size > self.max_bytes:
            return
        while (len(self.staged) >= MAX_FILES
               or sum(f.size for f in self.staged.values()) + file.size > self.max_bytes):
            del self.staged[next(iter(self.staged))]
        self.staged[ident] = file

    def attachments(self, ids: Any) -> tuple[UploadedFile, ...]:
        if (not isinstance(ids, list) or len(ids) > MAX_FILES
                or not all(isinstance(k, str) and k in self.staged for k in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("Invalid or expired attachments.")
        return tuple(self.staged[k] for k in ids)

    def availability(self) -> str:
        if self.handler is None:
            return "unavailable"
        try:
            values = {name: signal() for name, signal in self.inputs.items()}
        except _Pending:
            return "loading"
        except Exception as exc:  # noqa: BLE001 - keep the draft even on a failed dependency
            report(exc)
            return "unavailable"
        if any(signal._stale for signal in self.inputs.values()):
            return "loading"
        try:
            _freeze(values)
        except PackedLimitError:
            return "oversized"
        except ValueError:
            return "unsupported"
        return "ready"

    def capture(self) -> str:
        result = {}
        for name, signal in self.inputs.items():
            try:
                result[name] = signal.peek()
            except Exception as exc:
                raise ValueError("Chat context unavailable.") from exc
            if signal._stale:
                raise ValueError("Chat context is stale.")
        return _freeze(result)

    @overload
    def on_message(self, func: Handler, /) -> Handler: ...

    @overload
    def on_message(self, /, *, capture: dict[str, Signal[Any]] | None = None) -> Callable[[Handler], Handler]: ...

    def on_message(
        self, func: Handler | None = None, /, *, capture: dict[str, Signal[Any]] | None = None,
    ) -> Handler | Callable[[Handler], Handler]:
        """Register one handler. Return or yield text, registered blocks or action proposals."""
        def register(fn: Handler) -> Handler:
            if self.handler is not None:
                raise ValueError("A chat accepts one @on_message handler.")
            self.inputs = dict(capture or {})
            inspect.signature(fn).bind(None, **self.inputs)
            for value in self.inputs.values():
                if not isinstance(value, Signal):
                    raise TypeError("Capture a scalar signal, not a live dataset.")
                self.owner._check_source(value.owner)
            self.handler = fn
            return fn
        return register if func is None else register(func)

    def block(self, fn: Renderer) -> Renderer:
        """Register a synchronous renderer for an isolated, interactive part of a reply."""
        if (not callable(fn) or inspect.iscoroutinefunction(fn)
                or inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn)):
            raise TypeError("Chat block renderers are synchronous.")
        self.renderers.add(fn)
        return fn


def chat(
    title: str = "", *, key: str = "chat", placeholder: str = "", suggestions: Sequence[str] = (),
    attachments: bool = False, max_bytes: int = MAX_FILE_BYTES, height: int = 440,
    timeout: float = 120, span: int | None = None, store: ChatStore | None = None,
) -> ChatView:
    """Mount a chat. Use @chat.on_message to return or stream text, blocks and proposals.

    A stable key reconnects a page to its session history. Attachments are opt-in;
    max_bytes is the combined limit for up to four files in a single turn.
    Pass store=chat_store(path) to keep scoped threads and branch from past turns.
    Restored turns have no live commands, captures, files or block renderers.
    """
    screen = current()
    if not isinstance(key, str) or not key.strip():
        raise ValueError("A chat needs a stable key.")
    if not isinstance(title, str) or not isinstance(placeholder, str):
        raise TypeError("Chat title and placeholder must be strings.")
    if (isinstance(suggestions, str) or len(suggestions) > 8
            or any(not isinstance(s, str) or not s.strip() or len(s.encode()) > 8192 for s in suggestions)):
        raise ValueError("Use up to eight non-empty chat suggestions.")
    if type(height) is not int or height < 120:
        raise ValueError("Chat height must be at least 120 pixels.")
    if type(attachments) is not bool or type(max_bytes) is not int or not 1 <= max_bytes <= MAX_FILE_BYTES:
        raise ValueError("Use attachments=True and a total max_bytes between 1 byte and 8 MiB.")
    if current_owner().island or screen.form or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Declare a chat outside forms and isolated blocks with a positive timeout.")
    if screen.chat is None:
        screen.chat = ChatHub(screen)
    chats = screen.chat.chats
    ident = f"k:{key}"
    if ident not in chats and len(chats) >= 4:
        raise ValueError("Chat session budget exceeded.")
    if screen.exporting:
        store = None  # static app exports never open a user's history
    if ident not in chats:
        if store is None:
            chats[ident] = Conversation(screen.chat)
        else:
            from ._chat_history import History

            chats[ident] = History(screen.chat, ident, store).first()
    elif (chats[ident].history is None) != (store is None):
        raise ValueError("Use a distinct chat key for a different storage policy.")
    return ChatView(chats[ident], key, timeout, max_bytes=max_bytes if attachments else 0, span=span,
                    props={"title": title, "placeholder": placeholder, "height": height,
                           "suggestions": list(suggestions)})
