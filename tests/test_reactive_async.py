"""Public declarations under real asyncio scheduling; synchronize by events, not sleeps."""

import re
import sys
import threading
from contextlib import ExitStack
from types import SimpleNamespace

import pytest
from palier.ui.session import ReactiveSession
from palier.user import UserContext


@pytest.fixture
def gate(monkeypatch):
    namespace = SimpleNamespace(
        start=threading.Event(), stop=threading.Event(), release=threading.Event(), log=[]
    )
    monkeypatch.setitem(sys.modules, "_test_async", namespace)
    yield namespace
    namespace.release.set()


def bodies(ops):
    return [op["props"]["body"] for op in ops if op.get("kind") == "text"]


def test_latest_request_wins_even_if_driver_ignores_cancellation(mount, gate):
    app, ops = mount(
        """
        import asyncio, palier as p, _test_async as gate
        n = p.number("N", value=1, key="n")

        @p.query(inputs={"n":n})
        async def double(ctx:p.Context, n):
            if n == 1:
                gate.start.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    gate.log.append(ctx.cancel_token.is_set())
                    gate.stop.set()
                    return 999
            return n * 2

        p.text(p.derived(lambda: 1 + double.data()))
        p.text(double.loading)
    """,
        inspect=True,
    )
    assert [op.get("kind") for op in ops][-2:] == ["spinner", "text"], ops
    assert gate.start.wait(3)
    app.update(app.prepare({"k:n": 2}))
    app.settle()
    assert gate.stop.wait(3) and gate.log == [True]
    assert bodies(ops) == ["True", "5", "False"]
    assert app.stats()["execution"]["work"]["query_cancels"] == 1
    assert not app.ready and not app.pending


def test_query_failure_is_local_and_retry_feeds_dataset(mount, causes):
    app, ops = mount("""
        import palier as p, polars as pl
        ok = p.toggle("Retry", key="ok")

        @p.query(inputs=lambda: {"ok":ok()})
        async def rows(ok):
            if not ok:
                raise ValueError("unavailable")
            return pl.DataFrame({"n":[1,2,3]})

        p.metric("Sum", p.data(rows).sum("n"))
        p.text(rows.error)
    """)
    app.settle()
    assert re.fullmatch(r"This content could not be loaded\. Reference: E-[0-9A-F]{8}", bodies(ops)[-1])
    assert {str(error) for _, error in causes} == {"unavailable"}
    assert any(op.get("kind") == "error" for op in ops)
    app.update(app.prepare({"k:ok": True}))
    app.settle()
    assert bodies(ops)[-1] == "None"
    assert [op["props"]["value"] for op in ops if op.get("kind") == "metric"] == ["6"]


def test_stream_publishes_snapshots_and_detaches_on_reload(mount, gate):
    app, ops = mount("""
        import palier as p, asyncio, _test_async as g
        @p.stream
        async def updates(ctx):
            try:
                yield "first"
                await asyncio.Event().wait()
            finally:
                g.log.append(ctx.cancel_token.is_set())
                g.stop.set()
        p.text(updates)
    """)
    assert app.screen.jobs.wait(3)
    app.run()
    assert bodies(ops) == ["first"]
    app.program.path.write_text("import palier as p; p.text('new')")
    app.reload(app.program.load(app.program.path, app.program.project))
    assert gate.stop.wait(3) and gate.log == [True]
    app.settle()
    assert bodies(ops) == ["first", "new"]


def test_detach_pauses_read_and_resume_starts_fresh_ticket(mount, gate):
    app, ops = mount("""
        import palier as p, asyncio, _test_async as g
        @p.query
        async def read():
            if not g.start.is_set():
                g.start.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    g.stop.set()
            return "fresh"
        p.text(read)
    """)
    assert gate.start.wait(3)
    app.pause()
    assert gate.stop.wait(3)
    assert not app.ready and not app.pending
    app.run()
    app.settle()
    assert bodies(ops) == ["fresh"]


def test_user_singleflight_last_reader_and_isolated_cache(mount, gate):
    alice = UserContext(True, "alice", roles=("read",))
    first, _ = mount(
        """
        import asyncio, palier as p, _test_async as g
        @p.query(scope="user", ttl="10s")
        async def load(ctx):
            g.log.append(ctx.user)
            g.start.set()
            await asyncio.to_thread(g.release.wait, 5)
            return [ctx.user.id, *ctx.user.roles]
        p.text(load)
    """,
        user=alice,
    )
    assert gate.start.wait(3)

    with ExitStack() as cleanup:

        def other(user):
            ops = []
            app = ReactiveSession(first.program, ops.append, user=user)
            cleanup.callback(app.close)
            app.run()
            return app, ops

        second, ops2 = other(alice)
        assert second.screen.runtime.work.query_joins == 1
        first.close()
        gate.release.set()
        second.settle()
        assert bodies(ops2) == ["['alice', 'read']"]
        query = next(n for n in second.screen.runtime._nodes.values() if n.kind == "query")
        query.peek().append("private")
        third, ops3 = other(alice)
        assert bodies(ops3) == bodies(ops2)
        assert third.screen.runtime.work.query_hits == 1
        for user in [UserContext(True, "alice"), UserContext(True, "bob"), UserContext(), UserContext()]:
            app, ops = other(user)
            app.settle()
            assert bodies(ops) == [str([user.id])]
        assert len(gate.log) == 5


def test_stale_revalidate_and_parameter_partition(mount, gate):
    app, ops = mount("""
        import palier as p, _test_async as g
        n = p.number("N", 1, key="n")
        @p.query(inputs={"n": n}, ttl=0, stale_while_revalidate="1m")
        async def read(n):
            g.log.append(n)
            return f"{n}:{len(g.log)}"
        p.text(read)
        p.text(read.stale)
    """)
    app.settle()
    app.update(app.prepare({"k:n": 2}))
    assert ops[-1]["kind"] == "spinner"
    app.settle()
    app.update(app.prepare({"k:n": 1}))
    assert bodies(ops)[-1] == "True"
    assert next(o for o in reversed(ops) if o.get("props", {}).get("body") == "1:1")["props"]["_stale"]
    assert not any(op.get("kind") == "spinner" for op in ops[-2:])
    app.settle()
    assert bodies(ops)[-2:] == ["1:3", "False"]
    assert gate.log == [1, 2, 1]


def test_async_command_binds_displayed_args_rejects_replay_and_invalidates_only_target(mount, gate):
    app, ops = mount(
        """
        import asyncio, palier as p, _test_async as g
        n = p.number("N", value=5, key="n")

        @p.query(ttl="1h")
        async def account():
            return len(g.log)

        @p.query
        async def unrelated():
            return "sibling"

        @p.command(invalidates=[account])
        async def save(amount, ctx:p.Context):
            g.log.append((ctx.intent_id, amount, ctx.user.id))
            g.start.set()
            await asyncio.to_thread(g.release.wait, 5)
            return "done"

        p.button("Save", command=save, args=lambda:(n(),), disabled=lambda:n()<1, key="save")
        p.text(account)
        p.text(save.result)
        p.text(unrelated)
    """,
        user=UserContext(True, "customer"),
    )
    app.settle()
    assert "0" in bodies(ops)
    for payload in [{"k:save": 1}, {"k:save": True, "k:n": 9}, {"k:save": {"amount": 10}}]:
        with pytest.raises(ValueError):
            app.prepare(payload, intent="A")
    app.update(app.prepare({"k:save": True}, intent="A"))
    assert gate.start.wait(3)
    button = ops[-1]["props"]
    assert button["disabled"] and button["pending"] and "arguments" not in button
    with pytest.raises(ValueError):
        app.prepare({"k:save": True}, intent="B")
    app.update(app.prepare({"k:n": 7}))
    gate.release.set()
    app.settle()
    with pytest.raises(ValueError):
        app.prepare({"k:save": True}, intent="A")
    assert gate.log == [("A", 5, "customer")]
    assert "done" in bodies(ops) and bodies(ops)[-1] == "1"
    assert app.screen.runtime.work.async_starts == 4
    app.update(app.prepare({"k:n": 0}))
    with pytest.raises(ValueError):
        app.prepare({"k:save": True}, intent="C")


def test_sync_command_batches_and_rolls_back_state_on_failure(mount, causes):
    app, ops = mount("""
        import palier as p
        a, b = p.state(1), p.state(2)
        @p.command
        def change(ctx, fail):
            a.set(3)
            if fail:
                raise ValueError("conflict")
            b.set(4)
        p.button("Fail", command=change, args=(True,), key="fail")
        p.button("Commit", command=change, args=(False,), key="ok")
        p.text(p.derived(lambda: (a(),b())))
    """)
    app.update(app.prepare({"k:fail": True}, intent="A"))
    assert bodies(ops) == ["(1, 2)"]
    assert re.fullmatch(r"Command failed\. Reference: E-[0-9A-F]{8}", ops[-1]["props"]["error"])
    assert str(causes[-1][1]) == "conflict"
    app.update(app.prepare({"k:ok": True}, intent="B"))
    assert bodies(ops) == ["(1, 2)", "(3, 4)"]


def test_failed_async_command_preserves_query_and_clears_pending(mount, causes):
    app, ops = mount("""
        import palier as p
        @p.query
        async def count(): return 1
        @p.command(invalidates=[count])
        async def bad(): raise ValueError("conflict")
        p.button("Submit", command=bad, key="bad")
        p.text(count)
    """)
    app.settle()
    app.update(app.prepare({"k:bad": True}, intent="intent"))
    app.settle()
    assert not ops[-1]["props"]["pending"] and not ops[-1]["props"]["disabled"]
    assert re.fullmatch(r"Command failed\. Reference: E-[0-9A-F]{8}", ops[-1]["props"]["error"])
    assert str(causes[-1][1]) == "conflict"
    assert app.screen.runtime.work.async_starts == 2


def test_concurrent_sessions_share_work_by_principal_not_across_users(mount, gate):
    from concurrent.futures import ThreadPoolExecutor

    first, _ = mount(
        """
        import asyncio, palier as p, _test_async as g
        @p.query(scope="user", ttl="1m")
        async def read(ctx):
            g.log.append(ctx.user.id)
            g.start.set()
            await asyncio.to_thread(g.release.wait, 10)
            return ctx.user.id
        p.text(read)
    """,
        user=UserContext(True, "0"),
    )
    assert gate.start.wait(3)
    barrier = threading.Barrier(12, action=gate.release.set, timeout=5)

    def visit(i):
        ops = []
        user = UserContext(True, str(i % 4))
        app = ReactiveSession(first.program, ops.append, user=user)
        try:
            app.run()
            barrier.wait()
            app.settle()
            assert bodies(ops) == [user.id]
            return app.screen.runtime.work.query_joins
        finally:
            app.close()

    with ThreadPoolExecutor(max_workers=12) as pool:
        joins = sum(pool.map(visit, range(12)))
    first.settle()
    assert sorted(gate.log) == ["0", "1", "2", "3"]
    assert joins == 9


def test_equal_revalidation_clears_stale_state_and_unblocks_command(mount):
    app, ops = mount("""
        import palier as p
        n = p.number("N",1,key="n")
        @p.query(inputs={"n":n}, stale_while_revalidate=60)
        async def read(n): return n
        @p.command
        def submit(n): return n
        p.metric("Result",p.derived(lambda: read() * 2))
        p.button("Submit",command=submit,args=(read,),key="submit")
    """)
    app.settle()
    app.update(app.prepare({"k:n": 2}))
    app.settle()
    ops.clear()
    app.update(app.prepare({"k:n": 1}))
    assert next(op for op in ops if op.get("kind") == "metric")["props"]["_stale"]
    with pytest.raises(ValueError):
        app.prepare({"k:submit": True}, intent="stale")
    ops.clear()
    app.settle()
    metric = next(op for op in ops if op.get("kind") == "metric")["props"]
    assert metric["value"] == "2" and not metric.get("_stale")
    assert not next(op for op in ops if op.get("kind") == "button")["props"]["disabled"]


@pytest.mark.parametrize("scope", ["global", "user"])
def test_query_identity_is_independent_of_mount_order_and_kwarg_order(mount, gate, scope):
    gate.extra = False
    user = UserContext(True, "a")
    app, _ = mount(
        f"""
        import asyncio, palier as p, _test_async as g
        if g.extra:
            p.toggle("Admin")
        args = dict(y=2, x=1) if g.extra else dict(x=1,y=2)
        @p.query(scope={scope!r}, ttl="1m", inputs=args)
        async def total(x,y):
            g.log.append(x+y)
            g.start.set()
            await asyncio.to_thread(g.release.wait, 5)
            return x+y
        p.text(total)
    """,
        user=user,
    )
    assert gate.start.wait(3)
    with ExitStack() as cleanup:
        gate.extra = True

        def second():
            ops = []
            session = ReactiveSession(app.program, ops.append, user=user)
            cleanup.callback(session.close)
            session.run()
            return session, ops

        peer, ops = second()
        assert peer.screen.runtime.work.query_joins == 1
        gate.release.set()
        peer.settle()
        app.settle()
        assert bodies(ops) == ["3"]
        hit, out = second()
        assert bodies(out) == ["3"] and gate.log == [3]
        assert hit.screen.runtime.work.query_hits == 1


def test_one_loop_per_worker_and_only_one_charge_per_flight(mount, gate):
    app, _ = mount("""
        import asyncio, palier as p, _test_async as g
        @p.query(scope="global")
        async def costly(ctx):
            g.start.set()
            await asyncio.to_thread(g.release.wait, 5)
            ctx._cost.update(bytes_processed=15000,bytes_billed=20000)
            return 42
        @p.query
        async def local():
            g.log.append(asyncio.get_running_loop())
            return 1
        p.text(costly)
        p.text(local)
    """)
    assert gate.start.wait(3)
    with ExitStack() as cleanup:
        sessions = [app]
        for _ in range(9):
            peer = ReactiveSession(app.program, lambda _: None)
            cleanup.callback(peer.close)
            peer.run()
            sessions.append(peer)
        gate.release.set()
        for peer in sessions:
            peer.settle()
        assert len(gate.log) == 10 and len(set(gate.log)) == 1
        assert sum(peer.screen.runtime.work.bytes_processed for peer in sessions) == 15000
        assert sum(peer.screen.runtime.work.bytes_billed for peer in sessions) == 20000


def test_button_waits_in_place_and_rejects_pending_arguments(mount, gate):
    app, ops = mount("""
        import asyncio, palier as p, _test_async as g
        shop=p.select("Workshop",["SQL","Python"],key="shop")
        @p.query(inputs={"shop":shop})
        async def seats(shop):
            await asyncio.to_thread(g.release.wait,5)
            return 10
        @p.command
        def reserve(shop,count): return shop
        p.button("Reserve",command=reserve,disabled=lambda:seats()==0,
                 args=(shop,seats),key="reserve",span=3)
    """)
    for value in (None, "Python"):
        if value:
            gate.release.clear()
            app.update(app.prepare({"k:shop": value}))
        b = ops[-1]
        assert b["kind"] == "button" and b["widget"] and b["props"]["disabled"]
        assert b["props"]["span"] == 3
        with pytest.raises(ValueError):
            app.prepare({"k:reserve": True}, intent="reserve")
        gate.release.set()
        app.settle()
        assert ops[-1]["kind"] == "button" and not ops[-1]["props"]["disabled"]


def test_shared_query_factory_does_not_confuse_different_defaults_or_closures(mount):
    app, ops = mount("""
        import palier as p
        def factory(name):
            @p.query(scope="global",ttl=60)
            async def read(): return name
            p.text(read)
        for label in ("one","two"):
            factory(label)
            @p.query(scope="global",ttl=60)
            async def default(label=label): return "default "+label
            p.text(default)
    """)
    app.settle()
    assert sorted(bodies(ops)) == ["default one", "default two", "one", "two"]
    assert app.screen.runtime.work.async_starts == 4
