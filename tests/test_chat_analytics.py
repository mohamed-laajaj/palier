"""Public, deterministic analytical replies: snapshots, islands and non-model metadata."""

import importlib
import inspect
import json
from pathlib import Path

import palier as p
import pyarrow as pa
import pytest
from palier.export import export_html
from palier.reference import guide
from palier.ui._chat_run import MAX_BLOCKS, MAX_DATA, Output
from palier.ui.jobs import CancelToken, Context
from palier.user import UserContext
from test_chat_foundations import _chat, _events, _request


def _turn(*renderers):
    return p.ChatTurn("?", (), Context(UserContext(), CancelToken()), frozenset(renderers), Output(lambda: None))


def test_public_contract_and_fresh_offline_export():
    meta = json.loads(guide(machine=True))
    for kind in (p.ChatTurn, p.ChatView, p.ChatSnapshot, p.ChatBlock, p.ChatProposal):
        assert kind.__name__ in p.__all__ and kind.__name__ in meta["exports"]
    for prefix, cls, methods in [
        ("turn", p.ChatTurn, ("block", "snapshot", "source", "status", "propose")),
        ("bot", p.ChatView, ("block", "on_message")),
    ]:
        for name in methods:
            assert meta["signatures"][f"{prefix}.{name}"] == str(inspect.signature(getattr(cls, name)))
    assert not hasattr(p.ChatView, "offer")
    script = Path(__file__).resolve().parents[1] / "examples/reactive/chat_analytics.py"
    doc, _ = export_html(script.read_text(), str(script), strict=True)
    assert "Sales analysis" in doc and "pal-chat" in doc
    assert "Order register" not in doc and "Acacia" not in doc


@pytest.mark.parametrize("method", ["bar", "line", "area"])
def test_linked_charts_tables_tabs_and_nested_views_are_local_to_each_answer(mount, method):
    app, ops = mount(f"""
        import pyarrow as pa
        import palier as p
        factor = p.number("Factor", 2, key="factor")
        bot = p.chat(key="assistant")
        @bot.block
        def report(rows: p.ChatSnapshot, tag):
            d = p.data(rows)
            with p.analysis():
                graph = p.{method}(d, x="day", y="total", select="day", key="x", zoom_group="days")
                subset = graph.filtered
                with p.metrics():
                    p.metric("CA", subset.sum("total"))
                    p.metric("Orders", subset.count())
            left, right = p.tabs(["Rows", "Details"], key="tabs")
            with left:
                table = p.table(subset, row_key="id", key="orders", remember_columns="dashboard")
                p.download("Export", data=table.filtered)
            with right:
                with p.grid(2):
                    @p.view
                    def panel():
                        p.text(tag + ":" + repr(graph.selection().keys))
        @bot.on_message(capture={{"factor":factor}})
        def reply(turn, factor):
            data = pa.table({{"day":[1,2,1], "total":[factor,17,5], "id":[201,202,203]}})
            yield "Before"
            yield turn.block(report, rows=turn.snapshot(data), tag=turn.text, summary="Two days")
            yield "After"
            turn.source("Journal", detail="Not in model")
    """)
    before = app.checkpoint()
    ops.clear()
    for text in ("One", "Two"):
        _request(app, text=text)
    assert not [o for o in ops if o.get("kind") == "error"]
    assert all(o["status"] == "done" for o in _events(ops) if o["op"] == "chat_end")
    a, b = [o for o in ops if o.get("kind") == "chart"]
    assert a["props"]["zoom_group"] != b["props"]["zoom_group"]
    assert a["id"] != b["id"] and a["id"].endswith(":k:x")
    tables = [o for o in ops if o.get("kind") == "dataframe"]
    assert [o["props"]["rows"] for o in tables] == [3, 3]
    assert not any("remember_columns" in o["props"] for o in tables)
    assert [o["props"]["table_id"] for o in ops if o.get("kind") == "table_download"] == [o["id"] for o in tables]
    ops.clear()
    entry = {"data_version": a["props"]["data_version"], "selection": {"rows": [0]}}
    app.update(app.prepare({a["id"]: entry}))
    assert [o["props"]["rows"] for o in ops if o.get("kind") == "dataframe"] == [2]
    assert [o["props"]["value"] for o in ops if o.get("kind") == "metric"] == ["7", "2"]
    assert [o["props"]["body"] for o in ops if o.get("kind") == "text"] == ["One:(1,)"]
    assert all(o["id"].startswith(a["id"].split(":k:")[0]) for o in ops if o["op"] == "set")
    assert app.checkpoint() == before
    ops.clear()
    app.update(app.prepare({"k:factor": 8}))
    assert not any(o.get("id", "").startswith("b:") for o in ops)
    assert _chat(app).messages()[-1] == {
        "role": "assistant", "status": "done", "content": "BeforeAfter", "summaries": ("Two days",),
    }


def test_status_coalesces_but_sources_survive_drains_and_never_enter_messages(mount):
    turn = _turn()
    for i in range(1000):
        turn.status(str(i))
    assert turn._output.take() == ("999", [])
    for _ in range(8):
        turn.source("é" * 128, detail="à" * 512, url="http://[::1]:8000/path%20x")
        message, items = turn._output.take()
        assert message is None and len(items) == 1
    with pytest.raises(ValueError, match="Too many"):
        turn.source("ninth")
    turn._output.stop()
    turn.status("late")
    turn.source("late")
    assert turn._output.take() == (None, [])

    app, ops = mount("""
        import palier as p
        bot = p.chat(key="assistant")
        @bot.on_message
        async def answer(turn):
            if len(turn.messages) > 1:
                assert turn.messages[-2] == {"role":"assistant", "status":"done", "content":"AB"}
            turn.status("Running…")
            yield "A"
            turn.source("Sales", detail="June", url="https://example.org/q?x=3#t")
            turn.source("Local file")
            yield "B"
    """)
    before = app.screen.runtime.revision, app.checkpoint()
    ops.clear()
    for _ in range(2):
        _request(app, text="Question")
    assert all(o["op"] == "chat" for o in ops)
    assert (app.screen.runtime.revision, app.checkpoint()) == before
    events = _events(ops)
    assert [e["message"] for e in events if e["op"] == "chat_status"] == ["Running…"] * 2
    assert [e["label"] for e in events if e["op"] == "chat_source"] == ["Sales", "Local file"] * 2
    assert [e["status"] for e in events if e["op"] == "chat_end"] == ["done", "done"]


@pytest.mark.parametrize("url", [
    "", "/reports", "//host", "javascript:void(0)", "data:image/png;base64,AA", "https:", "https:///x",
    "https://a@b", "https://user:pw@example.org", "https://example.org/ a", "http://host:99999",
    "https://host:0", "https://host/%", "http://a\\b", "https://a/<img>", "http://a/" + "a" * 2040,
])
def test_invalid_citation_is_rejected_before_publication(url):
    turn = _turn()
    with pytest.raises(ValueError):
        turn.source("Bad", url=url)
    assert turn._output.take() == (None, [])


def test_plain_metadata_and_argument_limits_are_in_utf8_bytes():
    turn = _turn()
    for value in (None, [], "", "  ", "a\nb", "a\x00", "é" * 257):
        with pytest.raises(ValueError):
            turn.status(value)
        with pytest.raises(ValueError):
            turn.source(value)
    with pytest.raises(ValueError):
        turn.source("ok", detail="é" * 513)
    with pytest.raises(ValueError):
        turn.source("é" * 129)
    turn.status("é" * 256)
    assert turn._output.take() == ("é" * 256, [])


def test_snapshot_is_a_copy_even_for_mutable_arrow_buffers_and_typed_arguments():
    values = bytearray([7, 9])
    data = pa.Array.from_buffers(pa.uint8(), 2, [None, pa.py_buffer(values)])
    batch = pa.record_batch({"v": data})
    rendered = []

    def show(rows, filters):
        rendered.append((rows._table("slot").to_pydict(), filters))

    turn = _turn(show)
    snap = turn.snapshot(batch)
    values[0] = 77
    filters = {"items": ["a"]}
    block = turn.block(show, filters=filters, rows=snap)
    filters["items"].clear()
    assert isinstance(block, p.ChatBlock) and isinstance(snap, p.ChatSnapshot)
    block._mount("slot")
    assert rendered == [({"v": [7, 9]}, {"items": ["a"]})]
    with pytest.raises(ValueError, match="explicitly"):
        snap._table("other")
    with pytest.raises(ValueError, match="original turn"):
        _turn(show).block(show, filters={}, rows=snap)
    with pytest.raises(ValueError, match="original turn"):
        _turn(show)._output._append(block)
    with pytest.raises(ValueError, match="Unknown"):
        turn.block(lambda: None)
    with pytest.raises(TypeError):
        turn.block(show, rows=snap)


@pytest.mark.parametrize("library", ["pandas", "polars"])
def test_lazy_tab_reopens_only_its_original_dataframe_snapshot(mount, library):
    pytest.importorskip(library)
    app, ops = mount(f"""
        import {library} as frames
        import palier as p
        bot = p.chat(key="assistant")
        @bot.block
        def display(rows):
            overview, detail = p.tabs(["Overview", "Detail"], key="tabs", lazy=True)
            @overview
            def title():
                p.text("Open the detail")
            @detail
            def table():
                local = p.data(rows)
                p.metric("Total", local.sum("value"))
                p.table(local, key="data")
        @bot.on_message
        def answer(turn):
            frame = frames.DataFrame({{"value": [1, 2]}})
            snapshot = turn.snapshot(frame)
            if "{library}" == "polars":
                frame[0, "value"] = 90
            else:
                frame.loc[0, "value"] = 90
            return turn.block(display, rows=snapshot)
    """)
    _request(app, text="Show")
    slot, = app.screen.chat.live
    for index in (1, 0, 1):
        ops.clear()
        app.update(app.prepare({f"b:{slot}:k:tabs": index}))
        assert not [o for o in ops if o.get("kind") == "error"]
        assert [o["props"]["value"] for o in ops if o.get("kind") == "metric"] == (["3"] if index else [])
        assert len(app.screen._tables) == index


def test_snapshot_cannot_enter_another_block_by_closure(mount, error_detail):
    app, ops = mount("""
        import palier as p
        import pyarrow as pa
        bot = p.chat(key="assistant")
        borrowed = []
        @bot.block
        def first(rows):
            borrowed.append(rows)
            p.table(p.data(rows))
        @bot.block
        def second():
            p.table(p.data(borrowed[0]))
        @bot.on_message
        def answer(turn):
            yield turn.block(first, rows=turn.snapshot(pa.table({"id": [1]})))
            yield turn.block(second)
    """)
    _request(app, text="Show")
    assert len(app.screen._tables) == 1
    error, = [error_detail(o) for o in ops if o.get("kind") == "error"]
    assert "explicitly" in error
    assert not app.screen.runtime.failure


def test_output_bounds_the_total_including_reused_snapshots():
    def report(rows):
        pass

    turn = _turn(report)
    with pytest.raises(ValueError, match="large"):
        turn.snapshot(pa.table({"v": [b"x" * MAX_DATA]}))
    big = turn.snapshot(pa.table({"v": [b"x" * (MAX_DATA // 2)]}))
    for summary, value in [("é" * 1025, big), ("", "é" * 4097)]:
        with pytest.raises(ValueError):
            turn.block(report, rows=value, summary=summary)
    block = turn.block(report, rows=big)
    turn._output._append(block)
    turn._output.take()
    with pytest.raises(ValueError, match="budget"):
        turn._output._append(block)
    turn = _turn(report)
    for _ in range(MAX_BLOCKS):
        turn._output._append(turn.block(report, rows=1))
    with pytest.raises(ValueError, match="budget"):
        turn._output._append(turn.block(report, rows=2))


def test_byte_eviction_keeps_summary_and_does_not_remount_on_new_data(mount, monkeypatch):
    module = importlib.import_module("palier.ui.chat")
    app, ops = mount("""
        import palier as p
        import pyarrow as pa
        bot = p.chat(key="assistant")
        @bot.block
        def report(rows):
            p.table(p.data(rows), key="data")
        @bot.on_message
        def reply(turn):
            return turn.block(report, rows=turn.snapshot(pa.table({"n":[turn.text]})), summary="Prior data")
    """)
    _request(app, text="one")
    slot, = app.screen.chat.live
    size = app.screen.chat.live[slot].size
    monkeypatch.setattr(module, "LIVE_BYTES", size)
    ops.clear()
    _request(app, text="two")
    assert len(app.screen.chat.live) == 1 and slot not in app.screen.chat.live
    assert [e["block"] for e in _events(ops) if e["op"] == "chat_freeze"] == [slot]
    assert any(o["op"] == "del" and o["id"] == f"b:{slot}:k:data" for o in ops)
    assert len(app.screen._tables) == 1
    assert _chat(app).messages()[1]["summaries"] == ("Prior data",)
    assert len([o for o in ops if o.get("kind") == "dataframe"]) == 1


def test_blocks_reject_live_sources_even_via_implicit_lazy_collection(mount, error_detail):
    app, ops = mount("""
        import palier as p
        import polars as pl
        frame = pl.DataFrame({"n": [2,3], "day":[1,2]})
        lazy = frame.lazy()
        live = p.data(frame)
        warehouse = p.sql.query(p.sql.duckdb(database=":memory:"), "SELECT 1 AS n")
        parent, = p.tabs(["Dashboard"])
        bot = p.chat(key="assistant")
        @bot.block
        def blocked(i):
            if i == 0: p.table(lazy)
            if i == 1: p.bar(lazy, x="day", y="n")
            if i == 2: p.scatter(lazy, x="day", y="n")
            if i == 3: p.table(warehouse)
            if i == 4: p.table(live)
            if i == 5:
                with parent: p.text("escape")
        @bot.on_message
        def reply(turn):
            for source in (lazy, live, warehouse):
                for operation in (turn.snapshot, lambda x: turn.block(blocked, i=x)):
                    try:
                        operation(source)
                    except ValueError:
                        continue
                    raise AssertionError("Live source accepted")
            for i in range(6):
                yield turn.block(blocked, i=i)
    """)
    ops.clear()
    _request(app, text="Question")
    assert _chat(app).exchange.status == "done"
    # The first block can retire before publication in a single batch.
    errors = [error_detail(o) for o in ops if o.get("kind") == "error"]
    assert len(errors) >= 5 and all("chat block" in message for message in errors)
    assert not any(o.get("kind") in ("chart", "dataframe", "text") for o in ops)
    assert not app.screen.runtime.failure
