"""An intent is not a signal. Only the validated event dispatcher can invoke it."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable, Sequence
from copy import deepcopy
from typing import Any, Literal, overload

from ..reactive import Derived, Signal, State
from ..reactive.owner import acting, current_owner
from ..reactive.signal import _Pending, command_runtime
from .jobs import CancelToken, Context, Result, Ticket
from .query import Query, command_queries
from .screen import Props, current
from .warehouse import Warehouse

Target = Query[Any] | Warehouse
Outcome = Literal["done", "failed", "unknown"]


class Command:
    def __init__(self, func: Callable[..., Any], invalidates: Sequence[Target]) -> None:
        self.screen = current()
        self.jobs = self.screen.jobs
        self.pending = State(False)
        self.error = State[str | None](None)
        self.result = State[Any](None)
        self._func = func
        self._ticket: Ticket | None = None
        params = inspect.signature(func).parameters
        self._ctx = params.get("ctx")
        self._ctx_first = (
            self._ctx is not None
            and next(iter(params)) == "ctx"
            and self._ctx.kind != inspect.Parameter.KEYWORD_ONLY
        )
        self._targets = tuple(invalidates)
        if inspect.isasyncgenfunction(func) or inspect.isgeneratorfunction(func) or not all(
            isinstance(q, (Query, Warehouse)) for q in self._targets
        ):
            raise TypeError("Commands return one result and invalidate queries or SQL datasets.")
        for query in self._targets:
            self.pending.owner._check_source(
                query.frame.owner if isinstance(query, Warehouse) else query.owner
            )

    def _arguments(self, args: tuple[Any, ...], ctx: Context | None) -> tuple[tuple[Any, ...], dict[str, Any]]:
        if self._ctx_first:
            return (ctx, *args), {}
        if self._ctx is not None:
            return args, {"ctx": ctx}
        return args, {}

    def _validate_args(self, args: tuple[Any, ...]) -> None:
        positional, named = self._arguments(args, None)
        inspect.signature(self._func).bind(*positional, **named)

    def _invoke(self, args: tuple[Any, ...], ctx: Context) -> Any:
        positional, named = self._arguments(args, ctx)
        return self._func(*positional, **named)

    def _proposal_error(self, uncertain: bool) -> str:
        # A dashboard button can share the proposal's command. Its error
        # binding must not echo private arguments via an exception message.
        if uncertain:
            return "Issue indéterminée." if self.screen.french else "Outcome unknown."
        return "La commande a échoué." if self.screen.french else "Command failed."

    def _finish(self, outcome: Result, *, proposal: bool = False) -> None:
        self._ticket = None
        # A command belongs to the session, not the page that launched it.
        # Jobs.close() still cancels outstanding work at session shutdown.
        if (self.pending.owner.disposed or self.pending.owner.suspended) and not proposal:
            fr = self.screen.french
            if outcome.error is not None:
                body = ("Commande échouée : " if fr else "Command failed: ") + str(outcome.error)
            else:
                body = "Commande terminée." if fr else "Command completed."
            self.screen.notices.append({"op": "toast", "body": body, "icon": "⚠" if outcome.error else "✓"})
        if not self.pending.owner.disposed:
            self.pending.set(False)
            if outcome.error is None:
                self.error.set(None)
                self.result.set(outcome.value)
            else:
                self.error.set(self._proposal_error(outcome.uncertain) if proposal else str(outcome.error))
        if outcome.error is None:
            for query in self._targets:
                owner = query.frame.owner if isinstance(query, Warehouse) else query.owner
                if not owner.disposed:
                    query.refresh()

    def _dispatch(self, args: tuple[Any, ...], intent: str, *,
                  complete: Callable[[Outcome], None] | None = None) -> None:
        runtime = self.jobs.runtime
        if inspect.iscoroutinefunction(self._func):
            # Tickets replace immutable outcomes on the session thread. Capture
            # those references now; only copy the values the command reads.
            captured = {
                node: node._active.outcome
                for node in runtime._nodes.values()
                if isinstance(node, Query) and node._active is not None
                and node.owner.island == self.pending.owner.island
            }

            async def submit(ctx: Context, publish: Callable[[Result], None]) -> Any:
                token = command_queries.set(captured)
                try:
                    return await self._invoke(args, ctx)
                finally:
                    command_queries.reset(token)

            def receive(outcome: Result) -> None:
                # The receiver runs inside Jobs.drain's batch. The journal
                # publishes this candidate only after that batch commits.
                if complete:
                    complete("unknown" if outcome.uncertain else "failed" if outcome.error else "done")
                self._finish(outcome, proposal=complete is not None)

            with runtime.batch():
                self.pending.set(True)
                self.error.set(None)
                self._ticket = self.jobs.start(submit, receive, intent=intent, user_async=True)
            return
        returned = False
        try:
            # Synchronous state changes only become visible on success. A DB
            # transaction, including idempotency, belongs to the application.
            with runtime.batch():
                caller = acting.set(self.pending.owner)
                token = command_runtime.set(runtime)
                try:
                    value = self._invoke(args, Context(self.jobs.user, CancelToken(), intent))
                finally:
                    command_runtime.reset(token)
                    acting.reset(caller)
                if inspect.isawaitable(value):
                    if inspect.iscoroutine(value):
                        value.close()
                    raise TypeError("Declare an asynchronous command with async def.")
                returned = True
                self._finish(Result(value), proposal=complete is not None)
        except (Exception, SystemExit, asyncio.CancelledError) as exc:  # noqa: BLE001 - local command error, no replay
            uncertain = returned or isinstance(exc, (TimeoutError, ConnectionError, asyncio.CancelledError))
            if complete:
                complete("unknown" if runtime.failure or uncertain else "failed")
            if runtime.failure:
                return  # The session will replace the entire damaged screen.
            self.error.set(self._proposal_error(uncertain) if complete else f"{type(exc).__name__}: {exc}")
        else:
            if complete:
                complete("done")


@overload
def command(func: Callable[..., Any], /) -> Command: ...


@overload
def command(*, invalidates: Sequence[Target] = ()) -> Callable[[Callable[..., Any]], Command]: ...


def command(
    func: Callable[..., Any] | None = None, /, *, invalidates: Sequence[Target] = ()
) -> Command | Callable[[Callable[..., Any]], Command]:
    def decorate(fn: Callable[..., Any]) -> Command:
        return Command(fn, invalidates)

    return decorate(func) if func is not None else decorate


def button(
    label: str,
    *,
    command: Command,
    args: tuple[Any, ...] | Callable[[], tuple[Any, ...]] = (),
    disabled: bool | Signal[bool] | Callable[[], bool] = False,
    key: str | None = None,
    variant: Literal["primary", "secondary", "tertiary"] = "secondary",
    span: int | None = None,
) -> None:
    screen = current()
    if not isinstance(command, Command) or command.jobs is not screen.jobs:
        raise TypeError("button requires a @p.command declared in this session.")

    current_owner()._check_source(command.pending.owner)

    def arguments() -> tuple[Any, ...] | None:
        if command.pending() or (disabled() if callable(disabled) else disabled):
            return None
        values = args() if callable(args) else args
        if not isinstance(values, tuple):
            raise TypeError("Use args=(value,) for a single command argument.")
        return deepcopy(tuple(value() if isinstance(value, Signal) else value for value in values))

    def snapshot() -> tuple[Any, ...] | None:
        try:
            return arguments()
        except _Pending:
            # Keep the button mounted. Its argument dependencies will wake
            # this formula, and the dispatcher rejects None on the server.
            return None

    captured = Derived(snapshot)

    def render(fields: Props) -> Props:
        # Arguments are bound to this view server-side, never sent to or
        # accepted from the browser.
        fields["disabled"] = fields.pop("arguments") is None or captured._stale
        return fields

    ident = screen.element(
        "button",
        {
            "label": label,
            "command": True,
            "pending": command.pending,
            "error": command.error,
            "arguments": captured,
            "type": variant,
        },
        render=render,
        key=key,
        span=span,
        action=True,
    )

    def prepare(intent: str) -> Callable[[], None]:
        values = captured.peek() if captured.status == "ready" and not captured._stale else None
        if values is None:
            raise ValueError("This command is unavailable.")
        return lambda: command._dispatch(values, intent)

    screen.commands[ident] = prepare
