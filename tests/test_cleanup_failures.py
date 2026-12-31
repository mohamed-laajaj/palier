"""Resilient cleanup and completion delivery on close, fatal replacement and drain (PAL-098)."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from palier.ui.jobs import Result, Ticket
from palier.ui.session import Program


@pytest.mark.parametrize("fail_at", [None, "chat", "runtime", "resource-A", "resource-B", "jobs"])
def test_screen_close_runs_each_step_once_and_releases_leases(mount, monkeypatch, fail_at):
    app, _ = mount('import palier as p\np.chat(key="chat")\np.input("Note", key="note")')
    screen = app.screen
    worker = app.program.broker.worker
    order = ["chat", "runtime", "resource-A", "resource-B", "jobs"]
    calls: list[str] = []

    def instrument(name: str, target: object, method: str) -> None:
        original = getattr(target, method)

        def step() -> None:
            calls.append(name)
            if name == fail_at:
                raise RuntimeError("step " + name)
            original()

        monkeypatch.setattr(target, method, step)

    instrument("chat", screen.chat, "close")
    instrument("runtime", screen.runtime, "close")
    for name in order[2:4]:
        handle = SimpleNamespace(retire=lambda: None)
        screen.results[name] = handle
        instrument(name, handle, "retire")
    instrument("jobs", screen.jobs, "close")

    first = None
    try:
        app.close()
    except RuntimeError as exc:
        first = str(exc)

    assert first == ("step " + fail_at if fail_at else None)
    assert calls == order
    assert not screen.controls and not screen.results
    assert worker._leases == 0

    # A second close must never double-close or drive worker leases negative.
    app.close()
    screen.close()
    assert calls == order and worker._leases == 0


def test_multiple_cleanup_failures_surface_first_and_report_secondary(mount, causes, monkeypatch):
    app, _ = mount('import palier as p\np.chat(key="chat")\np.text("ok")')
    screen = app.screen
    order: list[str] = []

    def fail_chat() -> None:
        order.append("chat")
        raise RuntimeError("first-private-chat")

    def fail_jobs() -> None:
        order.append("jobs")
        raise ValueError("second-private-jobs")

    monkeypatch.setattr(screen.chat, "close", fail_chat)
    monkeypatch.setattr(screen.jobs, "close", fail_jobs)
    with pytest.raises(RuntimeError, match="first-private-chat"):
        app.close()

    assert order == ["chat", "jobs"]
    assert app.program.broker.worker._leases == 0
    assert any(isinstance(exc, ValueError) and "second-private-jobs" in str(exc) for _, exc in causes)


@pytest.mark.parametrize("fault", [False, True])
def test_fatal_abort_with_failing_deferred_cleanup_preserves_incident_and_retires_spool(
    mount, causes, monkeypatch, fault
):
    pytest.importorskip("duckdb")
    pytest.importorskip("polars")
    spy = SimpleNamespace(gate=threading.Event(), calls=[])

    def cleanup() -> None:
        spy.calls.append("cancel")
        if fault:
            raise RuntimeError("private-adapter-cleanup-7712")

    spy.cleanup = cleanup
    monkeypatch.setitem(sys.modules, "_cleanup_spy", spy)
    app, ops = mount("""
        import asyncio, palier as p, _cleanup_spy as spy
        from palier.reactive import Deferred
        @p.query
        async def delivered():
            await asyncio.to_thread(spy.gate.wait, 6)
            return 17
        @p.derived
        def total():
            if delivered() == 17:
                raise SystemExit("private-first-cause-9911")
            return 0
        p.text(total)
        p.input("Before", key="before")
        d = p.sql.query(p.sql.duckdb(database=":memory:"), "SELECT 1 AS id UNION ALL SELECT 2 AS id")
        p.table(d, row_key="id", remote=True, key="result")
        deferred = Deferred()
        deferred.start(cancel=spy.cleanup)
    """)
    old_screen = app.screen
    worker = app.program.broker.worker
    try:
        deadline = time.monotonic() + 4
        while not old_screen.results and time.monotonic() < deadline:
            old_screen.jobs.wait(2)
            app.run()
        (handle,) = old_screen.results.values()
        spool_path = handle.base.path
        assert not handle.expired and spool_path.is_file()

        ops.clear()
        causes.clear()
        spy.gate.set()
        app.settle()

        public = [op["props"]["body"] for op in ops if op.get("kind") == "error"]
        assert any("Reference: E-" in body for body in public)
        assert "private-first-cause-9911" not in repr(ops)
        assert "private-adapter-cleanup-7712" not in repr(ops)
        assert app.screen is not old_screen
        assert "k:before" not in app.screen.controls
        assert any(op.get("op") == "del" and op.get("id") == "k:before" for op in ops)
        assert handle.expired and spy.calls == ["cancel"]
        assert any(isinstance(exc, SystemExit) for _, exc in causes)
        if fault:
            assert any(
                isinstance(exc, RuntimeError) and "private-adapter-cleanup-7712" in str(exc)
                for _, exc in causes
            )
        app.close()
        deadline = time.monotonic() + 3
        while spool_path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not spool_path.exists() and worker._leases == 0
    finally:
        spy.gate.set()


def test_failed_mount_and_reload_cleanup_preserve_initial_error_and_allow_recovery(mount, causes, monkeypatch):
    def bad_cancel() -> None:
        raise RuntimeError("private-mount-cleanup")

    monkeypatch.setitem(sys.modules, "_mount_cleanup", SimpleNamespace(cancel=bad_cancel))
    app, ops = mount("""
        import palier as p, _mount_cleanup as hook
        from palier.reactive import Deferred
        d = Deferred()
        d.start(cancel=hook.cancel)
        raise ValueError("private-mount-root")
    """)
    assert any(op.get("kind") == "error" and "Reference: E-" in op["props"]["body"] for op in ops)
    assert "private-mount" not in repr(ops)
    assert any(isinstance(exc, ValueError) and "private-mount-root" in str(exc) for _, exc in causes)
    assert any(isinstance(exc, RuntimeError) and "private-mount-cleanup" in str(exc) for _, exc in causes)

    # Reload must still mount the repaired app even if closing the old screen fails.
    def bad_close() -> None:
        raise RuntimeError("private-reload-cleanup")

    monkeypatch.setattr(app.screen.runtime, "close", bad_close)
    ops.clear()
    causes.clear()
    app.program.path.write_text('import palier as p\np.text("Recovered")\n', encoding="utf-8")
    app.reload(Program.load(app.program.path))
    assert any(op.get("kind") == "text" and op["props"]["body"] == "Recovered" for op in ops)
    assert any(isinstance(exc, RuntimeError) and "private-reload-cleanup" in str(exc) for _, exc in causes)


@pytest.mark.parametrize("bad_index", [None, 0, 1, 2])
def test_failed_receiver_in_drain_delivers_remaining_notifications_without_replaying(mount, bad_index):
    app, ops = mount("""
        import palier as p
        out = p.input("Out", "init", key="out")
        p.text(out)
    """)
    out_state = app.screen.controls["k:out"].state
    jobs = app.screen.jobs
    calls: list[tuple[int, int]] = []

    def handler(index: int):
        def receive(result: Result) -> None:
            calls.append((index, result.value))
            if index == bad_index:
                raise RuntimeError(f"receiver {index}")
            if index == 2:
                out_state.set(f"delivered-{result.value}")

        return receive

    for index in range(3):
        ticket = Ticket(jobs, handler(index))
        jobs.active.add(ticket)
        jobs.readers[ticket] = lambda: None
        jobs.post(ticket, Result(index * 10))

    ops.clear()
    first = None
    try:
        app.drain()
    except RuntimeError as exc:
        first = str(exc)

    app.drain()
    assert first == (f"receiver {bad_index}" if bad_index is not None else None)
    assert calls == [(0, 0), (1, 10), (2, 20)]
    assert not jobs.active and not app.pending
    if bad_index != 2:
        assert any(op.get("kind") == "text" and op["props"]["body"] == "delivered-20" for op in ops)


def test_cancellation_in_receiver_is_never_silenced(mount, causes):
    app, ops = mount('import palier as p\np.text("Open")')
    jobs = app.screen.jobs

    def cancelled(_: Result) -> None:
        raise asyncio.CancelledError("stop")

    ticket = Ticket(jobs, cancelled)
    jobs.active.add(ticket)
    jobs.post(ticket, Result(1))
    with pytest.raises(asyncio.CancelledError):
        jobs.drain()

    # Through session.drain(), a non-Exception BaseException triggers fatal replacement and reporting.
    old_screen = app.screen
    ticket2 = Ticket(jobs, cancelled)
    jobs.active.add(ticket2)
    jobs.post(ticket2, Result(2))
    ops.clear()
    causes.clear()
    app.drain()
    assert app.screen is not old_screen
    assert isinstance(old_screen.fatal, asyncio.CancelledError)
    assert any(isinstance(exc, asyncio.CancelledError) for _, exc in causes)
    assert any(op.get("kind") == "error" and "Reference: E-" in op["props"]["body"] for op in ops)


def test_cleanup_cancellation_does_not_skip_remaining_hooks(causes):
    from palier.reactive import Runtime

    runtime = Runtime()
    calls = []

    def fail(error):
        raise error

    abort = asyncio.CancelledError()
    with runtime.mount() as owner:
        owner.on_cleanup(lambda: calls.append("released"))
        owner.on_cleanup(lambda: fail(abort))
        owner.on_cleanup(lambda: fail(RuntimeError("first")))

    with pytest.raises(asyncio.CancelledError) as raised:
        runtime.close()
    runtime.close()
    assert raised.value is abort
    assert calls == ["released"]
    assert any("first" in str(cause) for cause in causes)
