"""A visitor never receives the text of an exception, whatever path it takes to the screen."""

import json
import re
import sys
import threading
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from palier.diagnostics import (
    ContainedError,
    Journal,
    contain,
    observing,
    public_message,
)
from palier.export import ExportScriptError, export_html
from palier.reactive import ReactiveError
from palier.ui.session import Program, ReactiveSession
from test_chat_actions import _cards, _decide
from test_chat_foundations import _events, _request

PRIVATE = "PRIVATE-VALUE-7F3A"
NEUTRAL = "This content could not be loaded."
SOURCE = "import asyncio, palier as p, _vault as vault\n"
REFERENCE = re.compile(r" (?:Reference:|Référence :) E-[0-9A-F]{8}\b")


@pytest.fixture
def vault(monkeypatch):
    """The private value never appears in an application's source."""
    def fail(kind=ValueError):
        raise kind("refused for " + PRIVATE)

    store = SimpleNamespace(fail=fail, entered=threading.Event(), release=threading.Event())
    monkeypatch.setitem(sys.modules, "_vault", store)
    yield store
    store.release.set()


@pytest.fixture
def visit(mount, vault):
    """Return the session and the operations exactly as they leave for the visitor."""
    def start(source, **options):
        published = []
        app, _ = mount(SOURCE + source, publish=published.append, **options)
        app.settle()
        return app, published
    return start


def click(app, key="act"):
    app.update(app.prepare({"k:" + key: True}, intent="click"))
    app.settle()


def leaves(ops):
    return [op["props"]["body"] for op in ops if op.get("kind") == "error"]


def texts(ops):
    return [op["props"]["body"] for op in ops if op.get("kind") == "text"]


def fixed(text):
    """The text without the one reference that a visitor can quote."""
    text, references = REFERENCE.subn("", text)
    assert references == 1, text
    return text


def assert_private(ops, causes):
    assert PRIVATE not in repr(ops)
    assert PRIVATE in str(causes[-1][1]), "The operator's side must still know the cause."


READ = "@p.query\n{0}def rows(): vault.fail()\n"
MOUNTS = {
    "script": "vault.fail()",
    "exit": "vault.fail(SystemExit)",
    "formula": "p.text(p.derived(vault.fail))",
    "formula chain": "a = p.derived(vault.fail)\np.text(p.derived(lambda: f'Total {a()}'))",
    "view": "@p.view\ndef panel(): vault.fail()",
    "page": "p.navigation({'Home': vault.fail})",
    "thread read": READ.format("") + "p.text(rows)",
    "async read": READ.format("async ") + "p.text(p.derived(lambda: f'Rows {rows()}'))",
    "stream": "@p.stream\nasync def rows():\n    yield 1\n    vault.fail()\np.text(rows)",
}


@pytest.mark.parametrize("locale", ["en", "fr"])
@pytest.mark.parametrize("source", MOUNTS.values(), ids=MOUNTS)
def test_failed_content_is_replaced_by_fixed_text(visit, causes, tmp_path, source, locale):
    (tmp_path / "palier.toml").write_text(f'[ui]\nlocale = "{locale}"\n')
    _, ops = visit(source)
    assert_private(ops, causes)
    assert fixed(leaves(ops)[-1]) == (NEUTRAL if locale == "en" else "Ce contenu n’a pas pu être chargé.")


ERROR_SIGNAL = "p.text(p.derived(lambda: f'State: {rows.error()}'))"
PROPAGATED = {
    "error signal": ERROR_SIGNAL,
    "caught by a formula": """
def safe():
    try:
        return rows()
    except RuntimeError as exc:
        return f"State: {exc}"
p.text(p.derived(safe))""",
    "raised again": """
def label():
    try:
        return rows()
    except RuntimeError as exc:
        raise KeyError(f"State: {exc}") from exc
p.text(p.derived(label))""",
}


@pytest.mark.parametrize("source", PROPAGATED.values(), ids=PROPAGATED)
def test_a_failed_read_carries_no_private_text_into_other_strings(visit, source):
    _, ops = visit(READ.format("async ") + source)
    assert PRIVATE not in repr(ops)
    shown = (texts(ops) + leaves(ops))[-1]
    # An application that handled the failure itself has no journal line to quote.
    assert shown == f"State: {NEUTRAL}" or fixed(shown) in (f"State: {NEUTRAL}", NEUTRAL)


def test_application_can_still_tell_failures_apart_on_the_server(visit):
    _, ops = visit(READ.format("async ") + """
def label():
    try:
        return rows()
    except RuntimeError as exc:
        return "Closed" if isinstance(exc.__cause__, ValueError) else "Unknown"
p.text(p.derived(label))""")
    assert texts(ops)[-1] == "Closed"


@pytest.mark.parametrize(("kind", "told"), [("ValueError", "Command failed."), ("TimeoutError", "Outcome unknown.")])
@pytest.mark.parametrize("prefix", ["", "async "], ids=["sync", "async"])
def test_command_button_states_the_outcome_only(visit, causes, prefix, kind, told):
    app, ops = visit(f"@p.command\n{prefix}def act(): vault.fail({kind})\np.button('Act', command=act, key='act')")
    click(app)
    assert_private(ops, causes)
    button = [op["props"] for op in ops if op.get("id") == "k:act"][-1]
    assert fixed(button["error"]) == told and not button["pending"] and not button["disabled"]


def test_command_cannot_forward_the_text_of_a_failed_read(visit):
    app, ops = visit(READ.format("async ") + """
@p.command
async def act():
    try:
        rows()
    except RuntimeError as exc:
        return f"State: {exc}"
p.text(p.derived(lambda: act.result() or "Idle"))
p.text(rows)
p.button("Act", command=act, key="act")""")
    click(app)
    assert texts(ops)[-1] == f"State: {NEUTRAL}" and PRIVATE not in repr(ops)


def test_late_completion_notice_does_not_quote_the_exception(visit, vault, causes):
    app, ops = visit("""
def first():
    @p.command
    async def act():
        vault.entered.set()
        await asyncio.to_thread(vault.release.wait, 5)
        vault.fail()
    p.button("Act", command=act, key="act")
p.navigation({"First": first, "Second": lambda: p.text("Second")})""")
    app.update(app.prepare({"k:act": True}, intent="click"))
    assert vault.entered.wait(3)
    app.update(app.prepare({next(op["id"] for op in ops if op.get("kind") == "tabs"): 1}))
    vault.release.set()
    app.settle()
    assert_private(ops, causes)
    assert [fixed(op["body"]) for op in ops if op["op"] == "toast"] == ["Command failed."]


def test_chat_answer_block_and_proposal_stay_neutral(visit, causes):
    app, ops = visit("""
@p.command
def write(): vault.fail()
bot = p.chat(key="assistant")
@bot.block
def report(): vault.fail()
@bot.on_message()
def reply(turn):
    if turn.text == "answer":
        vault.fail()
    yield turn.block(report) if turn.text == "block" else turn.propose("Write", command=write, key="w")""")
    _request(app, text="answer")
    assert _events(ops)[-1]["status"] == "failed" and PRIVATE not in repr(ops)
    _request(app, text="block")
    assert [fixed(body) for body in leaves(ops)] == [NEUTRAL]
    assert_private(ops, causes)
    causes.clear()
    _request(app, text="offer")
    _decide(app, _cards(ops)[-1])
    assert [e["status"] for e in _events(ops) if e["op"] == "chat_decision"] == ["running", "failed"]
    assert_private(ops, causes)


def test_sql_driver_message_can_hold_a_row_value(visit, causes, tmp_path):
    duckdb = pytest.importorskip("duckdb")
    pytest.importorskip("polars")
    with duckdb.connect(str(tmp_path / "d.db")) as db:
        db.execute("CREATE TABLE raw(label VARCHAR)")
        db.execute("INSERT INTO raw VALUES (?)", [PRIVATE])
        db.execute("CREATE VIEW sales AS SELECT CAST(label AS INTEGER) AS amount FROM raw")
    (tmp_path / "palier.toml").write_text('[warehouses.sales]\ndriver="duckdb"\ndatabase="d.db"\ntable="sales"\n')
    _, ops = visit("p.metric('Total', p.data('sales').sum('amount'))")
    assert_private(ops, causes)


def test_source_that_does_not_compile_is_not_described(tmp_path):
    path, ops = tmp_path / f"{PRIVATE}.py", []
    path.write_text("total = (\n")
    app = ReactiveSession(Program.load(path), ops.append)
    app.run()
    assert fixed(*leaves(ops)) == NEUTRAL and PRIVATE not in repr(ops)
    assert isinstance(app.program.error, SyntaxError) and app.program.error.lineno == 1
    app.close()


@pytest.mark.parametrize("source", [MOUNTS["formula"], MOUNTS["async read"]])
def test_inspector_frames_are_no_exception(visit, source):
    app, ops = visit(source, inspect=True)
    assert fixed(leaves(ops)[-1]) == NEUTRAL and PRIVATE not in repr(ops) + json.dumps(app.stats())


def test_only_fixed_refusals_are_published():
    from palier.ui.query import QueryUnavailable

    refusal = QueryUnavailable(PRIVATE)
    assert "args=" in public_message(refusal) and PRIVATE not in str(refusal) + public_message(refusal)
    assert contain(refusal) is refusal and isinstance(refusal, ReactiveError)
    # The same family raised by an application is an ordinary exception.
    assert fixed(public_message(ReactiveError(PRIVATE))) == NEUTRAL


def test_contained_failure_keeps_its_cause_but_no_frames():
    try:
        try:
            raise LookupError(PRIVATE)
        except LookupError as inner:
            raise ExceptionGroup("several", [ValueError(PRIVATE)]) from inner
    except ExceptionGroup as exc:
        failure = contain(exc)
        assert failure.__cause__ is exc and exc.__traceback__ is None
        assert exc.__cause__.__traceback__ is None
    assert isinstance(failure, ContainedError) and isinstance(failure, RuntimeError)
    assert PRIVATE not in str(failure)


def test_uncontained_failure_is_logged_by_position_not_by_message(tmp_path, capfd):
    from palier.worker import Runner

    path = tmp_path / "app.py"
    path.write_text("import palier as p\np.text('ok')\n")

    def broken():
        raise ValueError(PRIVATE)

    sent = []
    pipe = SimpleNamespace(send=lambda op, blob: sent.append(op) or 0)
    runner = Runner("synthetic", Program.load(path), pipe, journal=Journal())
    with observing(runner._observe):
        runner._timed(broken)
    runner.session.close()
    log = capfd.readouterr().err
    assert "ValueError" in log and f"{Path(__file__).name}:" in log and " in broken" in log
    assert PRIVATE not in log + repr(sent) and str(Path(__file__).parent) not in log


def test_export_tells_its_caller_but_not_the_report(tmp_path, vault):
    export = partial(export_html, path=str(tmp_path / "app.py"))
    with pytest.raises(ExportScriptError, match=PRIVATE):
        export(SOURCE + MOUNTS["async read"])
    report, _ = export(SOURCE + READ.format("async ") + ERROR_SIGNAL)
    assert f"State: {NEUTRAL}" in report and PRIVATE not in report


def test_reservation_conflict_is_a_result_written_for_the_screen(tmp_path):
    example = Path(__file__).parents[1] / "examples/reactive/reservations.py"
    path = tmp_path / example.name
    path.write_bytes(example.read_bytes())
    (tmp_path / "palier.toml").write_text('[ui]\nlocale = "en"\n')
    sessions = []
    for _ in range(4):
        ops = []
        session = ReactiveSession(Program.load(path), ops.append)
        session.run()
        session.settle()
        sessions.append((session, ops, next(op["id"] for op in ops if op.get("kind") == "button")))

    def book(index, intent):
        session, ops, button = sessions[index]
        session.update(session.prepare({button: True}, intent=intent))
        session.settle()
        notice = [op["props"] for op in ops if op.get("kind") == "callout"][-1]
        return notice["tone"], notice["body"], [op["props"]["value"] for op in ops if op.get("kind") == "metric"][-1]

    try:
        assert book(0, "a") == ("success", "Python · Seat 1 booked", "19")
        assert book(2, "a") == ("success", "Python · Seat 1 booked", "19")
        tone, message, left = book(1, "b")
        assert (tone, left) == ("error", "19") and "Seat already booked" in message
        tone, message, left = book(1, "a")
        assert (tone, left) == ("error", "19") and "different booking" in message
        session, ops, _ = sessions[3]
        selector = next(op["id"] for op in ops if op.get("kind") == "selectbox")
        session.update(session.prepare({selector: "SQL"}))
        session.settle()
        tone, message, left = book(3, "a")
        assert (tone, left) == ("error", "20") and "different booking" in message
        assert book(1, "c") == ("success", "Python · Seat 2 booked", "18")
    finally:
        for session, _, _ in sessions:
            session.close()
