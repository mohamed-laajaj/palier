"""Keep-alive panels mount lazily on first visit and suspend reactivity while hidden."""

from __future__ import annotations

import sys
import textwrap
import threading
from types import SimpleNamespace

import pytest
from palier.export import export_html


def latest(ops, key):
    return next(op["props"] for op in reversed(ops) if op.get("id") == "k:" + key and op["op"] == "set")


def update(app, **values):
    app.update(app.prepare({"k:" + k: v for k, v in values.items()}))


def test_navigation_keep_alive_is_lazy_suspends_hidden_and_revisits_with_zero_work(mount, monkeypatch):
    log = SimpleNamespace(mounts=[], computes={"orders": 0, "products": 0, "returns": 0})
    monkeypatch.setitem(sys.modules, "_ka_log", log)
    app, ops = mount(
        """
        import palier as p, _ka_log as log

        zone = p.select("Zone", ["North", "South", "East"], key="zone")

        def orders():
            log.mounts.append("orders")
            local = p.toggle("Details", key="orders_local")
            def compute():
                log.computes["orders"] += 1
                return f"orders:{zone()}:{local()}"
            p.metric("Orders", p.derived(compute), key="orders_out")

        def products():
            log.mounts.append("products")
            def compute():
                log.computes["products"] += 1
                return f"products:{zone()}"
            p.metric("Products", p.derived(compute), key="products_out")

        def returns():
            log.mounts.append("returns")
            def compute():
                log.computes["returns"] += 1
                return f"returns:{zone()}"
            p.metric("Returns", p.derived(compute), key="returns_out")

        p.navigation({"Orders": orders, "Products": products, "Returns": returns}, keep_alive=True)
        """,
        inspect=True,
    )
    assert log.mounts == ["orders"]
    assert log.computes == {"orders": 1, "products": 0, "returns": 0}
    assert "k:products_out" not in app.screen.ids and "k:returns_out" not in app.screen.ids

    # Toggle local state on Orders, then visit Products for the first time.
    update(app, orders_local=True)
    assert latest(ops, "orders_out")["value"] == "orders:North:True"
    assert log.computes == {"orders": 2, "products": 0, "returns": 0}

    ops.clear()
    update(app, page=1)
    assert log.mounts == ["orders", "products"]
    assert log.computes == {"orders": 2, "products": 1, "returns": 0}
    assert not any(op["op"] == "del" for op in ops)
    assert latest(ops, "products_out")["value"] == "products:North"
    assert app.screen.is_suspended("k:orders_out") and not app.screen.is_suspended("k:products_out")
    owners = app.screen.runtime.inspect()["owners"]
    assert sum(1 for o in owners if o["suspended"]) == 1

    # Revisit Orders with unchanged filters: 0 mounts, 0 computes, 0 del, only k:page emitted.
    ops.clear()
    update(app, page=0)
    assert log.mounts == ["orders", "products"]
    assert log.computes == {"orders": 2, "products": 1, "returns": 0}
    assert [(op["op"], op["id"]) for op in ops] == [("set", "k:page")]
    assert app.screen.controls["k:orders_local"].state.peek() is True

    # Change shared filter while on Orders: ONLY visible Orders recalculates; Products stays suspended.
    ops.clear()
    update(app, zone="South")
    assert log.computes == {"orders": 3, "products": 1, "returns": 0}
    assert {op["id"] for op in ops if op["op"] == "set"} == {"k:zone", "k:orders_out"}
    assert latest(ops, "orders_out")["value"] == "orders:South:True"

    # Revisit Products after filter change: resumes, computes once in-place (no remount, no del).
    ops.clear()
    update(app, page=1)
    assert log.mounts == ["orders", "products"]
    assert log.computes == {"orders": 3, "products": 2, "returns": 0}
    assert not any(op["op"] == "del" for op in ops)
    assert {op["id"] for op in ops if op["op"] == "set"} == {"k:page", "k:products_out"}
    assert latest(ops, "products_out")["value"] == "products:South"

    # Back-and-forth without filter change stays completely free.
    for target in (0, 1, 0, 1):
        ops.clear()
        update(app, page=target)
        assert [(op["op"], op["id"]) for op in ops] == [("set", "k:page")]
    assert log.mounts == ["orders", "products"]
    assert log.computes == {"orders": 3, "products": 2, "returns": 0}


def test_tabs_keep_alive_contracts_decorators_and_parent_disposal(mount, error_detail, monkeypatch):
    for expr, message in [
        ('p.tabs(["A", "B"], keep_alive=True)', "lazy=True"),
        ('p.tabs(["A", "B"], lazy=True, keep_alive=1)', "booleans"),
        ('p.navigation({"A": lambda: None}, keep_alive="yes")', "boolean"),
    ]:
        _, ops = mount("import palier as p\n" + expr)
        assert any(op.get("kind") == "error" and message in error_detail(op) for op in ops), ops

    hits = SimpleNamespace(a=0, b=0)
    monkeypatch.setitem(sys.modules, "_ka_tabs", hits)
    app, ops = mount(
        """
        import palier as p, _ka_tabs as hits
        show = p.toggle("Show", value=True, key="show")
        x = p.slider("X", 0, 10, 1, key="x")

        @p.view
        def wrapper():
            if show():
                a, b = p.tabs(["A", "B"], lazy=True, keep_alive=True, key="tabs")
                @a
                def tab_a():
                    note = p.input("Note A", value="init", key="note_a")
                    def calc_a():
                        hits.a += 1
                        return f"A:{x()}:{note()}"
                    p.metric("Out A", p.derived(calc_a), key="out_a")
                @b
                def tab_b():
                    def calc_b():
                        hits.b += 1
                        return f"B:{x()}"
                    p.metric("Out B", p.derived(calc_b), key="out_b")
        """,
        inspect=True,
    )
    assert hits.a == 1 and hits.b == 0
    # Changing note_a and leaving tab A in the same batch suspends A without wasting a compute.
    update(app, note_a="kept", tabs=1)
    assert hits.a == 1 and hits.b == 1
    update(app, x=5)
    assert hits.a == 1 and hits.b == 2
    ops.clear()
    update(app, tabs=0)
    assert hits.a == 2 and hits.b == 2
    assert latest(ops, "out_a")["value"] == "A:5:kept"

    # Unmounting parent @p.view disposes both active and suspended kept-alive tabs cleanly.
    ops.clear()
    update(app, show=False)
    deleted = {op["id"] for op in ops if op["op"] == "del"}
    assert {"k:tabs", "k:note_a", "k:out_a", "k:out_b"} <= deleted
    assert set(app.screen.controls) == {"k:show", "k:x"}
    assert set(app.screen.ids) == {"k:show", "k:x"}
    assert len(app.screen.runtime.inspect()["owners"]) == 2  # root + empty wrapper


def test_direct_state_shared_derived_early_cutoff_and_simultaneous_batch(mount, monkeypatch):
    runs = SimpleNamespace(shared=0, pos=0)
    monkeypatch.setitem(sys.modules, "_ka_cutoff", runs)
    app, ops = mount("""
        import palier as p, _ka_cutoff as runs
        n = p.slider("N", -5, 10, 1, key="n")

        @p.derived
        def doubled():
            runs.shared += 1
            return n() * 2

        def p1():
            p.metric("P1", doubled, key="p1_double")

        def p2():
            @p.derived
            def positive():
                runs.pos += 1
                return n() > 0
            p.metric("Direct", n, key="p2_direct")
            p.metric("Shared", doubled, key="p2_shared")
            p.metric("Pos", positive, key="p2_pos")

        p.navigation({"P1": p1, "P2": p2}, keep_alive=True)
    """)
    update(app, page=1)
    assert runs.shared == 1 and runs.pos == 1
    assert latest(ops, "p2_direct")["value"] == "1"
    assert latest(ops, "p2_shared")["value"] == "2"
    assert latest(ops, "p2_pos")["value"] == "True"

    # Leave P2 and change n from 1 -> 2 in the SAME batch!
    ops.clear()
    app.update(app.prepare({"k:page": 0, "k:n": 2}))
    assert runs.shared == 2 and runs.pos == 1
    assert {op["id"] for op in ops if op["op"] == "set"} == {"k:page", "k:n", "k:p1_double"}
    assert latest(ops, "p1_double")["value"] == "4"

    # Return to P2: direct state & shared derived update without re-running `doubled`,
    # while `positive` recomputes 2 > 0 -> True and skips publishing via early cutoff!
    ops.clear()
    update(app, page=1)
    assert runs.shared == 2 and runs.pos == 2
    published = {op["id"] for op in ops if op["op"] == "set"}
    assert published == {"k:page", "k:p2_direct", "k:p2_shared"}
    assert "k:p2_pos" not in published
    assert latest(ops, "p2_direct")["value"] == "2"
    assert latest(ops, "p2_shared")["value"] == "4"

    # Now switch away and change n -> -1: `positive` actually flips True -> False on resume.
    update(app, page=0)
    update(app, n=-1)
    ops.clear()
    update(app, page=1)
    assert latest(ops, "p2_pos")["value"] == "False"


def test_nested_views_structural_reads_and_nested_keep_alive_depth(mount, monkeypatch):
    log = SimpleNamespace(nested_view=0, top_struct=0, inner_x=0, inner_y=0)
    monkeypatch.setitem(sys.modules, "_ka_nest", log)
    app, ops = mount("""
        import palier as p, _ka_nest as log
        flag = p.toggle("Flag", value=False, key="flag")
        n = p.slider("N", 0, 10, 1, key="n")

        def outer_a():
            p.metric("A", n, key="a_n")

        def outer_b():
            @p.view
            def sub():
                log.nested_view += 1
                if flag():
                    p.metric("Sub", f"on:{n()}", key="sub_on")
            x_tab, y_tab = p.tabs(["X", "Y"], lazy=True, keep_alive=True, key="inner")
            @x_tab
            def tx():
                def calc():
                    log.inner_x += 1
                    return f"x:{n()}"
                p.metric("X", p.derived(calc), key="out_x")
            @y_tab
            def ty():
                def calc():
                    log.inner_y += 1
                    return f"y:{n()}"
                p.metric("Y", p.derived(calc), key="out_y")

        def outer_c():
            # Top-level structural read directly inside a kept-alive page.
            log.top_struct += 1
            p.metric("C", f"struct:{flag()}", key="c_out")

        p.navigation({"A": outer_a, "B": outer_b, "C": outer_c}, keep_alive=True)
    """)
    # Visit B and both inner tabs X and Y, ending on X.
    update(app, page=1)
    update(app, inner=1)
    update(app, inner=0)
    assert (log.nested_view, log.inner_x, log.inner_y) == (1, 1, 1)

    # Visit C once, then go back to A.
    update(app, page=2)
    assert log.top_struct == 1 and latest(ops, "c_out")["value"] == "struct:False"
    update(app, page=0)

    # Mutate both flag and n while on A: NOTHING in B or C runs!
    update(app, flag=True, n=7)
    assert (log.nested_view, log.top_struct, log.inner_x, log.inner_y) == (1, 1, 1, 1)

    # Return to B: nested @p.view mounts, active inner tab X resumes, hidden inner tab Y stays suspended!
    ops.clear()
    update(app, page=1)
    assert (log.nested_view, log.inner_x, log.inner_y) == (2, 2, 1)
    assert latest(ops, "sub_on")["value"] == "on:7"
    assert latest(ops, "out_x")["value"] == "x:7"
    assert app.screen.is_suspended("k:out_y")

    # Now switch to inner tab Y: Y resumes and catches up to n=7.
    ops.clear()
    update(app, inner=1)
    assert log.inner_y == 2
    assert latest(ops, "out_y")["value"] == "y:7"

    # Visit C: top-level structural read changed while away -> remounts cleanly.
    ops.clear()
    update(app, page=2)
    assert log.top_struct == 2
    assert latest(ops, "c_out")["value"] == "struct:True"

    # Leave C and come back without changing flag -> does NOT remount C!
    update(app, page=0)
    ops.clear()
    update(app, page=2)
    assert log.top_struct == 2
    assert [(op["op"], op["id"]) for op in ops] == [("set", "k:page")]


def test_suspended_controls_commands_forms_bindings_and_chart_filters_are_isolated(mount, monkeypatch):
    pytest.importorskip("polars")
    pulls = SimpleNamespace(domain=0)
    monkeypatch.setitem(sys.modules, "_ka_sec", pulls)
    app, ops = mount("""
        import palier as p, _ka_sec as pulls
        data = p.data([{"r": "N", "c": "A", "v": 10}, {"r": "S", "c": "B", "v": 20}])
        region = p.select("Region", ["N", "S"], key="region")
        city = p.state("A")
        picked = p.state(p.Selection())

        def p1():
            p.select("City P1", ["A", "B"], bind=city, key="city_p1")
            p.bar(data, x="r", y="v", select="r", bind=picked, key="bar_p1")
            @p.command
            def ping():
                return "ok"
            p.button("Ping", command=ping, key="btn_p1")
            with p.form("Send", on_submit=ping, key="form_p1"):
                p.input("Msg", key="msg_p1")

        def p2():
            def opts():
                pulls.domain += 1
                return ["A"] if region() == "N" else ["B"]
            p.select("City P2", opts, bind=city, key="city_p2")
            p.metric("Total", data.where(r=picked).sum("v"), key="total_p2")

        p.navigation({"P1": p1, "P2": p2}, keep_alive=True)
    """)
    assert pulls.domain == 0
    # Visit P2 so its live select is mounted, then return to P1 (suspending P2).
    update(app, page=1)
    assert pulls.domain == 1
    # P1's chart is suspended, so P2's metric must NOT reference it in filter_sources.
    assert "filter_sources" not in latest(ops, "total_p2")

    update(app, page=0)
    # Events targeting suspended P2 controls are rejected and non-replayable.
    assert not app.replayable({"k:city_p2": "A"})
    with pytest.raises(ValueError):
        app.prepare({"k:city_p2": "A"})

    # Editing bound state `city` to "B" on P1 MUST succeed without pulling suspended P2's narrower domain!
    update(app, city_p1="B")
    assert pulls.domain == 1
    assert app.screen.controls["k:city_p1"].state.peek() == "B"

    # Switching back to P2 rejects P1 controls/commands/forms and reconciles P2's domain cleanly.
    ops.clear()
    update(app, page=1)
    assert not app.replayable({"k:city_p1": "A"})
    for payload, kw in [
        ({"k:city_p1": "A"}, {}),
        ({"k:btn_p1": True}, {"intent": "cmd-1"}),
        ({"k:form_p1": {"k:msg_p1": "hi"}}, {"intent": "form-1"}),
    ]:
        with pytest.raises(ValueError):
            app.prepare(payload, **kw)
    # Region is still "N", so P2's live select normalizes bound `city` back to "A"
    # and cuts off early because P2's widget already displayed "A".
    assert app.screen.controls["k:city_p1"].state.peek() == "A"
    assert not any(op.get("id") == "k:city_p2" for op in ops)

    # Checkpoint on suspended dirty live select must NOT pull its domain!
    update(app, page=0)
    update(app, region="S")
    before = pulls.domain
    saved = app.checkpoint()
    assert pulls.domain == before
    assert isinstance(saved, dict)

    # Returning to P2 with region="S" pulls the new domain ["B"] and updates both city and city_p2.
    ops.clear()
    update(app, page=1)
    assert pulls.domain == before + 1
    assert latest(ops, "city_p2")["options"] == ["B"]
    assert latest(ops, "city_p2")["value"] == "B"
    assert app.screen.controls["k:city_p1"].state.peek() == "B"


def test_async_query_stream_and_command_with_keep_alive(mount, monkeypatch):
    gate = SimpleNamespace(
        starts=0,
        stream_starts=0,
        stream_cancels=0,
        q_release=None,
        q_entered=threading.Event(),
        stream_restarted=threading.Event(),
        cmd_release=None,
        cmd_entered=threading.Event(),
    )
    monkeypatch.setitem(sys.modules, "_ka_async", gate)
    app, ops = mount("""
        import asyncio, palier as p, _ka_async as gate
        n = p.slider("N", 1, 5, 1, key="n")

        def p1():
            @p.query(inputs={"n": n})
            async def slow_q(n):
                gate.starts += 1
                if gate.starts == 2:
                    gate.q_release = asyncio.Event()
                    gate.q_entered.set()
                    await gate.q_release.wait()
                return n * 10

            @p.stream(inputs={"n": n})
            async def ticker(n):
                gate.stream_starts += 1
                if gate.stream_starts == 2:
                    gate.stream_restarted.set()
                try:
                    yield f"tick:{n}"
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    gate.stream_cancels += 1
                    raise

            @p.command
            async def bg_save():
                gate.cmd_release = asyncio.Event()
                gate.cmd_entered.set()
                await gate.cmd_release.wait()
                return "saved-ok"

            p.metric("Q", slow_q, key="q_out")
            p.metric("S", ticker, key="s_out")
            p.button("Save", command=bg_save, key="save")
            p.metric("Cmd", p.derived(lambda: bg_save.result() or "none"), key="cmd_out")

        def p2():
            p.text("Other page")

        p.navigation({"P1": p1, "P2": p2}, keep_alive=True)
    """)
    # Pump until first query result and first stream frame arrive on P1.
    for _ in range(10):
        if any(op.get("id") == "k:q_out" and op.get("kind") == "metric" for op in ops) and any(
            op.get("id") == "k:s_out" and op.get("kind") == "metric" for op in ops
        ):
            break
        app.screen.jobs.wait(2)
        app.run()
    assert gate.starts == 1 and gate.stream_starts == 1
    assert latest(ops, "q_out")["value"] == "10"
    assert latest(ops, "s_out")["value"] == "tick:1"

    # Dispatch async command on P1, then navigate to P2 before it finishes.
    app.update(app.prepare({"k:save": True}, intent="save-1"))
    assert gate.cmd_entered.wait(2)
    ops.clear()
    update(app, page=1)
    # Ongoing stream on P1 was cancelled/paused on suspend; finished query was NOT cancelled.
    assert not app.pending
    # Finish the background command while on P2: toast arrives and P1 state updates cleanly.
    gate.cmd_release._loop.call_soon_threadsafe(gate.cmd_release.set)
    app.settle(timeout=2)
    assert any(op.get("op") == "toast" and ("Command" in op["body"] or "Commande" in op["body"]) for op in ops)

    # Change n while on P2: slow_q MUST NOT start while P1 is suspended!
    update(app, n=2)
    assert gate.starts == 1

    # Return to P1: cmd result shows "saved-ok", slow_q starts (blocked on gate #2), stream restarts.
    ops.clear()
    update(app, page=0)
    assert latest(ops, "cmd_out")["value"] == "saved-ok"
    assert gate.q_entered.wait(2)
    assert gate.stream_restarted.wait(2)
    assert gate.starts == 2 and gate.stream_starts == 2

    # Leave P1 while slow_q #2 is still IN FLIGHT -> cancels in-flight query cleanly!
    update(app, page=1)
    assert not app.pending

    # Return to P1 -> slow_q restarts automatically (starts == 3, unblocked) and settles to 20!
    ops.clear()
    update(app, page=0)
    for _ in range(10):
        if any(op.get("id") == "k:q_out" and op.get("props", {}).get("value") == "20" for op in ops):
            break
        app.screen.jobs.wait(2)
        app.run()
    assert gate.starts == 3
    assert latest(ops, "q_out")["value"] == "20"
    app.close()


def test_plotly_keep_alive_and_html_export_stays_single_page(tmp_path, mount, monkeypatch):
    pytest.importorskip("plotly")
    builds = SimpleNamespace(a=0, b=0)
    monkeypatch.setitem(sys.modules, "_ka_plot", builds)
    source = textwrap.dedent("""
        import palier as p, _ka_plot as builds
        zone = p.select("Zone", ["North", "South"], key="zone")

        def page_a():
            def make():
                builds.a += 1
                return {"data": [{"type": "bar", "x": [zone()], "y": [10]}], "layout": {"height": 300}}
            p.plotly(p.derived(make), key="plot_a")

        def page_b():
            def make():
                builds.b += 1
                return {"data": [{"type": "bar", "x": [zone()], "y": [20]}], "layout": {"height": 350}}
            p.plotly(p.derived(make), key="plot_b")

        p.navigation({"A": page_a, "B": page_b}, keep_alive=True)
    """)
    app, ops = mount(source)
    assert (builds.a, builds.b) == (1, 0)
    assert latest(ops, "plot_a")["height"] == 300

    update(app, page=1)
    assert (builds.a, builds.b) == (1, 1)

    # Revisit A: zero plotly ops, zero rebuilds!
    ops.clear()
    update(app, page=0)
    assert (builds.a, builds.b) == (1, 1)
    assert not any(op.get("kind") == "plotly" for op in ops)

    # Filter change on A: only A rebuilds!
    ops.clear()
    update(app, zone="South")
    assert (builds.a, builds.b) == (2, 1)
    assert [op["id"] for op in ops if op.get("kind") == "plotly"] == ["k:plot_a"]

    # Export HTML with --param page=B must export ONLY page B (keep_alive disabled during export).
    export_src = textwrap.dedent("""
        import palier as p
        def page_a():
            p.plotly({"data": [{"type": "bar", "x": ["ONLY_A"], "y": [1]}]}, key="plot_a")
        def page_b():
            p.plotly({"data": [{"type": "bar", "x": ["ONLY_B"], "y": [2]}]}, key="plot_b")
        p.navigation({"A": page_a, "B": page_b}, keep_alive=True)
    """)
    doc, stats = export_html(export_src, str(tmp_path / "app.py"), strict=True, query={"page": ["B"]})
    assert not stats["warnings"]
    assert "ONLY_B" in doc and "ONLY_A" not in doc
    assert doc.count('application/json" data-plotly-figure>') == 1


def test_plotly_keep_alive_async_resume_and_parent_unmount_release_asset(mount):
    pytest.importorskip("plotly")
    app, ops = mount("""
        import asyncio
        import palier as p

        show = p.toggle("Show", True, key="show")
        zone = p.select("Zone", ["North", "South"], key="zone")

        @p.view
        def shell():
            if show():
                tab_a, tab_b = p.tabs(["A", "B"], lazy=True, keep_alive=True, key="tabs")

                @tab_a
                def page_a():
                    @p.query(inputs={"zone": zone})
                    async def load(zone):
                        await asyncio.sleep(0.01)
                        return 10 if zone == "North" else 20

                    p.plotly(
                        p.derived(lambda: {"data": [{"type": "bar", "x": [zone()], "y": [load()]}]}),
                        key="plot_a",
                    )

                @tab_b
                def page_b():
                    p.text("Page B")
    """)
    asset_ops = [op for op in ops if op["op"] == "asset"]
    assert len(asset_ops) == 1
    ref = asset_ops[0]["ref"]
    app.settle()
    assert latest(ops, "plot_a")["ref"] == ref

    # Leave A, change shared filter, return to A: transitions through spinner with asset_ref
    # and never re-transfers the Plotly asset bundle.
    ops.clear()
    update(app, tabs=1)
    update(app, zone="South")
    update(app, tabs=0)
    spinner = next(op for op in ops if op.get("id") == "k:plot_a" and op["kind"] == "spinner")
    assert spinner["props"]["asset_ref"] == ref
    app.settle()
    assert latest(ops, "plot_a")["ref"] == ref
    assert not any(op["op"] == "asset" for op in ops)

    # Unmounting parent view removes the last owner cleanly.
    ops.clear()
    update(app, show=False)
    assert any(op["op"] == "del" and op["id"] == "k:plot_a" for op in ops)
    assert not app.screen._element_assets


def test_stream_completion_is_not_an_extra_data_frame(mount, monkeypatch):
    spy = SimpleNamespace(seen=[], sent=threading.Event(), release=threading.Event())
    monkeypatch.setitem(sys.modules, "_feed", spy)
    app, frames = mount("""
        import asyncio, palier as p, _feed
        from palier.reactive import watch
        @p.stream
        async def feed():
            yield {"value": 7}
            _feed.sent.set()
            await asyncio.to_thread(_feed.release.wait, 5)
        watch(feed, _feed.seen.append)
        p.metric("Loading", feed.loading, key="loading")
    """)
    try:
        assert spy.sent.wait(4)
        app.run()
        assert spy.seen == [{"value": 7}]
        assert latest(frames, "loading")["value"] == "True"
    finally:
        spy.release.set()
    app.settle()
    assert latest(frames, "loading")["value"] == "False"
    assert spy.seen == [{"value": 7}]


@pytest.mark.parametrize("shared", [False, True])
def test_unvisited_retained_field_survives_reload_without_overwriting_newer_edit(mount, shared):
    app, frames = mount(f"""
        import palier as p
        draft = p.state("original", key="draft")
        def first():
            p.input("A", key="a"{", bind=draft" if shared else ""})
        def second():
            p.input("B", key="b", bind=draft)
        p.navigation({{"A": first, "B": second}}, keep_alive=True)
    """)
    update(app, a="old draft")
    update(app, page=1)
    app.reload(app.program)
    app.settle()
    assert ["text_input", "old draft"] in app.checkpoint().values()
    update(app, b="new draft")
    update(app, page=0)
    assert latest(frames, "a")["value"] == ("new draft" if shared else "old draft")


def test_unmatched_retained_field_warns_on_first_visit_not_before(mount):
    app, frames = mount("""
        import palier as p
        def first():
            p.input("A", key="a")
        def second():
            p.text("Other")
        p.navigation({"A": first, "B": second}, keep_alive=True)
    """)
    update(app, a="old draft")
    update(app, page=1)
    path = app.program.path
    path.write_text(path.read_text().replace('key="a"', 'key="new"'))
    frames.clear()
    app.reload(type(app.program).load(path))
    assert not any(op["op"] == "toast" for op in frames)
    update(app, page=0)
    assert latest(frames, "new")["value"] != "old draft"
    assert sum(op["op"] == "toast" for op in frames) == 1
