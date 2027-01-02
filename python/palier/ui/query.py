"""Reactive reads with explicit argument snapshots, optional sharing and latest-wins publication."""

from __future__ import annotations

import asyncio
import inspect
import math
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import aclosing
from contextvars import ContextVar
from copy import deepcopy
from typing import Any, Literal, Protocol, TypeVar, cast, overload

from ..cache import _seconds
from ..dataset.sql import Statement, aggregate_sql
from ..diagnostics import Refusal, follow, public_message, report, trace
from ..reactive import Derived, ReactiveError, Signal, State
from ..reactive.identity import reader_key
from ..reactive.owner import Owner, current_owner
from ..reactive.signal import _caller_label, _Pending
from ..user import UserContext
from ._modules import input_key
from .jobs import Context, Result, Ticket
from .results import ResultHandle
from .screen import current

T = TypeVar("T")
Scope = Literal["session", "user", "global"]
command_queries: ContextVar[dict[Any, Result] | None] = ContextVar("palier_command_queries", default=None)
Inputs = Mapping[str, Any] | Callable[[], Mapping[str, Any]]


class QueryUnavailable(Refusal, ReactiveError):
    """Raised when a command reads a query whose value is pending, stale or failed."""

    public = "Query unavailable at command dispatch. Bind it to button args=."


def _duration(value: float | str) -> float:
    seconds = float(_seconds(value) or 0)
    if seconds < 0 or not math.isfinite(seconds):
        raise ValueError("Cache durations must be finite and non-negative.")
    return seconds


class Query(Derived[T]):
    """Like a derived signal, but starts a task when its input snapshot changes."""

    kind = "query"

    def __init__(
        self,
        func: Callable[..., Any],
        *,
        inputs: Inputs | None = None,
        scope: Scope = "session",
        ttl: float | str = 0,
        stale_while_revalidate: float | str = 0,
        stream: bool = False,
        namespace: tuple[Any, ...] | None = None,
        cache_key: str | None = None,
    ) -> None:
        if scope not in ("session", "user", "global"):
            raise ValueError("Query scope must be session, user or global.")
        if cache_key is not None and (not isinstance(cache_key, str) or not cache_key.strip()):
            raise ValueError("cache_key must be a non-empty string.")
        if stream:
            if not inspect.isasyncgenfunction(func):
                raise TypeError("@stream expects an async generator.")
            self.kind = "stream"
        elif inspect.isgeneratorfunction(func) or inspect.isasyncgenfunction(func):
            raise TypeError("Use @stream with an async generator.")
        if current_owner().island:
            raise ReactiveError("A chat block needs frozen data, not a live query.")
        screen = current()
        exporting = screen.exporting
        jobs = self._jobs = screen.jobs
        user = jobs.user
        principal: object = jobs.scope
        if scope == "user" and user.authenticated and user.id:
            principal = user
        elif scope == "global":
            principal, user = "global", UserContext()
        shared = principal is not jobs.scope
        self._scope = scope if shared else "session"
        self._driver = namespace[0] if namespace else None
        self._last_sql: str | None = None
        self._last_base_sql: str | None = None
        self._last_sql_kind: str | None = None
        fresh, stale = _duration(ttl), _duration(stale_while_revalidate)
        signature = inspect.signature(func)
        self._active: Ticket | None = None
        self._paused_in_flight = False
        self._epoch = State(0)
        pulse = State(0)
        stream_end = State(0) if stream else None
        # A graph-local node number is not a cache identity. Conditional
        # controls and dynamic views allocate different IDs in each session.
        self._prefix: tuple[Any, ...]
        if namespace is None:
            self._prefix = (
                principal,
                "query",
                reader_key(func, cache_key=cache_key, notify=True) if shared else object(),
            )
        else:
            self._prefix = (principal, "warehouse", *namespace)

        def start() -> Ticket:
            self._stop()
            self._epoch()
            self._paused_in_flight = self.owner.suspended
            if self._paused_in_flight:
                # An explicit read may reach a retained page. Wait for resume
                # rather than returning its old ticket or starting hidden I/O.
                raise _Pending
            parameters = inputs() if callable(inputs) else inputs
            values = {k: v() if isinstance(v, Signal) else v for k, v in (parameters or {}).items()}
            if "ctx" in values:
                raise ValueError("ctx is reserved for the request context.")
            values = deepcopy(values)
            if self._driver is not None and isinstance(stmt := values.get("statement"), Statement):
                # Record only parameterized SQL text (placeholders ?, $1, @p1), never bound parameter values.
                if isinstance(terms := values.get("terms"), dict) and terms:
                    self._last_sql_kind = "aggregate"
                    self._last_base_sql = stmt.sql
                    sql_text = aggregate_sql(stmt.sql, terms)
                else:
                    self._last_sql_kind = (
                        "remote" if namespace is not None and len(namespace) > 1 and namespace[1] == "result" else "query"
                    )
                    self._last_base_sql = stmt.sql
                    sql_text = stmt.sql
                self._last_sql = sql_text if len(sql_text) <= 600 else sql_text[:599] + "…"
            key: tuple[Any, ...] = ()
            if shared or fresh or stale or namespace is not None:
                # The key includes types as well as values. It is never unpickled.
                reader = getattr(func, "__qualname__", "query") if shared else ""
                key = (*self._prefix, *input_key(values, shared=reader))

            last_frame: Result | None = None
            delivered: Result | None = None

            async def compute(ctx: Context, publish: Callable[[Result], None]) -> Any:
                if "ctx" in signature.parameters:
                    values["ctx"] = ctx
                if not stream:
                    if inspect.iscoroutinefunction(func):
                        return await func(**values)
                    result = await jobs.broker.worker.sync_read(func, values, ctx)
                    return await result if inspect.isawaitable(result) else result
                if exporting:
                    # A stream may never end. Freeze its first complete frame
                    # and close the generator before resolving dependent reads.
                    async with aclosing(func(**values)) as frames:
                        return deepcopy(await anext(frames, None))
                nonlocal last_frame
                last = None
                async for item in func(**values):
                    ctx.cancel_token.raise_if_cancelled()
                    last = deepcopy(item)
                    last_frame = Result(last, done=False)
                    publish(last_frame)
                    await asyncio.sleep(0)  # A producer may yield without ever awaiting I/O.
                return last

            def receive(result: Result) -> None:
                nonlocal delivered
                if stream_end is not None:
                    if result.done:
                        # The final mailbox write may replace a queued frame,
                        # or follow its delivery. Only the latter is status-only.
                        stream_end.set(stream_end.version + 1)
                        if result.error is None and last_frame is not None and delivered is last_frame:
                            return
                    else:
                        delivered = result
                pulse.set(pulse.version + 1)

            ticket = jobs.start(
                compute, receive, key=key, user=user, ttl=fresh, swr=stale, shared=shared,
                user_async=namespace is None and (stream or inspect.iscoroutinefunction(func)),
            )
            if ticket.flight:
                jobs.readers[ticket] = self._restart
            self._active = ticket
            return ticket

        self._request = Derived(start)
        self._request.kind = "request"

        def snapshot() -> Result:
            current_request = self._request()
            pulse()
            return current_request.outcome

        status = Derived(snapshot)
        status.kind = "response"

        def read() -> T:
            result = status()
            if result.pending:
                raise _Pending
            if result.error:
                raise result.error
            return cast(T, result.value)

        super().__init__(read)
        if namespace is None:
            self._label, self._location = _caller_label(func)
        self.owner.on_cleanup(self._stop)
        self.owner.on_suspend(self._suspend)
        self.owner.on_resume(self._resume)
        def loading() -> bool:
            if stream_end is not None:
                stream_end()
                return not self._request().outcome.done
            return not status().done

        self.loading = Derived(loading)
        self.stale = Derived(lambda: status().stale)

        def failure() -> str | None:
            error = status().error
            if error is None:
                return None
            report(error)
            return public_message(error, french=screen.french)

        self.error = Derived(failure)

    def __call__(self) -> T:
        snapshot = command_queries.get()
        if snapshot is None:
            return super().__call__()
        # Async commands cannot touch the live graph from the worker loop.
        result = snapshot.get(self)
        if result is None or result.pending or result.stale:
            raise QueryUnavailable
        if result.error:
            raise follow(ReactiveError(str(result.error)), trace(result.error), result.error)
        return cast(T, deepcopy(result.value))

    def data(self) -> T:
        return self()

    def _diagnostics(self) -> dict[str, Any]:
        ticket = self._active
        out: dict[str, Any] = {
            "scope": self._scope,
            "driver": self._driver,
            "cache": ticket.cache if ticket else "idle",
            "wait_ns": ticket.elapsed_ns if ticket else None,
            "stale": bool(ticket and ticket.outcome.stale),
        }
        if self._last_sql:
            out["sql"] = self._last_sql
        if self._last_sql_kind:
            out["sql_kind"] = self._last_sql_kind
        if ticket is not None:
            if ticket.bytes_processed:
                out["bytes_processed"] = ticket.bytes_processed
            if ticket.bytes_billed:
                out["bytes_billed"] = ticket.bytes_billed
            if ticket.outcome.done and ticket.outcome.error is None and isinstance(ticket.outcome.value, ResultHandle):
                handle = ticket.outcome.value
                out["result_backend"] = handle.backend
                if handle.fallback_reason:
                    out["fallback_reason"] = handle.fallback_reason
        return out

    def _read_stale(self) -> bool:
        return super()._read_stale() or (self._active is not None and self._active.outcome.stale)

    def _stop(self) -> None:
        ticket, self._active = self._active, None
        if ticket is not None and ticket.flight is not None:
            self._jobs.runtime.work.query_cancels += 1
            self._jobs.readers.pop(ticket, None)
            ticket.cancel()

    def _suspend(self) -> None:
        if self._active is not None and self._active.flight is not None:
            self._stop()
            self._paused_in_flight = True

    def _resume(self) -> None:
        if self._paused_in_flight and not self.owner.disposed:
            self._paused_in_flight = False
            self._epoch.set(self._epoch.version + 1)

    def invalidate_cache(self) -> None:
        self.owner._check_live()
        self.owner._check_access()
        self.owner.runtime._check_idle(allow_batch=True)
        self._jobs.broker.forget(self._prefix)

    def refresh(self) -> None:
        self.invalidate_cache()
        self._restart()

    def _restart(self) -> None:
        if not self.owner.disposed:
            # Invalidate dependents immediately; suspended sinks still do not pull.
            self._epoch.set(self._epoch.version + 1)


def _command_snapshot(owner: Owner) -> dict[Query[Any], Result]:
    """Capture immutable ticket outcomes without pulling queries or copying unused data."""
    captured = {}
    deferred: list[Derived[Any]] = []
    for node in owner.runtime._nodes.values():
        if not isinstance(node, Query) or node.owner.island != owner.island:
            continue
        # A completion can dirty the output after its last view disappears.
        # The request, not the output, tracks changes to the ticket's inputs.
        request = node._request
        if node._paused_in_flight:
            deferred.append(request)
        # A failed turn can roll back the request but leave a newer ticket active.
        elif (
            node._active is not None
            and request._value is node._active
            and not request._dirty
            and not request._stale
        ):
            captured[node] = node._active.outcome
    if not deferred:
        return captured

    # Cancelling an in-flight read on suspend need not dirty its dependents
    # until resume. Exclude only those readers, not the whole page.
    unavailable = set(deferred)
    while deferred:
        readers = deferred.pop()._users - unavailable
        unavailable.update(readers)
        deferred.extend(readers)
    return {node: result for node, result in captured.items() if node._request not in unavailable}


class _QueryDecorator(Protocol):
    @overload
    def __call__(self, func: Callable[..., Awaitable[T]], /) -> Query[T]: ...

    @overload
    def __call__(self, func: Callable[..., T], /) -> Query[T]: ...


class _StreamDecorator(Protocol):
    def __call__(self, func: Callable[..., AsyncIterator[T]], /) -> Query[T]: ...


@overload
def query(func: Callable[..., Awaitable[T]], /) -> Query[T]: ...


@overload
def query(func: Callable[..., T], /) -> Query[T]: ...


@overload
def query(
    *,
    inputs: Inputs | None = None,
    cache_key: str | None = None,
    scope: Scope = "session",
    ttl: float | str = 0,
    stale_while_revalidate: float | str = 0,
) -> _QueryDecorator: ...


def query(
    func: Callable[..., Any] | None = None,
    /,
    *,
    inputs: Inputs | None = None,
    cache_key: str | None = None,
    scope: Scope = "session",
    ttl: float | str = 0,
    stale_while_revalidate: float | str = 0,
) -> Any:
    """Run a slow or blocking read in the background; the result is a signal.

    Only the signals listed in inputs= are tracked, and they arrive as arguments: do not read
    signals inside the function. def runs on a thread, async def on the event loop. A
    parameter named ctx receives the p.Context. .loading, .stale and .error are signals, and
    .refresh() runs it again. ttl= and scope= control reuse. With scope="global", sessions
    in the same worker can share public results and ctx.user is anonymous. Invalidation
    is not broadcast to other workers.

    Example:

        n = p.number("Units", 1, min=1)

        @p.query(inputs={"n": n})
        def price(n):
            return n * 25

        p.metric("Price", price)
    """
    def decorate(fn: Callable[..., Any]) -> Query[Any]:
        return Query(
            fn,
            inputs=inputs,
            cache_key=cache_key,
            scope=scope,
            ttl=ttl,
            stale_while_revalidate=stale_while_revalidate,
        )

    return decorate(func) if func is not None else decorate


@overload
def stream(func: Callable[..., AsyncIterator[T]], /) -> Query[T]: ...


@overload
def stream(*, inputs: Inputs | None = None) -> _StreamDecorator: ...


def stream(func: Callable[..., Any] | None = None, /, *, inputs: Inputs | None = None) -> Any:
    """Like p.query for an async generator: each value it yields replaces the previous one.

    Yield complete snapshots, not increments. An HTML export keeps the first value only.

    Example:

        @p.stream
        async def progress():
            yield "Reading"
            yield "Done"

        p.text(progress)
    """
    def decorate(fn: Callable[..., Any]) -> Query[Any]:
        return Query(fn, inputs=inputs, stream=True)

    return decorate(func) if func is not None else decorate
