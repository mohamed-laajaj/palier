"""Session-owned proposal journal. The browser only gets the human preview."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Literal
from uuid import uuid4

from ..diagnostics import report
from ._chat_meta import _thaw, check_text
from .command import Command, Outcome
from .jobs import Jobs

MAX_PROPOSALS = 8
MAX_RECEIPTS = 1024
Tone = Literal["default", "danger"]
Status = Literal["proposed", "rejected", "expired", "running"] | Outcome
Detail = str | Mapping[str, str | int | float | bool | Decimal | date | None]
Action = Mapping[str, str | None]
MessageField = str | tuple[str, ...] | tuple[Action, ...]
Preview = str | tuple[tuple[str, str], ...]


def preview(detail: Detail) -> Preview:
    if isinstance(detail, str):
        check_text(detail, 2048, optional=True)
        return detail
    if not isinstance(detail, Mapping) or len(detail) > 12:
        raise ValueError("Expected text or up to 12 named fields in a proposal.")
    rows = []
    budget = 2048
    for key, value in detail.items():
        check_text(key, 128)
        if (type(value) not in (str, int, float, bool, Decimal, date, datetime, type(None))
                or (isinstance(value, float) and not math.isfinite(value))
                or (isinstance(value, Decimal) and not value.is_finite())):
            raise ValueError("Use finite, human-readable scalar values for proposal details.")
        text = "—" if value is None else str(value)
        check_text(text, 512, optional=True)
        budget -= len(key.encode()) + len(text.encode())
        if budget < 0:
            raise ValueError("Proposal detail exceeds 2048 UTF-8 bytes.")
        rows.append((key, text))
    return tuple(rows)


def validate(command: Command, jobs: Jobs | None, args: tuple[Any, ...]) -> None:
    if not isinstance(command, Command) or command.jobs is not jobs or command.pending.owner.island:
        raise TypeError("Propose a dashboard @p.command from this session, outside chat blocks.")
    if command.pending.owner.disposed:
        raise ValueError("Cannot propose a disposed command.")
    if type(args) is not tuple:
        raise TypeError("Expected a tuple: use args=(value,) for a single command argument.")
    command._validate_args(args)


@dataclass(frozen=True, eq=False)
class ChatProposal:
    """An action for the reader to decide on, not an instruction to execute."""

    label: str
    title: str
    detail: Preview
    tone: Tone
    key: str | None
    _command: Command = field(repr=False)
    _args: str = field(repr=False)
    _origin: object = field(repr=False)


@dataclass
class Receipt:
    """Keep the original preview on retry. Drop the capability as soon as it is spent."""

    label: str
    key: str | None
    card: dict[str, Any]
    pending: ChatProposal | None = field(repr=False)
    proposal_id: str = field(default_factory=lambda: uuid4().hex)
    status: Status = "proposed"
    run: str = ""
    emit: Callable[..., None] | None = field(default=None, repr=False)
    persist: Callable[[str, str, str], None] | None = field(default=None, repr=False)
    candidate: Outcome | None = None

    def message(self) -> Action:
        return MappingProxyType({"label": self.label, "key": self.key, "status": self.status})

    def show(self, run: str, emit: Callable[..., None]) -> None:
        self.run, self.emit = run, emit
        emit("chat_proposal", proposal_id=self.proposal_id, status=self.status, label=self.label, **self.card)

    def transition(self, status: Status) -> None:
        if not ((self.status == "proposed" and status in ("expired", "rejected", "running"))
                or (self.status == "running" and status in ("done", "unknown", "failed"))):
            raise ValueError("Invalid proposal transition.")
        if self.persist:
            try:
                # The durable compare-and-set precedes dispatch. If the
                # final write fails, never report an unrecorded success.
                self.persist(self.proposal_id, self.status, status)
            except Exception as exc:  # noqa: BLE001 - custom store failures must fail closed
                report(exc)
                status = "expired" if self.status == "proposed" else "unknown"
            if status != "running":
                self.persist = None
        self.status, self.pending = status, None
        if self.emit:
            self.emit("chat_decision", run=self.run, proposal_id=self.proposal_id, status=status)

    def expire(self) -> None:
        if self.pending is not None:
            self.transition("expired")

    def unpublish(self, *, retry: bool = False) -> None:
        self.expire()
        self.run, self.emit = "", None
        if not retry:
            # A hidden/cleared turn can never be regenerated. Its journal
            # needs the decision, not a customer's human-readable preview.
            self.card.clear()

    def complete(self, outcome: Outcome) -> None:
        self.candidate = outcome


class JournalFull(ValueError):
    """Refuse the new capability rather than evict an existing receipt."""


class Journal:
    """Only the session runner admits decisions, executes commands and commits receipts."""

    def __init__(self) -> None:
        self.records: dict[tuple[str, str | int], Receipt] = {}
        self.active: dict[str, Receipt] = {}

    def reserve(self, turn: str, index: int, proposal: ChatProposal, count: int) -> Receipt:
        # A string key cannot collide with an automatically assigned ordinal.
        identity = (turn, proposal.key if proposal.key is not None else index)
        if receipt := self.records.get(identity):
            return receipt
        if count >= MAX_PROPOSALS or len(self.records) >= MAX_RECEIPTS:
            raise JournalFull("Session action journal is full.")
        receipt = Receipt(proposal.label, proposal.key, {
            "title": proposal.title, "detail": proposal.detail, "tone": proposal.tone,
        }, proposal)
        self.records[identity] = self.active[receipt.proposal_id] = receipt
        return receipt

    def discard(self, turn: str, index: int, receipt: Receipt) -> None:
        """Undo an uncommitted reservation, never a published decision."""
        self.records.pop((turn, receipt.key if receipt.key is not None else index), None)
        self.active.pop(receipt.proposal_id, None)
        receipt.emit = receipt.persist = None
        receipt.unpublish()

    def prepare(self, receipt: Receipt, *, run: str, confirm: bool, jobs: Jobs) -> Callable[[], None]:
        def check() -> ChatProposal:
            pending = receipt.pending
            if (not pending or receipt.status != "proposed" or receipt.run != run
                    or self.active.get(receipt.proposal_id) is not receipt):
                raise ValueError("Expired or consumed proposal.")
            if confirm and not pending._command.pending.owner.disposed and pending._command.pending.peek():
                raise ValueError("Command already pending.")
            return pending

        check()

        def decide() -> None:
            pending = check()
            command = pending._command
            if command.pending.owner.disposed:
                receipt.expire()
            elif not confirm:
                receipt.transition("rejected")
            else:
                args = _thaw(pending._args)
                validate(command, jobs, args)
                receipt.transition("running")
                if receipt.status != "running":
                    return
                try:
                    command._dispatch(args, receipt.proposal_id, complete=receipt.complete)
                except (Exception, SystemExit) as exc:  # noqa: BLE001 - never rearm an uncertain write
                    report(exc)
                    receipt.complete("unknown")

        return decide

    def settle(self, *, failed: bool = False, aborted_batch: bool = False) -> None:
        # An async callback runs *inside* the reactive batch. Its return is
        # not proof that invalidations, remounts and publication succeeded.
        for ident, receipt in tuple(self.active.items()):
            if receipt.pending and (failed or receipt.pending._command.pending.owner.disposed):
                receipt.expire()
            if receipt.status == "running":
                if failed or (aborted_batch and receipt.candidate is not None):
                    receipt.transition("unknown")
                elif receipt.candidate is not None:
                    receipt.transition(receipt.candidate)
            if receipt.status not in ("proposed", "running"):
                del self.active[ident]
