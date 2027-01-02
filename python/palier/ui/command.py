"""An intent is not a signal. Only the validated event dispatcher can invoke it."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable, Sequence
from copy import deepcopy
from typing import Any, Literal, overload

from ..diagnostics import Refusal, public_message, report, trace, with_reference
from ..reactive import Derived, Signal, State
from ..reactive.owner import acting, current_owner
from ..reactive.signal import _Pending, _same, async_command, command_runtime
from .jobs import CancelToken, Context, Result, Ticket
from .query import Query, _command_snapshot, command_queries
from .screen import Props, current
from .warehouse import Warehouse

Target = Query[Any] | Warehouse
Outcome = Literal["done", "failed", "unknown"]


class Command:
    """What @p.command returns: give it to p.button or p.form, then read its signals.

    .pending is True while an async command runs, .error holds a public message and .result
    the value returned by the last success.
    """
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

    def _failure(self, error: BaseException, uncertain: bool, proposal: str = "") -> str:
        # Shared by buttons, completion notices and chat proposals. An
        # exception message can echo private arguments: never publish it.
        report(error)
        if proposal and self.screen.chat and (failure := trace(error)):
            self.screen.chat.references[proposal] = failure.reference
        french = self.screen.french
        if isinstance(error, Refusal):
            return public_message(error)
        if uncertain:
            text = "Issue indéterminée." if french else "Outcome unknown."
        else:
            text = "La commande a échoué." if french else "Command failed."
        return with_reference(text, error, french=french)

    def _finish(self, outcome: Result, *, proposal: str = "") -> None:
        self._ticket = None
        error = None if outcome.error is None else self._failure(outcome.error, outcome.uncertain, proposal)
        # A command belongs to the session, not the page that launched it.
        # Jobs.close() still cancels outstanding work at session shutdown.
        if (self.pending.owner.disposed or self.pending.owner.suspended) and not proposal:
            body = error or ("Commande terminée." if self.screen.french else "Command completed.")
            self.screen.notices.append({"op": "toast", "body": body, "icon": "⚠" if error else "✓"})
        if not self.pending.owner.disposed:
            self.pending.set(False)
            self.error.set(error)
            if error is None:
                self.result.set(outcome.value)
        if error is None:
            for query in self._targets:
                owner = query.frame.owner if isinstance(query, Warehouse) else query.owner
                if not owner.disposed:
                    query.refresh()

    def _dispatch(self, args: tuple[Any, ...], intent: str, *,
                  complete: Callable[[Outcome], None] | None = None) -> None:
        runtime = self.jobs.runtime
        proposal = intent if complete else ""
        if inspect.iscoroutinefunction(self._func):
            captured = _command_snapshot(self.pending.owner)

            async def submit(ctx: Context, publish: Callable[[Result], None]) -> Any:
                token = command_queries.set(captured)
                async_token = async_command.set(True)
                try:
                    return await self._invoke(args, ctx)
                finally:
                    async_command.reset(async_token)
                    command_queries.reset(token)

            def receive(outcome: Result) -> None:
                # The receiver runs inside Jobs.drain's batch. The journal
                # publishes this candidate only after that batch commits.
                if complete:
                    complete("unknown" if outcome.uncertain else "failed" if outcome.error else "done")
                self._finish(outcome, proposal=proposal)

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
                self._finish(Result(value), proposal=proposal)
        except (Exception, SystemExit, asyncio.CancelledError) as exc:  # noqa: BLE001 - local command error, no replay
            uncertain = returned or isinstance(exc, (TimeoutError, ConnectionError, asyncio.CancelledError))
            if complete:
                complete("unknown" if runtime.failure or uncertain else "failed")
            message = self._failure(exc, uncertain, proposal)
            if runtime.failure:
                self.screen.fatal = exc
                return  # The session will replace the entire damaged screen.
            self.error.set(message)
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
    """Turn a function into a write that the reader triggers with p.button or p.form.

    The returned p.Command is not called directly. The function may be def or async def; a
    parameter named ctx receives the p.Context. A synchronous def command may read and write
    p.state; an async def command cannot read live signals or call .set()—pass inputs via
    button args=, read ready queries with query(), and return a value for .result.
    invalidates= refreshes those queries or SQL datasets after a success. A failed command,
    or one with an unknown outcome, is not replayed.

    Example:

        @p.command
        def save(quantity):
            return f"Saved {quantity}"

        n = p.number("Quantity", 1)
        p.button("Save", command=save, args=(n,))
        p.text(p.derived(lambda: save.result() or "Not saved"))
    """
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
    queue: bool = False,
    span: int | None = None,
) -> None:
    """Button that runs a @p.command.

    args is a tuple, or a function returning one; a signal in it is replaced by its value.
    The command receives the values the button was showing, kept on the server: the browser
    never sends them. The button is disabled while the command is pending or an argument is
    still loading. Set queue=True to let clicks wait for an in-flight input turn on slow links.
    """
    screen = current()
    if not isinstance(command, Command) or command.jobs is not screen.jobs:
        raise TypeError("button requires a @p.command declared in this session.")
    if type(queue) is not bool:
        raise TypeError("queue must be a boolean.")

    current_owner()._check_source(command.pending.owner)

    def arguments() -> tuple[Any, ...] | None:
        if command.pending() or (disabled() if callable(disabled) else disabled):
            return None
        values = args() if callable(args) else args
        if not isinstance(values, tuple):
            raise TypeError("Use args=(value,) for a single command argument.")
        return deepcopy(tuple(value() if isinstance(value, Signal) else value for value in values))

    waiting_for_inputs = False

    def snapshot() -> tuple[Any, ...] | None:
        nonlocal waiting_for_inputs
        waiting_for_inputs = False
        try:
            return arguments()
        except _Pending:
            # Keep the button mounted. Its argument dependencies will wake
            # this formula, and the dispatcher rejects None on the server.
            waiting_for_inputs = True
            return None

    captured = Derived(snapshot)
    unset = object()
    mount_id = next(screen.runtime._ids)
    binding_epoch = 0
    last_values: Any = unset

    def render(fields: Props) -> Props:
        nonlocal binding_epoch, last_values
        # Arguments are bound to this view server-side, never sent to or
        # accepted from the browser.
        raw_args = fields.pop("arguments")
        is_pending = bool(fields.get("pending"))
        is_stale = captured._stale
        fields["disabled"] = raw_args is None or is_stale
        fr = screen.locale.startswith("fr")
        if is_pending:
            fields["disabled_reason"] = "Action en cours…" if fr else "Action in progress..."
        elif is_stale:
            fields["disabled_reason"] = "En attente de données à jour…" if fr else "Waiting for fresh data..."
        elif raw_args is None and waiting_for_inputs:
            fields["disabled_reason"] = "Chargement des entrées…" if fr else "Waiting for inputs to load..."
        else:
            fields.pop("disabled_reason", None)
        if queue:
            if raw_args is not None and (last_values is unset or not _same(last_values, raw_args)):
                binding_epoch += 1
                last_values = raw_args
            fields["binding"] = f"{mount_id}:{binding_epoch}"
        return fields

    props: Props = {
        "label": label,
        "command": True,
        "pending": command.pending,
        "error": command.error,
        "arguments": captured,
        "type": variant,
    }
    if queue:
        props["queue"] = True
    ident = screen.element(
        "button",
        props,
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
