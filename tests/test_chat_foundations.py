"""Lot 0: providers are deterministic, local functions, never network clients."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from palier.ui.chat import MAX_LIVE, MAX_TURNS


def _events(ops):
    return [op["params"] for op in ops if op["op"] == "chat"]


def _chat(app):
    return app.screen.chat.chats["k:assistant"]


def _request(app, action="send", *, wait=True, **fields):
    payload = {"conversation": _chat(app).id, "action": action, **fields}
    app.update(app.prepare({"k:assistant": payload}, intent=uuid4().hex))
    if wait:
        app.settle()


def test_lossless_fragments_bypass_view_and_checkpoint(mount):
    app, ops = mount("""
        from palier.ui.chat import chat
        assistant = chat(key="assistant")
        @assistant.on_message()
        async def answer(turn):
            assert [m["content"] for m in turn.messages] == [turn.text]
            for i in range(10_000):
                yield f"{i}🌱"
    """)
    assert [op["kind"] for op in ops if op["op"] == "set"] == ["chat"]
    before = app.checkpoint(), app.screen.runtime.revision
    ops.clear()
    _request(app, text="10k")
    assert all(op["op"] == "chat" for op in ops)
    events = _events(ops)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert events[0]["op"] == "chat_start"
    assert events[-1]["op"] == "chat_end" and events[-1]["status"] == "done"
    assert 1 < len(events) < 500
    assert "".join(e["text"] for e in events[1:-1]) == "".join(f"{i}🌱" for i in range(10_000))
    assert (app.checkpoint(), app.screen.runtime.revision) == before


def test_reservations_scoped_keys_live_controls_and_immutable_data(mount):
    app, ops = mount("""
        import palier as p
        import pyarrow as pa
        from palier.ui.chat import chat
        region = p.input("Region", "Nord", key="region")
        assistant = chat(key="assistant")
        @assistant.block
        def report(rows, region):
            choice = p.select("Choice", lambda: [region, "Autre"], key="choice")
            @p.view
            def detail():
                p.text("Chosen: " + choice())
            first, second = p.tabs(["Summary", "Raw"], key="tabs")
            with first:
                p.bar(p.data(rows), x="region", y="total")
            with second:
                p.table(p.data(rows))
        @assistant.on_message(capture={"region": region})
        async def answer(turn, region):
            rows = turn.snapshot(pa.table({"region": [region], "total": [98273]}))
            yield "Before"
            yield turn.block(report, rows=rows, region=region, summary="First report")
            yield "Between"
            yield turn.block(report, rows=rows, region=region)
            yield "After"
    """)
    checkpoint = app.checkpoint()
    ops.clear()
    _request(app, text="What?")
    assert not [op for op in ops if op.get("kind") == "error"]
    events = _events(ops)
    assert [e["op"] for e in events] == [
        "chat_start", "chat_delta", "chat_block_reserve", "chat_delta",
        "chat_block_reserve", "chat_delta", "chat_end",
    ]
    assert [e["text"] for e in events if "text" in e] == ["Before", "Between", "After"]
    slots = [e for e in events if e["op"] == "chat_block_reserve"]
    mounted = [op["props"] for op in ops if op.get("kind") == "chat_slot"]
    assert mounted == [{"conversation": e["conversation"], "block": e["block"], "after_seq": e["seq"]}
                       for e in slots]
    assert sum(op.get("kind") == "chart" for op in ops) == 2
    assert sum(op.get("kind") == "dataframe" for op in ops) == 2
    keys = [f"b:{e['block']}:k:choice" for e in slots]
    assert not app.replayable({keys[0]: "Autre"})
    app.update(app.prepare({keys[0]: "Autre"}))
    for key, expected in zip(keys, ("Autre", "Nord"), strict=True):
        assert [op["props"]["value"] for op in ops if op.get("id") == key][-1] == expected
    assert app.checkpoint() == checkpoint
    ops.clear()
    app.update(app.prepare({"k:region": "Sud"}))
    assert not [op for op in ops if op.get("id", "").startswith("b:")]
    response = _chat(app).messages()[-1]
    assert response["content"] == "BeforeBetweenAfter"
    assert response["summaries"] == ("First report",)
    assert "98273" not in str(response)


@pytest.mark.parametrize("forbidden", [
    "p.text(parent)", "p.text(parent.peek())", "parent.set('Sud')", "p.input('Edit', bind=parent)",
    "p.text(p.derived(lambda: parent()))", "p.data('changing.parquet')", "p.query(lambda: 42)",
    "with p.form(on_submit=outside): p.input('Edit')",
    "p.download('Export', data=outside_table.filtered)",
    "p.table({'region':['Sud']}, highlight=outside_chart)",
])
def test_island_rejects_live_inputs_without_poisoning_other_blocks(mount, error_detail, forbidden):
    app, ops = mount(f"""
        import palier as p
        from palier.ui.chat import chat
        parent = p.input("Region", "Nord", key="region")
        @p.command
        def outside(fields):
            parent.set("Sud")
        rows = p.data({{"region": ["Nord"], "total": [10]}})
        outside_table = p.table(rows)
        outside_chart = p.bar(rows, x="region", y="total", horizontal=True, select="region")
        assistant = chat(key="assistant")
        @assistant.block
        def bad():
            {forbidden}
        @assistant.block
        def good():
            p.text("stable")
        @assistant.on_message()
        async def answer(turn):
            yield turn.block(bad)
            yield turn.block(good)
    """)
    _request(app, text="show")
    errors = [error_detail(op) for op in ops if op.get("kind") == "error"]
    assert len(errors) == 1 and "chat block" in errors[0].lower(), errors
    assert any(op.get("props", {}).get("body") == "stable" for op in ops)
    assert app.screen.controls["k:region"].state.peek() == "Nord"
    assert not app.screen.runtime.failure


def test_actions_in_a_block_cannot_read_or_change_dashboard_state(mount):
    app, ops = mount("""
        import palier as p
        from palier.ui.chat import chat
        region = p.input("Region", "Nord", key="region")
        sales = p.data({"client": ["private"]})
        @p.query
        async def private():
            return "sensitive"
        p.text(private)
        assistant = chat(key="assistant")
        @assistant.block
        def report():
            @p.command
            def mutate():
                region.set("Sud")
            @p.command
            async def read():
                return private()
            @p.command
            def clients():
                return sales.distinct("client")
            p.button("Mutate", key="write", command=mutate)
            p.button("Read", key="read", command=read)
            p.button("Clients", key="clients", command=clients)
        @assistant.on_message()
        async def answer(turn):
            yield turn.block(report)
    """)
    app.settle()
    _request(app, text="show")
    buttons = [op["id"] for op in ops if op.get("kind") == "button"]
    assert len(buttons) == 3
    for button in buttons:
        app.update(app.prepare({button: True}, intent=uuid4().hex))
        app.settle()
        assert [op for op in ops if op.get("id") == button][-1]["props"]["error"]
    assert app.screen.controls["k:region"].state.peek() == "Nord"


def test_repeated_disposal_releases_tables_graph_and_history(mount):
    app, ops = mount("""
        import palier as p
        import pyarrow as pa
        from palier.ui.chat import chat
        assistant = chat(key="assistant")
        @assistant.block
        def report(rows):
            show = p.toggle("Show", True, key="show")
            @p.view
            def panel():
                if show():
                    p.table(p.data(rows))
        @assistant.on_message()
        async def answer(turn):
            yield turn.block(report, rows=turn.snapshot(pa.table({"label":[turn.text]})))
    """)
    screen, hub = app.screen, app.screen.chat

    def census():
        runtime = screen.runtime
        return (len(runtime._nodes), len(runtime._owners), len(screen._tables), len(screen.ids),
                len(screen.controls), len(screen.bindings), len(screen.recovery.paths),
                sum(len(node._sinks) + len(node._structures) for node in runtime._nodes.values()))

    baseline = census()
    for i in range(100):
        _request(app, text=str(i))
        assert not screen.runtime.failure
        assert len(hub.live) == len(screen._tables) == min(i + 1, MAX_LIVE)
        if i + 1 == MAX_LIVE:
            full = census()
        elif i + 1 > MAX_LIVE:
            assert census() == full
    assert len(_chat(app).entries) == MAX_TURNS
    previous = _chat(app).id
    _request(app, "clear")
    assert not hub.live and not _chat(app).entries and _chat(app).id != previous
    assert census() == baseline
    assert sum(e["op"] == "chat_freeze" for e in _events(ops)) == 100
    assert sum(op["op"] == "del" and op["id"].endswith(":k:show") for op in ops) == 100
    assert not [op for op in ops if op.get("kind") == "error"]


def test_regeneration_preserves_capture_and_receipt_not_another_effect(mount, tmp_path):
    app, ops = mount("""
        from pathlib import Path
        import palier as p
        from palier.ui.chat import chat
        region = p.input("Region", "Nord", key="region")
        assistant = chat(key="assistant")
        @p.command
        def apply(value, *, ctx):
            with Path(__file__).with_suffix(".log").open("a") as out:
                print(value, ctx.intent_id, file=out)
        @assistant.on_message(capture={"region": region})
        async def answer(turn, region):
            yield region
            yield turn.propose("Apply", key="approve", command=apply, args=(region,))
    """)
    _request(app, text="Please")
    chat = _chat(app)
    first = chat.exchange
    receipt = app.screen.chat.journal.records[first.turn, "approve"]
    _request(app, "confirm", run=first.run, proposal_id=receipt.proposal_id)
    assert receipt.status == "done"
    with pytest.raises(ValueError, match="consumed"):
        _request(app, "confirm", run=first.run, proposal_id=receipt.proposal_id)
    app.update(app.prepare({"k:region": "Sud"}))
    ops.clear()
    _request(app, "regenerate", run=first.run)
    assert chat.exchange.turn == first.turn and chat.exchange.run != first.run
    assert len(chat.entries) == 1 and "".join(chat.exchange.content) == "Nord"
    card, = (e for e in _events(ops) if e["op"] == "chat_proposal")
    assert card["status"] == "done" and card["proposal_id"] == receipt.proposal_id
    with pytest.raises(ValueError, match="stale"):
        _request(app, "confirm", run=first.run, proposal_id=receipt.proposal_id)
    assert (tmp_path / "app.log").read_text().splitlines() == [f"Nord {receipt.proposal_id}"]
    with pytest.raises(ValueError):
        _request(app, "regenerate", run=first.run)
    _request(app, "clear")
    assert app.screen.chat.journal.records[first.turn, "approve"] == receipt
    assert "approve" not in json.dumps(app.checkpoint())


@pytest.mark.parametrize("outcome", ["done", "failed", "unknown"])
def test_proposal_has_one_commit_and_never_claims_an_uncommitted_result(mount, outcome):
    app, ops = mount(f"""
        import palier as p
        from palier.ui.chat import chat
        flag = p.state(False)
        target = p.state("N")
        @p.view
        def panel():
            if flag() and {outcome == 'unknown'}:
                def reject(domain, value):
                    raise ValueError("unusable domain")
                target.owner.runtime.constrain(target, p.derived(lambda: ["S"]), reject)
        @p.command
        def apply():
            flag.set(True)
            if {outcome == 'failed'}:
                raise ValueError("refused")
        assistant = chat(key="assistant")
        @assistant.on_message()
        async def answer(turn):
            return turn.propose("Apply", key="apply", command=apply)
    """)
    _request(app, text="Offer")
    chat = _chat(app)
    receipt = chat.hub.journal.records[chat.exchange.turn, "apply"]
    before = app.screen.runtime.revision
    _request(app, "confirm", run=chat.exchange.run, proposal_id=receipt.proposal_id)
    assert receipt.status == outcome
    assert [e["status"] for e in _events(ops) if e["op"] == "chat_decision"] == ["running", outcome]
    if outcome == "unknown":
        assert any(o.get("kind") == "error" for o in ops)
        assert any(o.get("kind") == "chat" and o["props"].get("read_only") for o in ops)
        assert not any(e["op"] == "chat_clear" for e in _events(ops))
    else:
        assert app.screen.runtime.revision == before + 1


def test_pending_context_is_disabled_and_admission_is_rechecked(mount, tmp_path):
    app, ops = mount("""
        import asyncio, palier as p
        from pathlib import Path
        from palier.ui.chat import chat
        @p.query
        async def amount():
            while not Path(__file__).with_suffix(".ready").is_file():
                await asyncio.sleep(.005)
            return 42
        assistant = chat(key="assistant")
        @assistant.on_message(capture={"amount": amount})
        async def answer(turn, amount):
            return str(amount)
    """)
    assert [op["props"]["disabled"] for op in ops if op.get("kind") == "chat"] == [True]
    with pytest.raises(ValueError, match="unavailable"):
        _request(app, text="amount?")
    assert not _events(ops)
    (tmp_path / "app.ready").touch()
    app.settle()
    assert [op["props"]["disabled"] for op in ops if op.get("kind") == "chat"] == [True, False]
    _request(app, text="amount?")
    assert _chat(app).exchange.content == ["42"]


def test_lazy_page_unmount_freezes_the_slot_not_the_accepted_turn(mount, tmp_path):
    app, ops = mount("""
        import asyncio, palier as p
        from pathlib import Path
        from palier.ui.chat import chat
        def page():
            assistant = chat(key="assistant")
            @assistant.block
            def kpi():
                p.metric("Amount", 42)
            @assistant.on_message()
            async def answer(turn):
                yield turn.block(kpi, summary="Amount: 42")
                while not Path(__file__).with_suffix(".ready").is_file():
                    await asyncio.sleep(.005)
                yield "All done"
        p.navigation({"Chat": page, "Other": lambda: p.text("Other page")})
    """)
    _request(app, wait=False, text="amount?")
    assert app.screen.chat.ready.wait(3)
    app.run()
    chat = _chat(app)
    assert len(chat.hub.live) == 1
    app.update(app.prepare({"k:page": 1}))
    assert not chat.hub.live and chat.view is None
    assert _events(ops)[-1]["op"] == "chat_freeze"
    (tmp_path / "app.ready").touch()
    app.settle()
    app.update(app.prepare({"k:page": 0}))
    assert _chat(app) is chat and chat.view is not None
    assert [e["op"] for e in _events(ops)].count("chat_start") == 1
    assert chat.exchange.status == "done"
    assert chat.messages()[-1]["content"] == "All done"
    assert chat.messages()[-1]["summaries"] == ("Amount: 42",)


def test_interrupted_pairs_clear_late_jobs_and_over_budget_turns(mount):
    app, ops = mount("""
        import asyncio
        from palier.ui.chat import chat
        assistant = chat(key="assistant")
        @assistant.on_message()
        async def answer(turn):
            if turn.text == "oversize":
                yield "é" * 70_000
            elif turn.text == "ok":
                yield "finished"
            else:
                if turn.text == "partial":
                    yield "Point 2"
                await asyncio.sleep(60)
    """)
    chat = _chat(app)
    _request(app, wait=False, text="empty")
    chat.hub.stop(chat.id, chat.exchange.run)
    app.settle()
    assert not chat.messages()
    _request(app, wait=False, text="partial")
    assert chat.hub.ready.wait(3)
    app.run()
    chat.hub.stop(chat.id, chat.exchange.run)
    app.settle()
    _request(app, text="oversize")
    assert chat.exchange.status == "failed"
    assert list(chat.messages()) == [
        {"role": "user", "content": "partial"},
        {"role": "assistant", "content": "Point 2", "status": "interrupted"},
    ]
    _request(app, text="waiting", wait=False)
    old_id, old_run = chat.id, chat.exchange.run
    _request(app, "clear")
    chat.hub.stop(old_id, old_run)
    _request(app, text="ok")
    assert old_id != chat.id and len(chat.entries) == 1
    assert chat.messages()[-1]["content"] == "finished"
    events = _events(ops)
    cut = next(i for i, e in enumerate(events) if e["op"] == "chat_clear")
    assert all(e["conversation"] == chat.id for e in events[cut+1:])
    assert not chat.hub.jobs.active


def test_supervisor_keeps_priority_stops_separate_from_pending_actions():
    import queue

    from palier.isolation import _Outbox

    outbox = _Outbox()
    for i in range(255):
        outbox.put_nowait(({"type": "events", "id": i}, b""))
    for run in ("r1", "r2"):
        for i in range(4):
            outbox.put_nowait(({"type": "chat_stop", "conversation": str(i), "run": run}, b""))
    outbox.put_nowait(({"type": "events", "id": 255}, b""))
    with pytest.raises(queue.Full):
        outbox.put_nowait(({"type": "events"}, b""))
    for i in range(4):
        assert outbox.get()[0] == {"type": "chat_stop", "conversation": str(i), "run": "r2"}
    assert [outbox.get()[0]["id"] for _ in range(256)] == list(range(256))


def test_supervisor_does_not_drop_the_newest_stop_after_conversation_rotations():
    from palier.isolation import _Outbox

    outbox = _Outbox()
    for i in range(256):
        outbox.put_nowait(({"type": "events", "id": i}, b""))
    for i in range(9):
        outbox.put_nowait(({"type": "chat_stop", "conversation": str(i), "run": "active"}, b""))
    assert [outbox.get()[0]["conversation"] for _ in range(4)] == list("5678")
    assert outbox.get()[0]["id"] == 0


def test_rotating_one_conversation_preserves_the_other_three_pending_stops():
    from palier.isolation import _Outbox

    outbox = _Outbox()
    for conversation in ("first", "second", "old", "third"):
        outbox.put_nowait(({"type": "chat_stop", "conversation": conversation}, b""))
    outbox.retire_stop("old")
    outbox.put_nowait(({"type": "chat_stop", "conversation": "new"}, b""))
    assert [outbox.get()[0]["conversation"] for _ in range(4)] == ["first", "second", "third", "new"]


def test_worker_emits_no_token_checkpoints_or_view_runs(tmp_path):
    from test_isolation import _worker

    source = """
        from palier.ui.chat import chat
        assistant = chat(key="assistant")
        @assistant.on_message()
        async def answer(turn):
            for _ in range(10_000):
                yield "private text"
    """
    with _worker(tmp_path, source, isolate=False, checkpoints=True) as worker:
        worker.send("open")
        opened = worker.done()
        stamp = opened[-1]["native"]
        conversation = next(op["props"]["conversation"] for op in opened if op.get("kind") == "chat")
        worker.send("events", values={
            "k:assistant": {"action": "send", "conversation": conversation, "text": "private question"},
            "__palier_event__": {"id": "submit", "v": 1, "generation": stamp["generation"], "base": stamp["revision"]},
        })
        frames = worker.until(lambda op: op["op"] == "chat" and op["params"]["op"] == "chat_end")
        assert [op["busy"] for op in frames if op["op"] == "run"] == [True, False]
        checkpoint, = [op["state"] for op in frames if op["op"] == "checkpoint"]
        assert "private" not in json.dumps(checkpoint)
        assert _events(frames)[-1]["status"] == "done"
