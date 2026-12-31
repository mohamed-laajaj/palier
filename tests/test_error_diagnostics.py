"""One failure, one incident: a reference for the visitor, a line and a count for the operator."""

import re
import sys
import textwrap
import threading
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from palier import diagnostics
from palier.diagnostics import ContainedError, Journal, observing, trace
from palier.export import export_html
from palier.ui.session import Program
from palier.worker import Runner
from test_chat_actions import _cards, _decide
from test_chat_foundations import _events, _request
from test_error_privacy import (  # noqa: F401
    MOUNTS,
    PRIVATE,
    READ,
    SOURCE,
    click,
    fixed,
    leaves,
    texts,
    vault,
)

REFERENCE = re.compile(r"\bE-[0-9A-F]{8}\b")


def test_recursive_cause_is_finite():
    wrapper = ContainedError()
    wrapper.__cause__ = wrapper
    assert trace(wrapper).line == "ContainedError from ContainedError"


@pytest.fixture
def visit(tmp_path, monkeypatch, vault):  # noqa: F811 - the shared fixture
    """Run sessions as the worker does: same observer, same journal, frames as they leave."""
    monkeypatch.syspath_prepend(tmp_path)
    runners, scopes = [], []

    def start(source, journal=None, *, settle=True):
        path, frames = tmp_path / "app.py", []
        path.write_text(SOURCE + textwrap.dedent(source), encoding="utf-8")
        runner = Runner("synthetic", Program.load(path), SimpleNamespace(send=lambda op, _: frames.append(op) or 0),
                        journal=journal or Journal())
        runners.append(runner)
        scopes.append(observing(runner._observe))
        scopes[-1].__enter__()
        runner.session.run()
        if settle:
            runner.session.settle()
        return runner.session, frames

    yield start
    for scope in reversed(scopes):
        scope.__exit__(None, None, None)
    for runner in runners:
        runner.session.close()


@pytest.fixture
def journal(capfd, tmp_path):
    """The lines written since the last call. None can hold a message or a private folder."""
    def read():
        written = capfd.readouterr().err
        assert PRIVATE not in written and str(tmp_path) not in written and "Traceback" not in written
        return [line.removeprefix("palier: ") for line in written.splitlines()]
    return read


def incidents(frames):
    return [op for op in frames if op["op"] == "app_error"]


def told(frames):
    """Every reference that a visitor can read, wherever it is shown."""
    return set(REFERENCE.findall(repr([op for op in frames if op["op"] != "app_error"])))


COMMAND = "@p.command\n{0}def act(): vault.fail()\np.button('Act', command=act, key='act')"
SURFACES = {
    **MOUNTS,
    "command": COMMAND.format(""),
    "async command": COMMAND.format("async "),
    "navigation during a command": """
def first():
    @p.command
    async def act():
        await asyncio.to_thread(vault.release.wait, 5)
        vault.fail()
    p.button("Act", command=act, key="act")
p.navigation({"First": first, "Second": lambda: p.text("Second")})""",
}


@pytest.mark.parametrize("name", SURFACES)
def test_each_failure_is_told_written_and_counted_once(visit, journal, vault, name):  # noqa: F811
    app, frames = visit(SURFACES[name])
    if "command" in name:
        assert not incidents(frames) and not told(frames)
        app.update(app.prepare({"k:act": True}, intent="click"))
        if name.startswith("navigation"):
            tabs = next(op["id"] for op in frames if op.get("kind") == "tabs")
            app.update(app.prepare({tabs: 1}))
        vault.release.set()
        app.settle()
    [incident], [line] = incidents(frames), journal()
    assert told(frames) == {incident["reference"]}
    assert line == f"{incident['reference']} {incident['line']}"
    kind = "SystemExit" if name == "exit" else "ValueError"
    assert incident["line"].startswith(f"{kind} at test_error_privacy.py:") and " in fail" in line
    # The application gave vault.fail itself to Palier: there is no caller to name.
    assert ("called at app.py:" in line) is (name not in ("formula", "formula chain", "page"))
    assert set(incident) == {"op", "sid", "reference", "line"}


def test_chat_answer_block_and_proposal_quote_their_own_line(visit, journal):
    app, frames = visit("""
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
    end, lines = _events(frames)[-1], journal()
    assert end["status"] == "failed" and [end["reference"]] == [line.split()[0] for line in lines]
    assert lines[0].endswith(" in reply")
    _request(app, text="block")
    [line] = journal()
    assert REFERENCE.findall(leaves(frames)[-1]) == [line.split()[0]] and line.endswith(" in report")
    _request(app, text="offer")
    _decide(app, _cards(frames)[-1])
    decisions = [e for e in _events(frames) if e["op"] == "chat_decision"]
    [line] = journal()
    assert "reference" not in decisions[0] and decisions[-1]["reference"] == line.split()[0]
    assert line.endswith(" in write") and len(incidents(frames)) == 3


def test_a_read_shown_in_several_places_is_one_incident(visit, journal):
    _, frames = visit(READ.format("async ") + """
p.text(rows)
p.metric("Rows", rows)
p.text(p.derived(lambda: f"Rows {rows()}"))
p.text(p.derived(lambda: f"State: {rows.error()}"))""")
    assert len({op["id"] for op in frames if op.get("kind") == "error"}) == 3
    [incident] = incidents(frames)
    assert told(frames) == {incident["reference"]} and len(journal()) == 1
    assert REFERENCE.search(texts(frames)[-1])


@pytest.mark.parametrize("prefix", ["", "async "])
def test_raising_the_same_exception_again_is_a_new_incident(visit, journal, prefix):
    app, frames = visit(f"""
issue = ValueError("private")
@p.command
{prefix}def act(): raise issue
p.button("Act", command=act, key="act")""")
    for count in range(1, 4):
        app.update(app.prepare({"k:act": True}, intent=str(count)))
        app.settle()
        assert len(incidents(frames)) == count
    assert len(told(frames)) == len(journal()) == 1


@pytest.mark.parametrize("where", ["mount", "formula", "sync", "async"])
def test_an_application_abort_also_leaves_a_neutral_reference(visit, journal, where, vault):  # noqa: F811
    vault.PRIVATE = PRIVATE
    source = "class Abort(BaseException): pass\n"
    if where == "mount":
        source += "raise Abort(vault.PRIVATE)"
    elif where == "formula":
        source += """
level = p.slider("Level", 0, 9, 0, key="level")
@p.derived
def total():
    if level(): raise SystemExit(vault.PRIVATE)
    return 0
p.text(total)"""
    else:
        command = COMMAND.format("async " if where == "async" else "")
        source += command.replace("vault.fail()", "raise Abort(vault.PRIVATE)")
    app, frames = visit(source)
    if where == "formula":
        app.update(app.prepare({"k:level": 1}))
    elif where != "mount":
        click(app)
    [line], [incident] = journal(), incidents(frames)
    assert ("SystemExit" if where == "formula" else "Abort") in line
    assert PRIVATE not in repr(frames) and told(frames) == {incident["reference"]}


def test_a_repeated_failure_is_counted_each_time_but_not_written_each_time(visit, journal, monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(diagnostics, "monotonic", lambda: clock.now)
    app, frames = visit("""
level = p.slider("Level", 0, 100, 1, key="level")
def broken(): vault.fail(ValueError if level() else KeyError)
p.text(p.derived(broken))""")
    for value in range(2, 22):
        app.update(app.prepare({"k:level": value}))
    assert len(incidents(frames)) == 21 and len(told(frames)) == 1
    [first] = journal()
    clock.now += diagnostics.QUIET_SECONDS
    app.update(app.prepare({"k:level": 50}))
    assert journal() == [f"{first} (20 more since the last line)"]
    app.update(app.prepare({"k:level": 0}))  # Another reason at the same place is not a repeat.
    [other] = journal()
    assert "KeyError" in other and other.split()[0] != first.split()[0]


def test_the_journal_forgets_the_oldest_places(capfd):
    journal = Journal()
    for i in range(diagnostics.MAX_PLACES + 1):
        journal.record(f"E-{i:08X}", "ValueError")
    capfd.readouterr()
    journal.record(f"E-{1:08X}", "ValueError")
    assert not capfd.readouterr().err
    journal.record(f"E-{0:08X}", "ValueError")
    assert capfd.readouterr().err == "palier: E-00000000 ValueError\n"
    assert len(journal._places) == diagnostics.MAX_PLACES


def test_a_closed_journal_does_not_stop_the_session(visit, monkeypatch):
    monkeypatch.setattr(sys, "stderr", SimpleNamespace(write=lambda _: (_ for _ in ()).throw(BrokenPipeError())))
    _, frames = visit("p.text('Healthy sibling')\n" + MOUNTS["formula"])
    assert len(incidents(frames)) == 1 and "Healthy sibling" in texts(frames)


def test_a_failure_handled_by_the_application_is_no_incident(visit, journal):
    _, frames = visit("""
def safe():
    try:
        vault.fail()
    except ValueError:
        return "No data"
p.text(p.derived(safe))""")
    assert texts(frames) == ["No data"]
    assert not incidents(frames) and not journal() and not told(frames)


def test_a_failed_read_that_nobody_waits_for_is_no_incident(visit, journal, vault):  # noqa: F811
    vault.raised = threading.Event()
    app, frames = visit("""
item = p.slider("Item", 0, 9, 0, key="item")
@p.query(inputs={"item": item})
def rows(item):
    if item == 1:
        vault.entered.set()
        vault.release.wait(5)
        vault.raised.set()
        vault.fail()
    return item
p.text(p.derived(lambda: f"Rows {rows()}"))""")
    app.update(app.prepare({"k:item": 1}))
    assert vault.entered.wait(3)
    app.update(app.prepare({"k:item": 2}))
    vault.release.set()
    assert vault.raised.wait(3)
    app.settle()
    assert texts(frames)[-1] == "Rows 2"
    assert not incidents(frames) and not journal() and not told(frames)


@pytest.mark.parametrize(("prefix", "advice"), [("", "This value is pending."), ("async ", "Bind it to button args=.")])
def test_a_refusal_from_palier_stays_readable_and_is_no_incident(visit, journal, vault, prefix, advice):  # noqa: F811
    app, frames = visit(f"""
@p.query
async def rows(): await asyncio.to_thread(vault.release.wait, 5)
@p.command
{prefix}def act(): rows()
p.text(rows)
p.button("Act", command=act, key="act")""", settle=False)
    app.update(app.prepare({"k:act": True}, intent="click"))
    vault.release.set()
    app.settle()
    [error] = {op["props"]["error"] for op in frames if op.get("id") == "k:act" and op["props"].get("error")}
    assert error.endswith(advice) and not told(frames)
    assert not incidents(frames) and not journal()


def test_a_place_keeps_its_reference_in_every_session(visit, journal):
    source, shared = "p.text(p.derived(vault.fail))\np.text(p.derived(lambda: 1 / 0))", Journal()
    (_, first), (_, second) = visit(source, shared), visit(source, shared)
    assert told(first) == told(second) and len(told(first)) == 2
    assert len(incidents(first)) == len(incidents(second)) == 2 and len(journal()) == 2


@dataclass(frozen=True)
class Rejected(Exception):
    """An application's exception can refuse the attributes that Palier would like to set."""

    code: str


class Uncopyable(Exception):
    def __copy__(self):
        raise TypeError("not copyable")


@pytest.mark.parametrize("kind", [Rejected, Uncopyable])
@pytest.mark.parametrize("prefix", ["", "async "], ids=["thread", "async"])
def test_exceptions_that_resist_are_still_reported(visit, journal, vault, monkeypatch, kind, prefix):  # noqa: F811
    monkeypatch.setattr(vault, "kind", kind, raising=False)
    _, frames = visit(f"""
@p.query
{prefix}def rows(): vault.fail(vault.kind)
total = p.derived(rows)
p.text(total)
p.text(p.derived(lambda: f"Total {{total()}}"))""")
    assert len(leaves(frames)) >= 2 and {fixed(body) for body in leaves(frames)} == {"This content could not be loaded."}
    [incident], [line] = incidents(frames), journal()
    assert told(frames) == {incident["reference"]} and f" {kind.__name__} at " in line


def failed(action):
    try:
        action()
    except BaseException as exc:  # noqa: BLE001 - the subject of these tests
        return trace(exc)
    raise AssertionError("Nothing was raised.")


def test_the_line_names_causes_groups_and_the_library_that_raised():
    def translated():
        try:
            raise LookupError(PRIVATE)
        except LookupError as exc:
            raise RuntimeError(PRIVATE) from exc

    def several():
        raise ExceptionGroup(PRIVATE, [ValueError(PRIVATE), KeyError(PRIVATE), ValueError(PRIVATE)])

    here = r"test_error_diagnostics\.py:\d+"
    assert re.fullmatch(rf"RuntimeError from LookupError at {here} in translated, called at {here} in failed",
                        failed(translated).line)
    assert failed(several).line.startswith("ExceptionGroup[KeyError, ValueError] at ")
    library = failed(lambda: textwrap.dedent(7)).line
    assert re.match(rf"\w+ at {here} in <lambda> \(raised at \S+\.py:\d+\)", library), library


def test_reference_does_not_depend_on_the_private_message():
    def reject(message):
        raise ValueError(message)

    assert len({failed(lambda value=value: reject(value)).reference for value in ("one", "two")}) == 1


def test_an_exception_without_a_position_says_where_it_is_shown(visit, journal, tmp_path):
    duckdb = pytest.importorskip("duckdb")
    pytest.importorskip("polars")
    with duckdb.connect(str(tmp_path / "d.db")) as db:
        db.execute("CREATE TABLE raw(label VARCHAR)")
        db.execute("INSERT INTO raw VALUES (?)", [PRIVATE])
        db.execute("CREATE VIEW sales AS SELECT CAST(label AS INTEGER) AS amount FROM raw")
    (tmp_path / "palier.toml").write_text('[warehouses.sales]\ndriver="duckdb"\ndatabase="d.db"\ntable="sales"\n')
    _, frames = visit("\n\np.metric('Total', p.data('sales').sum('amount'))")
    [incident], [line] = incidents(frames), journal()
    assert "ConversionException" in line and line.endswith(", shown at app.py:4")
    assert told(frames) == {incident["reference"]}


def test_a_script_that_does_not_compile_is_located(visit, journal):
    _, frames = visit("total = (\n")
    [incident], [line] = incidents(frames), journal()
    assert incident["line"] == "SyntaxError at app.py:2" and told(frames) == {line.split()[0]}


def test_an_exported_reference_leads_to_a_line(tmp_path, vault, journal):  # noqa: F811
    report, _ = export_html(SOURCE + READ.format("async ") + "p.text(p.derived(lambda: rows.error()))",
                            path=str(tmp_path / "app.py"))
    [line] = journal()
    assert set(REFERENCE.findall(report)) == {line.split()[0]} and PRIVATE not in report


def test_two_completed_jobs_keep_their_own_incidents_even_with_one_exception(journal):
    issue = ValueError(PRIVATE)

    def finish(where):
        try:
            if where == "first":
                raise issue
            raise issue
        except ValueError as exc:
            return diagnostics.contain(exc)

    first, second = finish("first"), finish("second")
    assert first.__cause__ is second.__cause__ is issue
    with observing(lambda error, _: diagnostics.claim(error)):
        diagnostics.report(first)
        assert trace(first).claimed and not trace(second).claimed
        diagnostics.report(second)
    assert trace(second).claimed and trace(first).reference != trace(second).reference
    assert not journal()


def test_export_keeps_both_references_when_a_later_read_raises_the_same_object(tmp_path, journal):
    report, _ = export_html("""
import palier as p
issue = ValueError("private")
@p.query
def first(): raise issue
@p.query(inputs={"known": first.error})
def second(known):
    if known: raise issue
    return 0
p.text(p.derived(lambda: first.error() or "Waiting"))
p.text(p.derived(lambda: second.error() or "Waiting"))
""", path=str(tmp_path / "app.py"))
    refs = set(REFERENCE.findall(report))
    assert len(refs) == 2 and refs == {line.split()[0] for line in journal()}


def test_exit_during_background_delivery_replaces_the_aborted_view(visit, journal, vault):  # noqa: F811
    session, frames = visit("""
@p.query
async def rows():
    await asyncio.to_thread(vault.release.wait, 5)
    return 17
@p.derived
def total():
    if rows() == 17: raise SystemExit("stop")
    return 0
p.text(total)
p.text("Before")
""", settle=False)
    assert "Before" in texts(frames)
    vault.release.set()
    session.settle()
    [line], [incident] = journal(), incidents(frames)
    assert "SystemExit" in line and told(frames) == {incident["reference"]}


def test_each_formula_keeps_its_incident_when_the_exception_is_reused(visit, journal):
    _, frames = visit("""
issue = ValueError("private")
@p.derived
def first(): raise issue
@p.derived
def second(): raise issue
p.text(first)
p.text(second)
p.text(first)""")
    first, second = [line.split()[0] for line in journal()]
    assert first != second and len(incidents(frames)) == 2
    assert [REFERENCE.search(repr(op))[0] for op in frames if op.get("kind") == "error"] == [first, second, first]


def test_background_reconciliation_retires_an_aborted_view(visit, journal, tmp_path, vault):  # noqa: F811
    import pyarrow as pa
    import pyarrow.parquet as pq

    data = tmp_path / "sales.parquet"
    (tmp_path / "palier.toml").write_text('[sources]\nsales="sales.parquet"\n')
    pq.write_table(pa.table({"price": [4, 6]}), data)
    app, frames = visit("""
count = p.data("sales").count()
@p.derived
def total():
    if not count(): vault.fail(SystemExit)
    return count()
p.text(total)
@p.query
async def rows():
    await asyncio.to_thread(vault.release.wait, 5)
    return 17
p.text(rows)
p.slider("Level", 0, 9, 0, key="level")""", settle=False)
    assert "k:level" in app.screen.controls
    pq.write_table(pa.table({"price": pa.array([], type=pa.int64())}), data)
    vault.release.set()
    app.settle()
    [line], [incident] = journal(), incidents(frames)
    assert not app.screen.controls and told(frames) == {incident["reference"]}
    assert "SystemExit" in line and PRIVATE not in repr(frames)


@pytest.mark.parametrize("route", ["chat", "resume", "paused"])
def test_wakeups_contain_application_exit(visit, journal, monkeypatch, route):
    app, frames = visit('bot = p.chat(key="assistant")\np.text("Before")')

    def abort():
        raise SystemExit(PRIVATE)

    if route == "chat":
        monkeypatch.setattr(app.screen.chat, "commit", abort)
        app.mount_blocks()
    else:
        app.screen.jobs.paused.append(abort)
        if route == "paused":
            app.run()
        else:
            app.resume({})
    [line], [incident] = journal(), incidents(frames)
    assert "SystemExit" in line and told(frames) == {incident["reference"]}
    assert PRIVATE not in repr(frames)


def test_reused_exception_keeps_the_cause_of_the_committed_signal():
    import palier as p
    from palier.reactive import Runtime

    runtime, issue = Runtime(), ValueError(PRIVATE)
    with runtime.mount():
        level, bound = p.state(0), p.state(0)

        @p.derived
        def quote():
            if level():
                raise issue from TimeoutError()
            raise issue from LookupError()

        @p.derived
        def domain():
            with pytest.raises(ValueError):
                quote()
            return level()

        def validate(value, old):
            if value:
                raise RuntimeError("rejected revision")
            return value

        runtime.constrain(bound, domain, validate)
    try:
        with pytest.raises(RuntimeError, match="rejected revision"):
            level.set(1)
        with pytest.raises(ValueError) as failed:
            quote.peek()
        assert level.peek() == 0 and isinstance(failed.value.__cause__, LookupError)
    finally:
        runtime.close()


@pytest.mark.parametrize("adapters", [0, 1, 3])
def test_frozen_cause_keeps_diagnostics_but_not_the_providers_locals(monkeypatch, adapters):
    import gc
    import weakref

    import palier as p
    from palier.reactive import Runtime

    class Payload:
        pass

    def provider():
        payload = Payload()
        refs.append(weakref.ref(payload))
        raise LookupError("unavailable")

    monkeypatch.setenv("PALIER_INSPECT", "1")
    runtime, refs = Runtime(), []
    try:
        with runtime.mount():
            @p.derived
            def quote():
                try:
                    provider()
                except LookupError as exc:
                    raise ValueError("failed") from exc

            with pytest.raises(ValueError) as failed:
                quote.peek()
            cause = failed.value.__cause__
            assert isinstance(cause, LookupError) and cause.args == ("unavailable",)
            assert "in provider" in trace(failed.value).detail

            def read_price(depth):
                if not depth:
                    return quote()
                try:
                    return read_price(depth - 1)
                except ValueError as exc:
                    raise ValueError("adapter failed") from exc

            @p.derived
            def invoice():
                try:
                    return read_price(adapters)
                except ValueError as exc:
                    raise RuntimeError("no price") from exc

            with pytest.raises(RuntimeError) as translated:
                invoice.peek()
            detail = trace(translated.value).detail
            assert detail.count("in provider") == 1
            assert "in invoice" in detail
            assert detail.count("ValueError: adapter failed") == adapters
            gc.collect()
            assert refs[0]() is None
            assert cause.__traceback__ is None
    finally:
        runtime.close()


def test_inspection_keeps_the_cause_of_a_group_member_next_to_a_frozen_failure(monkeypatch):
    from palier.diagnostics import follow, freeze_failure

    monkeypatch.setenv("PALIER_INSPECT", "1")
    try:
        raise LookupError("original price")
    except LookupError as source:
        price = follow(LookupError(), freeze_failure(source), None)
    try:
        try:
            raise KeyError("original unit")
        except KeyError as unit:
            raise ValueError("invalid unit") from unit
    except ValueError as member:
        group = ExceptionGroup("invalid quote", [member])
        group.__cause__ = price
    detail = trace(group).detail
    for message in ("original price", "original unit", "invalid unit"):
        assert detail.count(message) >= 1


def test_sync_queries_capture_their_failure_before_thread_handoff(visit, journal):
    _, frames = visit("""
issue = ValueError("private")
@p.query
def first(): raise issue
@p.query
def second(): raise issue
p.text(first)
p.text(second)""")
    lines = journal()
    assert len(incidents(frames)) == len(told(frames)) == len(lines) == 2
    assert {line.split()[-1] for line in lines} == {"first", "second"}
