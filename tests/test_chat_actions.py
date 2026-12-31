"""A provider can offer an action, never authorize one. No network or model."""

from __future__ import annotations

import json
from pathlib import Path
from time import monotonic
from uuid import uuid4

import palier as p
import pytest
from palier.export import export_html
from palier.ui._chat_run import MAX_PROPOSALS, Output
from palier.user import UserContext
from test_chat_foundations import _chat, _events, _request


def _cards(ops):
    return [e for e in _events(ops) if e["op"] == "chat_proposal"]


def _decision(card, action="confirm"):
    return {"k:assistant": {"action": action, **{k: card[k] for k in ("conversation", "run", "proposal_id")}}}


def _decide(app, card, action="confirm", *, wait=True):
    app.update(app.prepare(_decision(card, action), intent=uuid4().hex))
    if wait:
        app.settle()


def _until(app, condition):
    # Pump only chat events: an async command may be intentionally blocked.
    end = monotonic() + 4
    while not condition():
        assert _chat(app).hub.ready.wait(max(0, end - monotonic()))
        app.run()


def test_order_frozen_values_and_history_are_separate_from_preview_and_model_text(mount, tmp_path):
    app, ops = mount("""
        from datetime import date
        from decimal import Decimal
        from pathlib import Path
        import palier as p
        bot = p.chat(key="assistant")
        @p.command
        def write(ctx, data, when, amount, selection):
            assert data == ["server-only"] and when == date(2026, 8, 2)
            assert amount.as_tuple() == Decimal("2.30").as_tuple()
            assert selection == p.Selection(("Nord",), "none")
            Path(__file__).with_suffix(".ok").write_text(ctx.intent_id)
        @bot.block
        def report():
            p.text("Local preview")
        @bot.on_message()
        def answer(turn):
            if turn.text == "history":
                _, reply, question = turn.messages
                assert reply["content"] == "beforeafter" and reply["summaries"] == ("total",)
                assert reply["actions"] == ({"label":"Approve", "key":"save", "status":"done"},)
                assert "server-only" not in repr(turn.messages) and "Line" not in repr(turn.messages)
                try:
                    reply["actions"][0]["status"] = "reset"
                except TypeError:
                    yield "immutable"
                return
            data = ["server-only"]
            preview = {"Line": 3, "Amount": Decimal("2.30"), "Day": date(2026, 8, 2)}
            action = turn.propose("Approve", title="Review", command=write, tone="danger", key="save",
                args=(data, date(2026, 8, 2), Decimal("2.30"), p.Selection(("Nord",), "none")), detail=preview)
            assert isinstance(action, p.ChatProposal)
            data.clear()
            preview.clear()
            yield "before"
            yield turn.block(report, summary="total")
            yield action
            yield "after"
    """)
    _request(app, text="start")
    assert [e["op"] for e in _events(ops)] == [
        "chat_start", "chat_delta", "chat_block_reserve", "chat_proposal", "chat_delta", "chat_end",
    ]
    card, = _cards(ops)
    assert set(card) == {"op", "seq", "conversation", "run", "proposal_id", "title", "label", "detail", "tone", "status"}
    assert dict(card["detail"]) == {"Line": "3", "Amount": "2.30", "Day": "2026-08-02"}
    assert card["status"] == "proposed" and card["tone"] == "danger"
    assert not (tmp_path / "app.ok").exists()
    _decide(app, card)
    assert (tmp_path / "app.ok").read_text() == card["proposal_id"]
    _request(app, text="history")
    assert _chat(app).exchange.content == ["immutable"]
    assert "server-only" not in json.dumps(_events(ops))
    assert card["proposal_id"] not in json.dumps(app.checkpoint())


_SIMPLE = """
    import palier as p
    from pathlib import Path
    bot = p.chat(key="assistant")
    @p.command
    def write(value):
        with Path(__file__).with_suffix(".log").open("a") as out:
            print(value, file=out)
    @bot.on_message()
    def reply(turn):
        return turn.propose("Write", command=write, args=("original",))
"""


def test_conversation_scope_forged_payloads_and_double_admission(mount, tmp_path):
    app, ops = mount(_SIMPLE)
    other, _ = mount(_SIMPLE)
    _request(app, text="1")
    _request(other, text="2")
    card, = _cards(ops)
    payload = _decision(card)
    for extra in ({"args": []}, {"label": "wrong"}, {"command": "other"}, {"run": "stale"},
                  {"proposal_id": "not-issued"}, {"conversation": _chat(other).id}):
        with pytest.raises(ValueError):
            app.prepare({"k:assistant": {**payload["k:assistant"], **extra}}, intent="fresh")
    with pytest.raises(ValueError):
        other.prepare(_decision({**card, "conversation": _chat(other).id}), intent="other")
    with pytest.raises(ValueError, match="intent"):
        app.prepare(payload)
    first = app.prepare(payload, intent="first")
    with pytest.raises(ValueError, match="duplicate"):
        app.prepare(payload, intent="first")
    second = app.prepare(payload, intent="second")
    app.update(first)
    with pytest.raises(ValueError, match="consumed"):
        app.update(second)
    with pytest.raises(ValueError, match="consumed"):
        _decide(app, card, "reject")
    assert (tmp_path / "app.log").read_text() == "original\n"
    _request(app, "regenerate", run=card["run"])
    assert _cards(ops)[-1]["status"] == "done"  # stable ordinal even without key=


def test_rejection_expiry_omitted_and_changed_previews_never_rearm(mount, tmp_path):
    app, ops = mount("""
        import palier as p
        from pathlib import Path
        bot = p.chat(key="assistant")
        @p.command
        def write():
            Path(__file__).with_suffix(".log").touch()
        @bot.on_message()
        def reply(turn):
            if turn.text == "next":
                yield ",".join(a["status"] for a in turn.messages[-2]["actions"])
            elif "actions" in turn.messages[-1]:
                yield turn.propose("New label", key="no", command=write, detail="different")
            else:
                yield turn.propose("Decline", key="no", command=write, detail="original")
                yield turn.propose("Waiting", key="later", command=write)
    """)
    _request(app, text="offer")
    first, second = _cards(ops)
    _decide(app, first, "reject")
    _request(app, "regenerate", run=first["run"])
    same, omitted = _cards(ops)[2:]
    assert (same["proposal_id"], same["status"], same["label"], same["detail"]) == (
        first["proposal_id"], "rejected", "Decline", "original")
    assert (omitted["proposal_id"], omitted["status"]) == (second["proposal_id"], "expired")
    for spent in (same, omitted):
        with pytest.raises(ValueError, match="consumed"):
            _decide(app, spent)
    _request(app, text="next")
    assert _chat(app).exchange.content == ["rejected,expired"]
    _request(app, text="new question")
    _request(app, "clear")
    assert not _chat(app).entries and not app.screen.chat.journal.active
    assert [r.status for r in app.screen.chat.journal.records.values()] == [
        "rejected", "expired", "expired", "expired",
    ]
    assert not (tmp_path / "app.log").exists()


@pytest.mark.parametrize("navigate", [
    'p.tabs({"One": first, "Two": second}, lazy=True, key="pages")',
    'p.navigation({"One": first, "Two": second}, key="pages")',
])
def test_command_owner_disposal_expires_card_even_when_chat_survives(mount, navigate):
    app, ops = mount(f"""
        import palier as p
        bot = p.chat(key="assistant")
        def first():
            global save
            @p.command
            def save(): pass
        def second():
            p.text("Other page")
        {navigate}
        @bot.on_message()
        def reply(turn):
            return turn.propose("Save", command=save)
    """)
    _request(app, text="offer")
    card, = _cards(ops)
    app.update(app.prepare({"k:pages": 1}))
    assert _events(ops)[-1]["status"] == "expired"
    assert _chat(app).messages()[-1]["actions"][0]["status"] == "expired"
    _request(app, text="target no longer exists")
    assert _chat(app).exchange.status == "failed" and _cards(ops) == [card]
    app.update(app.prepare({"k:pages": 0}))
    with pytest.raises(ValueError, match="consumed"):
        _decide(app, card)


@pytest.mark.parametrize("async_command", [True, False])
def test_validated_command_refreshes_only_declared_query(mount, tmp_path, async_command):
    app, ops = mount(f"""
        import asyncio, palier as p
        from pathlib import Path
        store = Path(__file__).with_suffix(".txt")
        @p.query
        async def latest():
            return store.read_text() if store.exists() else "empty"
        p.text(latest)
        @p.command(invalidates=[latest])
        {"async " if async_command else ""}def save(value, *, ctx):
            {"await asyncio.sleep(0)" if async_command else "pass"}
            store.write_text(value + ":" + ctx.intent_id)
        bot = p.chat(key="assistant")
        @bot.on_message()
        async def answer(turn):
            return turn.propose("Save", command=save, args=("written",))
    """)
    app.settle()
    _request(app, text="save")
    card, = _cards(ops)
    _decide(app, card)
    assert [e["status"] for e in _events(ops) if e["op"] == "chat_decision"] == ["running", "done"]
    assert [o["props"]["body"] for o in ops if o.get("kind") == "text"] == [
        "empty", "written:" + card["proposal_id"],
    ]


@pytest.mark.parametrize(("exception", "status"), [
    ("ValueError", "failed"), ("TimeoutError", "unknown"), ("ConnectionError", "unknown"),
    ("asyncio.CancelledError", "unknown"),
])
@pytest.mark.parametrize("asynchronous", [True, False])
def test_error_or_uncertain_result_is_terminal_and_redacted(mount, exception, status, asynchronous):
    app, ops = mount(f"""
        import asyncio, palier as p
        @p.command
        {"async " if asynchronous else ""}def write(value):
            raise {exception}(value)
        p.button("Manual action", command=write, args=("dashboard",))
        bot = p.chat(key="assistant")
        @bot.on_message()
        def reply(turn):
            return turn.propose("Write", key="write", command=write, args=("sensitive exception text",))
    """)
    _request(app, text="offer")
    card, = _cards(ops)
    _decide(app, card)
    assert _chat(app).messages()[-1]["actions"][0]["status"] == status
    _request(app, "regenerate", run=card["run"])
    again = _cards(ops)[-1]
    assert (again["proposal_id"], again["status"]) == (card["proposal_id"], status)
    assert "sensitive" not in json.dumps(ops)
    with pytest.raises(ValueError):
        _decide(app, again)


@pytest.mark.parametrize("remove", ["clear", "regenerate", "another question"])
def test_async_decision_outlives_the_answer_and_pending_command_rejects_reentry(mount, tmp_path, remove):
    app, ops = mount("""
        import asyncio, palier as p
        from pathlib import Path
        @p.command
        async def write(ctx):
            while not Path(__file__).with_suffix(".go").exists():
                await asyncio.sleep(.005)
            with Path(__file__).with_suffix(".log").open("a") as out:
                print(ctx.intent_id, file=out)
        bot = p.chat(key="assistant")
        @bot.on_message()
        def reply(turn):
            yield turn.propose("Save", command=write, key="one")
            yield turn.propose("Save again", command=write, key="two")
    """)
    _request(app, text="offer")
    first, second = _cards(ops)
    receipt, waiting = _chat(app).exchange.actions.values()
    _decide(app, first, wait=False)
    assert receipt.status == "running"
    with pytest.raises(ValueError, match="pending"):
        _decide(app, second, wait=False)
    if remove == "another question":
        _request(app, text="later", wait=False)
    else:
        _request(app, remove, run=first["run"], wait=False)
    if remove != "clear":
        _until(app, lambda: _chat(app).output is None)
    if remove == "regenerate":
        assert [c["status"] for c in _cards(ops)[2:]] == ["running", "expired"]
    assert waiting.status == ("proposed" if remove == "another question" else "expired")
    ops.clear()
    (tmp_path / "app.go").touch()
    app.settle()
    assert receipt.status == "done" and receipt.pending is None
    assert (tmp_path / "app.log").read_text().splitlines() == [first["proposal_id"]]
    if remove == "clear":
        assert not _events(ops) and not _chat(app).messages()
    else:
        decision, = _events(ops)
        assert decision["status"] == "done"
        assert decision["run"] == (first["run"] if remove == "another question" else _chat(app).exchange.run)


def test_cannot_decide_mid_stream_and_failed_generation_expires_its_cards(mount, tmp_path):
    app, ops = mount("""
        import asyncio, palier as p
        from pathlib import Path
        @p.command
        def write():
            raise AssertionError
        bot = p.chat(key="assistant")
        @bot.on_message()
        async def reply(turn):
            yield turn.propose("Save", command=write)
            while not Path(__file__).with_suffix(".go").exists():
                await asyncio.sleep(.005)
            raise ValueError("provider failed")
    """)
    _request(app, text="ask", wait=False)
    _until(app, lambda: _cards(ops))
    with pytest.raises(ValueError, match="stale"):
        _decide(app, _cards(ops)[0])
    (tmp_path / "app.go").touch()
    app.settle()
    assert [(e["op"], e["status"]) for e in _events(ops)[-2:]] == [
        ("chat_decision", "expired"), ("chat_end", "failed"),
    ]


def _turn(app):
    return p.ChatTurn("?", (), p.Context(UserContext(), p.CancelToken()), frozenset(),
                      Output(lambda: None, app.screen.jobs))


def test_validate_before_display_session_ownership_signature_types_and_byte_limits(mount):
    app, _ = mount(_SIMPLE)
    other, _ = mount(_SIMPLE)
    command = _chat(app).view.handler.__globals__["write"]
    turn = _turn(app)
    with pytest.raises(TypeError, match="session"):
        _turn(other).propose("Save", command=command, args=(1,))
    with pytest.raises(TypeError, match="session"):
        turn.propose("Save", command=lambda: None)
    with pytest.raises(TypeError, match="missing"):
        turn.propose("Save", command=command)
    with pytest.raises(TypeError, match="tuple"):
        turn.propose("Save", command=command, args=[1])
    good = {"command": command, "args": (1,), "label": "Valid"}
    for bad in [
        {"args": (object(),)}, {"args": ("a" * 8192,)}, {"title": "a\nb"}, {"label": " "},
        {"label": "é" * 129}, {"title": "é" * 129}, {"key": "é" * 65}, {"key": ""},
        {"tone": "warn"}, {"detail": "é" * 1025}, {"detail": {"name": []}},
        {"detail": {"x": float("nan")}}, {"detail": {"": 0}}, {"detail": {"x": "é" * 257}},
        {"detail": {str(i): i for i in range(13)}}, {"detail": {str(i): "x"*512 for i in range(4)}},
    ]:
        with pytest.raises(ValueError):
            turn.propose(**{**good, **bad})
    card = turn.propose(**good, key="first")
    with pytest.raises(ValueError, match="original turn"):
        _turn(app)._output._append(card)
    output = turn._output
    with pytest.raises(TypeError, match=r"turn.status\(\).*turn.source\(\).*without yield"):
        output._append(None)
    output._append(card)
    with pytest.raises(ValueError, match="distinct"):
        output._append(card)
    for _ in range(MAX_PROPOSALS-1):
        output._append(turn.propose(**good))
    with pytest.raises(ValueError, match="eight"):
        output._append(turn.propose(**good))


def test_island_command_cannot_be_proposed_even_when_the_block_is_live(mount):
    app, ops = mount("""
        import palier as p
        bot = p.chat(key="assistant")
        @bot.block
        def local():
            global inside
            @p.command
            def inside(): pass
        @bot.on_message()
        def reply(turn):
            if turn.text == "offer":
                return turn.propose("Not allowed", command=inside)
            return turn.block(local)
    """)
    _request(app, text="mount")
    assert "inside" in _chat(app).view.handler.__globals__
    _request(app, text="offer")
    assert _chat(app).exchange.status == "failed" and not _cards(ops)


def test_full_session_refuses_new_proposals_without_evicting_cleared_decisions(mount, monkeypatch):
    monkeypatch.setattr("palier.ui._chat_actions.MAX_RECEIPTS", 1)
    app, ops = mount(_SIMPLE)
    _request(app, text="first")
    receipt, = _chat(app).exchange.actions.values()
    _decide(app, _cards(ops)[0], "reject")
    _request(app, "clear")
    assert receipt.pending is receipt.emit is None and not receipt.card
    ops.clear()
    _request(app, text="second")
    assert _chat(app).exchange.status == "failed" and not _cards(ops)
    assert list(app.screen.chat.journal.records.values()) == [receipt]
    assert receipt.status == "rejected"


def test_retry_cannot_multiply_the_logical_turn_budget(mount):
    app, ops = mount("""
        import palier as p
        bot = p.chat(key="assistant")
        @p.command
        def noop(): pass
        @bot.on_message()
        def answer(turn):
            if "actions" in turn.messages[-1]:
                yield turn.propose("New", key="extra", command=noop)
            else:
                for i in range(8):
                    yield turn.propose("Save", key=str(i), command=noop)
    """)
    _request(app, text="first")
    old = _cards(ops)
    _request(app, "regenerate", run=old[0]["run"])
    assert _chat(app).exchange.status == "failed"
    again = _cards(ops)[8:]
    assert [c["proposal_id"] for c in again] == [c["proposal_id"] for c in old]
    assert len(again) == MAX_PROPOSALS and all(c["status"] == "expired" for c in again)


def test_keyboard_confirmation_prepared_before_command_disposal_cannot_write(mount, tmp_path):
    app, ops = mount("""
        from pathlib import Path
        import palier as p
        bot = p.chat(key="assistant")
        opened = p.toggle("Open", True, key="open")
        @p.view
        def page():
            if opened():
                global write
                @p.command
                def write():
                    Path(__file__).with_suffix(".written").touch()
        @bot.on_message()
        def answer(turn):
            return turn.propose("Save", command=write)
    """)
    _request(app, text="offer")
    payload = _decision(_cards(ops)[0])
    approve = app.prepare(payload, intent="confirm")
    # Between validation and dispatch the owner has gone, but the normal
    # session flush that publishes expiry has not run yet.
    _chat(app).view.handler.__globals__["opened"].set(False)
    app.update(approve)
    assert _events(ops)[-1]["status"] == "expired"
    assert not (tmp_path / "app.written").exists()


def test_application_export_does_not_invoke_provider_or_include_live_actions():
    script = Path(__file__).resolve().parents[1] / "examples/reactive/chat_actions.py"
    doc, _ = export_html(script.read_text(), str(script), strict=True)
    assert "Workshop assistant" in doc and "Confirmed" in doc
    assert "Cancel booking" not in doc and "proposal_id" not in doc
