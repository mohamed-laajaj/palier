"""Async work is isolated from graph evaluation. Only a session runner publishes results."""

from __future__ import annotations

import asyncio
import contextvars
import datetime as dt
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, suppress
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Protocol
from weakref import WeakValueDictionary

from .._cleanup import finish_all
from ..cache import estimate_weight_bytes
from ..dataset.parquet import ParquetPool
from ..diagnostics import Cancelled, contain, original
from ..reactive import Runtime
from ..user import UserContext
from ._bigquery_usage import BigQueryUsage, JobStats
from .spool import Spool


class _ResourceLease(Protocol):
    def retain(self) -> None: ...
    def release(self) -> None: ...


def _release_resources(entries: tuple[_ResourceLease, ...]) -> None:
    for entry in entries:
        with suppress(Exception):  # A teardown hook must not strand other borrowers.
            entry.release()


CACHE_BYTES = 64 * 1024**2


class CancelToken:
    """Cooperative cancellation of a query or stream: the cancel_token of its p.Context.

    Check .cancelled, call .raise_if_cancelled(), or use .wait(seconds) between polls in a
    thread: it returns True once cancellation is requested. A blocking call is not interrupted.
    """
    def __init__(self) -> None:
        self._event = threading.Event()

    def is_set(self) -> bool:
        return self._event.is_set()

    @property
    def cancelled(self) -> bool:
        return self.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        """Interruptible wait for synchronous SDK polling and backoff."""
        return self._event.wait(timeout)

    def raise_if_cancelled(self) -> None:
        if self.is_set():
            raise asyncio.CancelledError


@dataclass(frozen=True)
class Context:
    """What a query, stream or command receives in a parameter named ctx.

    user is the session's identity (authenticated, id, email, name, roles), cancel_token a
    p.CancelToken, and intent_id identifies one command click: store it in your transaction
    to make a write idempotent. intent_id is None outside commands.
    """
    user: UserContext
    cancel_token: CancelToken
    intent_id: str | None = None
    _cost: dict[str, int] = field(default_factory=dict, repr=False)
    _bq_jobs: list[JobStats] = field(default_factory=list, repr=False)
    _unclaimed: list[Callable[[], None]] = field(default_factory=list, repr=False)
    _resources: tuple[_ResourceLease, ...] = field(default=(), repr=False, compare=False, kw_only=True)


@dataclass(frozen=True)
class Result:
    value: Any = None
    error: Exception | None = None
    pending: bool = False
    stale: bool = False
    done: bool = True
    uncertain: bool = False


Compute = Callable[[Context, Callable[[Result], None]], Awaitable[Any]]
Key = tuple[Any, ...]


class _SyncReads:
    """Never borrow the SQL/Arrow executor for application code.

    Admission happens before submitting a callable. Cancelled waiters do not
    occupy a thread; running Python retains its slot until it really exits.
    """

    def __init__(self, *, workers: int = 32, name: str = "palier-query") -> None:
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=name)
        self.per_function = workers - max(1, workers // 8)
        self.gates: WeakValueDictionary[Any, asyncio.Semaphore] = WeakValueDictionary()

    async def call(
        self, worker: WorkerLoop, handler: Callable[..., Any], invoke: Callable[[], Any], ctx: Context
    ) -> Any:
        loop = asyncio.get_running_loop()
        # Gate the declaration, not the shared adapter that calls or iterates it.
        key = getattr(handler, "__code__", type(handler))
        del handler
        gate = self.gates.setdefault(key, asyncio.Semaphore(self.per_function))
        await gate.acquire()
        try:
            ctx.cancel_token.raise_if_cancelled()
            # Last-session disconnect must not let a reconnect allocate a
            # second pool while non-cooperative calls still occupy this one.
            worker.attach(loop)
        except BaseException:
            gate.release()
            raise

        # Cancelling an asyncio waiter cannot preempt Python running in an
        # executor. Keep this lease until the underlying Future really ends.
        resources = ctx._resources
        for entry in resources:
            entry.retain()

        def release(_: Any) -> None:
            loop.call_soon_threadsafe(gate.release)
            worker.release()
            _release_resources(resources)

        try:
            future = self.executor.submit(invoke)
            del invoke
            # Chain to asyncio before releasing the worker lease so _Loop.close()
            # cannot tear down the loop's wakeup socket while _call_set_state runs.
            wrapped = asyncio.wrap_future(future)
        except BaseException:
            release(None)
            raise

        future.add_done_callback(release)
        return await wrapped


class _Loop:
    """Run driver tasks on a worker thread, never on a session's graph thread."""

    def __init__(self, name: str = "palier-async") -> None:
        self.loop = asyncio.new_event_loop()
        self.sync = _SyncReads()
        # Threads are lazy. A blocked model stream must not occupy a SQL or query slot.
        self.chat = _SyncReads(workers=8, name="palier-chat")
        self._count = 0
        self._closed = False
        threading.Thread(target=self._serve, name=name, daemon=True).start()

    def _serve(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_forever()
        finally:
            children = asyncio.all_tasks(self.loop)
            for child in children:
                child.cancel()
            if children:
                self.loop.run_until_complete(asyncio.gather(*children, return_exceptions=True))
            from ..dataset.sql import close_bigquery_pools, close_postgres_pools
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            self.loop.run_until_complete(close_postgres_pools())
            close_bigquery_pools()
            self.sync.executor.shutdown(wait=False, cancel_futures=True)
            self.chat.executor.shutdown(wait=False, cancel_futures=True)
            self.loop.close()

    def start(self, flight: _Flight, compute: Compute) -> None:
        pending: list[Compute] = [compute]
        del compute

        async def execute() -> None:
            # Several lanes can be offered an unstarted coroutine. Only the
            # first to actually run may invoke it, even for a command.
            with flight.broker.lock:
                if flight.task is not None:
                    self._count -= 1
                    self._stop_if_idle()
                    return
                flight.task = asyncio.current_task()
            run = pending.pop()
            try:
                flight.ctx.cancel_token.raise_if_cancelled()
                value = await run(flight.ctx, flight.publish)
                result = Result(value)
            except asyncio.CancelledError as exc:
                asked = flight.ctx.cancel_token.cancelled
                result = Result(error=Cancelled("Request cancelled.") if asked else contain(exc), uncertain=True)
            except GeneratorExit:
                raise
            except BaseException as exc:  # noqa: BLE001 - even a failing user task must release its flight
                result = Result(error=contain(exc), uncertain=isinstance(original(exc), (TimeoutError, ConnectionError)))
            finally:
                # Drop closure references to session-local app modules before waking the session thread.
                del run
                flight.release_resources()
            try:
                flight.finish(result)
            finally:
                self._count -= 1
                self._stop_if_idle()

        def schedule() -> None:
            self._count += 1
            self.loop.create_task(execute())

        # Never inherit a mounting owner, an active formula or an HTTP context.
        self.loop.call_soon_threadsafe(schedule, context=contextvars.Context())

    def _stop_if_idle(self) -> None:
        if self._closed and not self._count:
            self.loop.stop()

    def close(self) -> None:
        def release() -> None:
            self._closed = True
            self._stop_if_idle()

        self.loop.call_soon_threadsafe(release)


class WorkerLoop:
    """Protect driver I/O from both blocking def and non-yielding async def code."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.spool = Spool()
        self._loop: _Loop | None = None
        self._leases = 0
        self._users: list[_Loop] = []

    def attach(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        with self._lock:
            if loop is not None and (self._loop is None or self._loop.loop is not loop):
                raise asyncio.CancelledError
            self._leases += 1

    def start(self, flight: _Flight, compute: Compute, *, user_async: bool = False) -> None:
        with self._lock:
            if self._loop is None:
                self._loop = _Loop()
            driver = self._loop
            if not user_async:
                driver.start(flight, compute)
                return

        def offer(index: int) -> None:
            with self._lock:
                if self._loop is not driver or flight.task is not None or flight.ctx.cancel_token.cancelled:
                    return
                if index == len(self._users):
                    self._users.append(_Loop("palier-user-async"))
                self._users[index].start(flight, compute)
            # A normal await, even a long one, does not trigger a spill:
            # only jobs whose *first* instruction has not run can move.
            if index < 2:
                driver.loop.call_later(0.03, offer, index + 1)

        driver.loop.call_soon_threadsafe(offer, 0, context=contextvars.Context())

    async def sync_read(self, func: Callable[..., Any], values: dict[str, Any], ctx: Context) -> Any:
        driver = self._loop
        if driver is None or driver.loop is not asyncio.get_running_loop():
            raise asyncio.CancelledError
        pending: list[Any] = [func, values]

        def read() -> Any:
            fn, kwargs = pending
            pending.clear()
            try:
                return fn(**kwargs)
            except (asyncio.CancelledError, GeneratorExit):
                raise
            except BaseException as exc:
                # A Future only stores the exception object. Another read can
                # raise it again before the event loop picks up this result.
                error = contain(exc)
                if error is exc:
                    raise
                raise error from exc
            finally:
                fn = kwargs = None

        handler: Any = func
        del func, values
        return await driver.sync.call(self, handler, read, ctx)

    async def sync_chat(self, handler: Callable[..., Any], produce: Callable[[], None], ctx: Context) -> None:
        driver = self._loop
        if driver is None or driver.loop is not asyncio.get_running_loop():
            raise asyncio.CancelledError
        await driver.chat.call(self, handler, produce, ctx)

    def submit(self, func: Callable[..., Any], *args: Any) -> bool:
        with self._lock:
            if self._loop is None:
                return False
            driver = self._loop

            def schedule() -> None:
                driver._count += 1
                try:
                    task = driver.loop.create_task(func(*args))
                except BaseException:
                    driver._count -= 1
                    driver._stop_if_idle()
                    raise

                def done(_: Any) -> None:
                    driver._count -= 1
                    driver._stop_if_idle()

                task.add_done_callback(done)

            try:
                driver.loop.call_soon_threadsafe(schedule, context=contextvars.Context())
            except RuntimeError:
                return False
            return True

    def release(self) -> None:
        with self._lock:
            if self._leases <= 0:
                return
            self._leases -= 1
            if not self._leases and self._loop is not None:
                lanes = list(self._users)
                self._users.clear()
                loop, self._loop = self._loop, None
            else:
                return
        with finish_all() as step:
            for lane in lanes:
                step(lane.close)
            step(loop.close)


@dataclass
class _Entry:
    created: float
    value: Any
    size: int


class Broker:
    """One bounded cache per compiled program. A new source revision never joins an old flight."""

    def __init__(self, worker: WorkerLoop | None = None) -> None:
        self.worker = worker or WorkerLoop()
        self.parquet = ParquetPool()
        self.lock = threading.Lock()
        self.flights: dict[Key, _Flight] = {}
        self.entries: OrderedDict[Key, _Entry] = OrderedDict()
        self.cuts: OrderedDict[Key, tuple[float, dt.datetime]] = OrderedDict()
        self.size = 0

    def snapshot_time(self, key: Key, ttl: float, *, refresh: bool) -> dt.datetime:
        # Snapshot identity must be shared *before* building the SQL parameters,
        # not removed from the cache key after the fact.
        with self.lock:
            now = time.monotonic()
            cut = self.cuts.get(key)
            if refresh or cut is None or now >= cut[0]:
                cut = (now + ttl, dt.datetime.now(dt.UTC))
                self.cuts[key] = cut
            self.cuts.move_to_end(key)
            if len(self.cuts) > 256:
                self.cuts.popitem(last=False)
            return cut[1]

    def forget(self, prefix: Key) -> None:
        with self.lock:
            for key in list(self.entries):
                if key[: len(prefix)] == prefix:
                    self.size -= self.entries.pop(key).size
            for key in list(self.cuts):
                if key[: len(prefix)] == prefix:
                    del self.cuts[key]
            # Existing readers keep their own ticket, but a pre-invalidation
            # response can no longer repopulate the cache or accept new readers.
            for key in list(self.flights):
                if key[: len(prefix)] == prefix:
                    del self.flights[key]

    def _store(self, key: Key, entry: _Entry) -> None:
        if entry.size > CACHE_BYTES:
            return
        previous = self.entries.pop(key, None)
        self.size += entry.size - (previous.size if previous else 0)
        self.entries[key] = entry
        while len(self.entries) > 256 or self.size > CACHE_BYTES:
            self.size -= self.entries.popitem(last=False)[1].size


class _Flight:
    def __init__(
        self, jobs: Jobs, key: Key, user: UserContext, intent: str | None, cache: bool, shared: bool
    ):
        self.broker, self.key = jobs.broker, key
        self.resources = tuple(jobs.resources)
        for entry in self.resources:
            entry.retain()
        self.ctx = Context(user, CancelToken(), intent, _resources=self.resources)
        self.cache, self.shared = cache, shared
        self.readers: set[Ticket] = set()
        self.finished = False
        self.task: asyncio.Task[Any] | None = None

    def release_resources(self) -> None:
        if self.resources:
            with self.broker.lock:
                resources, self.resources = self.resources, ()
            _release_resources(resources)

    def take_cost(self, usage: BigQueryUsage) -> tuple[dict[str, int], int, int]:
        # A flight can fan out to several sessions. Only the first live
        # consumer charges the work, even if the initiator disconnected.
        with self.broker.lock:
            cost = self.ctx._cost.copy()
            self.ctx._cost.clear()
            bq_processed = 0
            bq_billed = 0
            for job in self.ctx._bq_jobs:
                bq_processed += job.bytes_processed or 0
                bq_billed += job.bytes_billed or 0
                usage.add(job, "load")
            self.ctx._bq_jobs.clear()
            return cost, bq_processed, bq_billed

    def detach(self, ticket: Ticket, *, delivered: bool) -> None:
        with self.broker.lock:
            if ticket not in self.readers:
                return
            self.readers.remove(ticket)
            if delivered:
                self.ctx._unclaimed.clear()  # ownership passed to the screen
            if self.readers:
                return
            if self.broker.flights.get(self.key) is self:
                del self.broker.flights[self.key]
            if not self.finished:
                self.ctx.cancel_token._event.set()
                if self.task is not None:
                    if not self.task.done():
                        self.task.get_loop().call_soon_threadsafe(self.task.cancel)
                    return
        # An unstarted user coroutine may never be offered to an idle loop.
        self.release_resources()
        self._discard()

    def _discard(self) -> None:
        # Outside the broker lock. Called by the last ticket, or by finish()
        # if everyone left while the driver was still returning its handle.
        with finish_all() as step:
            while self.ctx._unclaimed:
                step(self.ctx._unclaimed.pop())

    def publish(self, result: Result) -> None:
        # Only streams publish partial results. The mailbox keeps the latest
        # snapshot, never an unbounded queue of frames.
        with self.broker.lock:
            for ticket in self.readers:
                ticket.jobs.post(ticket, result)

    def finish(self, result: Result) -> None:
        entry = None
        if self.cache and not result.error and not self.ctx.cancel_token.is_set():
            try:
                size = estimate_weight_bytes(result.value)
                if size <= CACHE_BYTES:
                    entry = _Entry(time.monotonic(), deepcopy(result.value), size)
            except Exception:  # noqa: BLE001 - never share an unsnapshotable value
                entry = None
        with self.broker.lock:
            if self.broker.flights.get(self.key) is self:
                del self.broker.flights[self.key]
                if entry is not None:
                    self.broker._store(self.key, entry)
            self.finished = True
            readers = tuple(self.readers)
        if not readers:
            self._discard()
        for ticket in readers:
            delivered = result
            if self.shared and not result.error and len(readers) > 1:
                try:
                    delivered = Result(deepcopy(result.value))
                except Exception as exc:  # noqa: BLE001
                    refused = TypeError("A shared query must return a copyable result.")
                    refused.__cause__ = exc
                    delivered = Result(error=contain(refused))
            ticket.jobs.post(ticket, delivered)


class Ticket:
    """Identity, not equality of parameters, decides whether a completion still belongs here."""

    def __init__(self, jobs: Jobs, receive: Callable[[Result], None]) -> None:
        self.jobs, self.receive = jobs, receive
        self.started_ns = time.perf_counter_ns()
        self.elapsed_ns: int | None = None
        self.cache = "bypass"
        self.flight: _Flight | None = None
        self.outcome = Result(pending=True, done=False)
        self.bytes_processed: int = 0
        self.bytes_billed: int = 0

    def interrupt(self) -> None:
        """Signal a running job from the control reader; the runner still owns its mailbox."""
        flight = self.flight
        if flight is not None:
            flight.detach(self, delivered=False)

    def cancel(self, *, delivered: bool = False) -> None:
        flight, self.flight = self.flight, None
        try:
            if flight is not None:
                flight.detach(self, delivered=delivered)
        finally:
            with self.jobs.lock:
                self.jobs.active.discard(self)
                self.jobs.ready.pop(self, None)


class Jobs:
    def __init__(self, runtime: Runtime, user: UserContext, broker: Broker, wake: Callable[[], None]):
        self.runtime, self.user, self.broker = runtime, user, broker
        self.bigquery = BigQueryUsage(runtime.work)
        self.wake, self.scope = wake, object()
        self.broker.worker.attach()
        self._leased = True
        self._closed = False
        self.lock = threading.Condition()
        self.resources: set[_ResourceLease] = set()
        self.active: set[Ticket] = set()
        self.ready: dict[Ticket, Result] = {}
        self.paused: list[Callable[[], None]] = []
        self.readers: dict[Ticket, Callable[[], None]] = {}

    def start(
        self,
        compute: Compute,
        receive: Callable[[Result], None],
        *,
        key: Key = (),
        user: UserContext | None = None,
        ttl: float = 0,
        swr: float = 0,
        shared: bool = False,
        intent: str | None = None,
        user_async: bool = False,
    ) -> Ticket:
        ticket = Ticket(self, receive)
        key = key or (self.scope, object())
        broker, work = self.broker, self.runtime.work
        cached, launch, age = None, False, 0.0
        with broker.lock:
            entry = broker.entries.get(key)
            if entry is not None:
                age = time.monotonic() - entry.created
                if age < ttl + swr:
                    broker.entries.move_to_end(key)
                    cached = entry
                    work.query_hits += 1
            if cached is None or age >= ttl:
                flight = broker.flights.get(key)
                if flight is None:
                    flight = _Flight(self, key, user or self.user, intent, ttl + swr > 0, shared)
                    broker.flights[key] = flight
                    launch = True
                    work.async_starts += 1
                else:
                    work.query_joins += 1
                flight.readers.add(ticket)
                ticket.flight = flight
                with self.lock:
                    self.active.add(ticket)
        if cached is not None:
            ticket.cache = "hit" if ticket.flight is None else ("refresh" if launch else "stale_join")
            if ticket.flight is None:
                ticket.elapsed_ns = 0
        elif not launch:
            ticket.cache = "join"
        elif ttl or swr or shared:
            ticket.cache = "miss"
        if launch and ticket.flight is not None:
            broker.worker.start(ticket.flight, compute, user_async=user_async)
        if cached is not None:
            refreshing = ticket.flight is not None
            ticket.outcome = Result(deepcopy(cached.value), stale=refreshing, done=not refreshing)
        return ticket

    def post(self, ticket: Ticket, result: Result) -> None:
        with self.lock:
            if ticket not in self.active:
                return
            if result.done:
                ticket.elapsed_ns = time.perf_counter_ns() - ticket.started_ns
            notify = not self.ready
            self.ready[ticket] = result
            self.lock.notify()
        if notify:
            self.wake()

    def wait(self, timeout: float) -> bool:
        with self.lock:
            if not self.lock.wait_for(lambda: self.ready or not self.active, timeout):
                raise TimeoutError("Asynchronous work is still pending.")
            return bool(self.ready)

    def _release_lease(self) -> None:
        if self._leased:
            self._leased = False
            self.broker.worker.release()

    def drain(self, *, reactive: bool = True) -> None:
        with self.lock:
            ready, self.ready = self.ready, {}
        # Re-raise only after the reactive batch commits the other completions.
        with finish_all() as deliver, self.runtime.batch() if reactive else nullcontext():
            for ticket, outcome in ready.items():
                deliver(self._deliver, ticket, outcome)

    def _deliver(self, ticket: Ticket, outcome: Result) -> None:
        if outcome.done:
            self.readers.pop(ticket, None)
            try:
                if ticket.flight:
                    cost, bq_processed, bq_billed = ticket.flight.take_cost(self.bigquery)
                    ticket.bytes_processed = cost.get("bytes_processed", 0) + bq_processed
                    ticket.bytes_billed = cost.get("bytes_billed", 0) + bq_billed
                    work = self.runtime.work
                    work.bytes_processed += cost.get("bytes_processed", 0)
                    work.bytes_billed += cost.get("bytes_billed", 0)
                    work.sql_queries += cost.get("sql_queries", 0)
                    work.plans += cost.get("sql_queries", 0)
                    work.aggregate_plans += cost.get("aggregate_plans", 0)
                    work.aggregates += cost.get("aggregates", 0)
            finally:
                ticket.cancel(delivered=True)
        ticket.outcome = outcome
        ticket.receive(outcome)

    def pause(self) -> None:
        # Mutations already accepted must never be resubmitted on reconnect.
        readers = list(self.readers.items())
        self.readers.clear()
        for _, restart in readers:
            self.runtime.work.query_cancels += 1
            self.paused.append(restart)
        with finish_all() as step:
            for ticket, _ in readers:
                step(ticket.cancel)

    def resume(self) -> None:
        with self.runtime.batch():
            for restart in self.paused:
                restart()
        self.paused.clear()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with self.lock:
            active = list(self.active)
            self.active.clear()
            self.ready.clear()
        self.readers.clear()
        self.paused.clear()
        with finish_all() as step:
            for ticket in active:
                step(ticket.cancel)
            step(self.broker.forget, (self.scope,))
            step(self._release_lease)
