"""Public text chat, blocking adapters and opt-in file ownership. No model or credentials."""

import asyncio
import json
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path
from time import monotonic, sleep

import palier as p
import pytest
from palier.export import export_html
from test_chat_foundations import _chat, _events, _request


def test_public_chat_single_value_and_read_only_history(mount):
    app, ops = mount("""
        import threading, palier as p
        bot = p.chat("Questions", placeholder="Ask", suggestions=["One?", "Two?"], span=2)
        @bot.on_message
        def reply(turn: p.ChatTurn):
            assert threading.current_thread().name.startswith("palier-chat")
            assert turn.files == ()
            try:
                turn.messages[0]["content"] = "changed"
            except TypeError:
                return f"{turn.text} ({len(turn.messages)})"
    """)
    props, = [e["props"] for e in ops if e.get("kind") == "chat"]
    assert props["title"] == "Questions" and props["span"] == 2 and not props["max_files"]
    assert props["suggestions"] == ["One?", "Two?"]
    for i, text in enumerate(props["suggestions"]):
        req = {"action": "send", "conversation": props["conversation"], "text": text}
        app.update(app.prepare({"k:chat": req}, intent=f"q{i}"))
        app.settle()
        with pytest.raises(ValueError, match="duplicate"):
            app.prepare({"k:chat": req}, intent=f"q{i}")
    assert [e["text"] for e in _events(ops) if e["op"] == "chat_delta"] == ["One? (1)", "Two? (3)"]
    assert not app.screen.uploads
    assert "One?" not in json.dumps(app.checkpoint())


@pytest.mark.parametrize("declaration", ["def", "async def"])
def test_analytical_capture_keeps_types_and_regenerates_fresh_copies(mount, declaration):
    app, ops = mount(f"""
        from datetime import date, datetime, timezone
        from decimal import Decimal
        import pyarrow as pa
        import palier as p

        region = p.bar(p.data(pa.table({{"area": ["Nord", "Sud"], "n": [5, 1]}})),
                       x="area", y="n", select="area", key="areas")
        allowed = p.select("Allowed", [1, 2], multiple=True, empty="none", key="allowed")
        period = p.date("Dates", (date(2026, 1, 1), date(2026, 1, 31)), key="dates")
        day = p.date("Day", date(2026, 2, 1))
        total = p.derived(lambda: Decimal("12345678901234567.8900") if region.selection() else Decimal("0.00"))
        detail = p.state({{"when": [datetime(2026, 2, 1, tzinfo=timezone.utc)], "raw": ["date", "literal"]}})
        chat = p.chat(key="assistant")

        @chat.block
        def display(region, period, amount):
            assert isinstance(region, p.Selection) and type(period) is tuple
            assert type(period[1]) is date and type(amount) is Decimal
            p.text(f"Block: {{region.keys}} / {{period[1]}} / {{amount}}")

        @chat.on_message(capture={{"region": region.selection, "allowed": allowed,
                                  "period": period, "day": day, "amount": total, "detail": detail}})
        {declaration} reply(turn, region, allowed, period, day, amount, detail):
            assert type(region) is p.Selection and region.empty == "all"
            assert type(allowed) is p.Selection and allowed.empty == "none"
            assert type(day) is date and type(period) is tuple and type(period[0]) is date
            assert type(amount) is Decimal and detail["raw"] == ["date", "literal"]
            assert detail["when"].pop() == datetime(2026, 2, 1, tzinfo=timezone.utc)
            yield f"{{region.keys}} / {{allowed.keys}} / {{period[0]}} / {{amount}}"
            yield turn.block(display, region=region, period=period, amount=amount)
    """)
    props, = [e["props"] for e in ops if e.get("kind") == "chat"]
    assert props["context"] == "ready" and not props["disabled"]
    areas = next(e["props"] for e in ops if e.get("id") == "k:areas")

    def choose(rows):
        return {"data_version": areas["data_version"], "selection": {"rows": rows}}

    app.update(app.prepare({"k:areas": choose([areas["x"].index("Nord")])}))
    chat = _chat(app)
    _request(app, text="What?")
    original = "('Nord',) / () / 2026-01-01 / 12345678901234567.8900"
    assert "".join(chat.exchange.content) == original
    app.update(app.prepare({"k:areas": choose([]), "k:allowed": ["2"],
                            "k:dates": ["2026-03-01", "2026-03-31"]}))
    _request(app, "regenerate", run=chat.exchange.run)
    assert "".join(chat.exchange.content) == original
    assert [op["props"]["body"] for op in ops if op.get("kind") == "text"] == [
        "Block: ('Nord',) / 2026-01-31 / 12345678901234567.8900"
    ] * 2
    _request(app, text="Now?")
    assert "".join(chat.exchange.content) == "() / (2,) / 2026-03-01 / 0.00"
    assert not [op for op in ops if op.get("kind") == "error"]


def test_chat_sales_example_captures_the_displayed_sql_decimal_not_the_next_filter(mount):
    pytest.importorskip("duckdb")
    source = Path(__file__).parents[1] / "examples/reactive/chat_sales.py"
    app, ops = mount(source.read_text(encoding="utf-8"))
    app.settle()
    bars = next(op["props"] for op in ops if op.get("kind") == "chart")
    app.update(app.prepare({"k:regions": {
        "data_version": bars["data_version"], "selection": {"rows": [bars["x"].index("North")]},
    }}))
    app.settle()
    chat = _chat(app)
    total = chat.view.inputs["revenue"].peek()
    assert type(total) is Decimal and total.as_tuple() == Decimal("1500.30").as_tuple()
    _request(app, text="CA ?")
    first = "".join(chat.exchange.content)
    assert "North" in first and "1,500.30 €" in first
    app.update(app.prepare({"k:period": ["2026-01-10", "2026-01-31"]}))
    app.settle()
    assert chat.view.inputs["revenue"].peek() == Decimal("300.20")
    _request(app, "regenerate", run=chat.exchange.run)
    assert "".join(chat.exchange.content) == first
    _request(app, text="And now?")
    assert "300.20 €" in "".join(chat.exchange.content)
    assert not [op for op in ops if op.get("kind") == "error"]


@pytest.mark.parametrize(("expression", "reason"), [
    ("object()", "unsupported"), ("Decimal('NaN')", "unsupported"),
    ("float('inf')", "unsupported"), ("'é' * 4096", "oversized"),
    ("'x' * 10000", "oversized"), ("[[[[[[[[[[[[[0]]]]]]]]]]]]]", "unsupported"),
])
def test_invalid_capture_explains_why_and_recovers_without_sending(mount, expression, reason):
    app, ops = mount(f"""
        from decimal import Decimal
        import palier as p
        valid = p.toggle("Use scalar", key="valid")
        chat = p.chat(key="assistant")
        @chat.on_message(capture={{"value": p.derived(lambda: 42 if valid() else {expression})}})
        def reply(turn, value):
            return str(value)
    """)
    props, = [e["props"] for e in ops if e.get("kind") == "chat"]
    assert props["disabled"] and props["context"] == reason
    with pytest.raises(ValueError):
        _request(app, text="Invalid")
    assert not _events(ops)
    app.update(app.prepare({"k:valid": True}))
    assert [e["props"]["context"] for e in ops if e.get("kind") == "chat"][-1] == "ready"
    _request(app, text="Valid")
    assert _chat(app).exchange.content == ["42"]


def test_saturated_chat_handler_leaves_the_eighth_thread_for_another_handler(mount):
    from palier.ui.session import ReactiveSession

    quick, _ = mount("""
        import palier as p
        slow = p.chat(key="assistant")
        fast = p.chat(key="fast")
        @slow.on_message
        def waiting(turn):
            yield "started"
            turn.cancel_token.wait(10)
        @fast.on_message
        def immediate(turn):
            return "finished"
    """)
    with ExitStack() as stack:
        busy = []
        for i in range(8):
            session = ReactiveSession(quick.program, lambda op: None)
            stack.callback(session.close)
            session.run()
            _request(session, text=str(i), wait=False)
            busy.append(session)
        for session in busy[:7]:
            assert session.screen.chat.ready.wait(3)
            session.run()
            assert _chat(session).exchange.content == ["started"]
        fast = quick.screen.chat.chats["k:fast"]
        send = {"conversation": fast.id, "action": "send", "text": "Hi"}
        quick.update(quick.prepare({"k:fast": send}, intent="fast"))
        quick.settle(timeout=2)
        assert fast.exchange.content == ["finished"]
        assert not busy[-1].screen.chat.ready.is_set()
        first = _chat(busy[0])
        first.hub.stop(first.id, first.exchange.run)
        assert busy[-1].screen.chat.ready.wait(3)


def test_late_chat_flush_cannot_schedule_a_timer_after_production():
    from palier.ui._chat_run import ChatTurn, Output, _freeze
    from palier.ui.jobs import CancelToken, Context
    from palier.user import UserContext

    async def check():
        output = Output(lambda: pytest.fail("late wakeup"))
        turn = ChatTurn("?", (), Context(UserContext(), CancelToken()), frozenset(), output)

        async def handler(turn):
            asyncio.get_running_loop().call_soon(output._arm)
            return ""

        await output.produce(handler, turn, _freeze({}), 1)
        await asyncio.sleep(0)
        assert output._timer is None

    asyncio.run(check())


def test_blocking_iterator_is_incremental_closes_on_stop_and_does_not_starve_queries(mount, tmp_path):
    app, ops = mount("""
        from pathlib import Path
        import palier as p
        show = p.toggle("Show", key="show")
        @p.view
        def panel():
            if show():
                @p.query
                def other():
                    return "Query finished"
                p.text(other)
        bot = p.chat(key="assistant")
        @bot.on_message
        def respond(turn):
            try:
                yield "First"
                turn.cancel_token.wait(10)
                yield "Too late"
            finally:
                Path(__file__).with_suffix(".closed").touch()
    """)
    chat = _chat(app)
    _request(app, text="Hi", wait=False)
    assert chat.hub.ready.wait(3)
    app.run()
    assert chat.exchange.content == ["First"] and chat.exchange.status == "running"
    app.update(app.prepare({"k:show": True}))
    assert app.screen.jobs.wait(3)
    app.run()
    assert any(op.get("props", {}).get("body") == "Query finished" for op in ops)
    chat.hub.stop(chat.id, chat.exchange.run)
    app.settle()
    deadline = monotonic() + 2
    while not (tmp_path / "app.closed").exists() and monotonic() < deadline:
        sleep(.01)
    assert (tmp_path / "app.closed").exists()
    assert chat.exchange.status == "interrupted" and chat.exchange.content == ["First"]


def test_blocking_timeout_signals_cancel_and_never_appends_late_fragments(mount):
    app, ops = mount("""
        import palier as p
        chat = p.chat(key="assistant", timeout=.15)
        @chat.on_message
        def answer(turn):
            if turn.text == "hang":
                turn.cancel_token.wait(3)
                yield "stale"
            else:
                for _ in range(10_000):
                    yield "é"
    """)
    _request(app, text="hang")
    assert _chat(app).exchange.status == "failed"
    _request(app, text="now")
    assert _chat(app).exchange.status == "done"
    assert "".join(e.get("text", "") for e in _events(ops)) == "é" * 10_000


def test_rejected_send_keeps_attachments_retry_uses_original_and_next_question_releases_them(mount):
    app, ops = mount("""
        import palier as p
        chat = p.chat(key="assistant", attachments=True, max_bytes=8)
        @chat.on_message
        def answer(turn):
            assert "priv" not in str(turn.messages)
            return str([file.size for file in turn.files])
    """)
    chat = _chat(app)
    stage = app.screen.uploads[chat.id]
    for key in ["old", "left", "right"]:
        stage(key, p.UploadedFile(key, "text/plain", b"priv"))
    assert set(chat.view.staged) == {"left", "right"}
    for invalid in [["old"], ["left", "left"], ["left", {}], "right", ["right"] * 5]:
        with pytest.raises(ValueError):
            _request(app, text="files?", files=invalid)
    assert not _events(ops)
    _request(app, text="files?", files=["right", "left"])
    assert chat.exchange.content == ["[4, 4]"] and not chat.view.staged
    assert [f.name for f in chat.files] == ["right", "left"]
    assert "priv" not in json.dumps(_events(ops)) and "priv" not in json.dumps(app.checkpoint())
    with pytest.raises(ValueError):
        _request(app, text="reuse", files=["right"])
    _request(app, "regenerate", run=chat.exchange.run)
    assert chat.exchange.content == ["[4, 4]"]
    _request(app, text="new")
    assert chat.exchange.content == ["[]"] and not chat.files
    before = chat.id
    _request(app, "clear")
    assert before not in app.screen.uploads and chat.id in app.screen.uploads


def test_context_failure_is_local_and_no_provider_or_upload_identity_is_exported(mount):
    code = """
import palier as p
bad = p.derived(lambda: 1 / 0)
chat = p.chat("<Q&A>", key="assistant", attachments=True)
@chat.on_message(capture={"value": bad})
def send(turn, value):
    raise AssertionError("no call on export")
"""
    app, ops = mount(code)
    props, = [e["props"] for e in ops if e.get("kind") == "chat"]
    assert props["disabled"] and props["context"] == "unavailable"
    with pytest.raises(ValueError):
        _request(app, text="ask")
    assert not _events(ops)
    doc, _ = export_html(code, "<chat>", strict=True)
    assert "&lt;Q&amp;A&gt;" in doc and "pal-chat" in doc
    assert "<textarea" not in doc and "chat_start" not in doc and "max_files" not in doc
