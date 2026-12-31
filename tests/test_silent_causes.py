"""Failures that already looked right to a visitor, while nobody could learn their cause."""

import asyncio
from contextlib import closing
from importlib import import_module
from types import SimpleNamespace

from palier.diagnostics import Journal, trace
from palier.ui._chat_actions import JournalFull
from palier.ui.remote import RemoteReads
from palier.ui.session import Program, ReactiveSession
from palier.worker import Runner
from test_chat_foundations import _chat, _events, _request
from test_error_diagnostics import incidents, journal, told, visit  # noqa: F401
from test_error_privacy import PRIVATE, fixed, leaves, vault  # noqa: F401


def broken(*_, **__):
    raise PermissionError("refused for " + PRIVATE)


def test_a_failed_table_page_is_neutral_and_reported():
    async def pull(_):
        broken()

    handle = SimpleNamespace(acquire=lambda: True, pull=pull, release=lambda: None, retire=lambda: None)
    sent, seen = [], []
    request = {"op": "page", "stream": "s", "seq": 0, "id": "1", "limit": 5, "offset": 0}
    asyncio.run(RemoteReads(sent.append, lambda error, _: seen.append(error)).serve(request, handle))
    assert [message["params"]["error"] for message in sent] == ["Result unavailable or too large."]
    assert PRIVATE not in repr(sent) and [type(error) for error in seen] == [PermissionError]
    assert sent[0]["params"]["reference"] == trace(seen[0]).reference


CHAT = """
from pathlib import Path
bot = p.chat(key="assistant", store=p.chat_store(Path(__file__).with_suffix(".sqlite3")))
@bot.on_message()
def reply(turn): return "Answer"
"""


def test_a_failed_chat_store_is_reported(visit, journal, monkeypatch):  # noqa: F811
    app, frames = visit(CHAT)
    monkeypatch.setattr(import_module("palier.chat_store")._SQLite, "save", broken)
    _request(app, text="Question")
    [incident], [line] = incidents(frames), journal()
    end = _events(frames)[-1]
    assert (end["op"], end["status"], end["reference"]) == ("chat_end", "failed", incident["reference"])
    assert "PermissionError" in line and PRIVATE not in repr(frames)


def test_a_full_action_journal_is_reported(visit, journal, monkeypatch):  # noqa: F811
    app, frames = visit("""
@p.command
def write(): pass
bot = p.chat(key="assistant")
@bot.on_message()
def reply(turn): yield turn.propose("Write", command=write, key="w")""")

    def full(*_, **__):
        raise JournalFull(PRIVATE)

    monkeypatch.setattr(_chat(app), "consume", full)
    _request(app, text="Question")
    [line] = journal()
    assert "JournalFull" in line and _events(frames)[-1]["reference"] == line.split()[0]


def test_a_stopped_answer_is_no_incident(visit, journal, vault):  # noqa: F811
    app, frames = visit("""
bot = p.chat(key="assistant")
@bot.on_message()
async def reply(turn):
    vault.entered.set()
    yield "Partial"
    await asyncio.sleep(30)""")
    _request(app, text="Question", wait=False)
    assert vault.entered.wait(3)
    chat = _chat(app)
    chat.hub.stop(chat.id, chat.exchange.run)
    app.settle()
    assert _events(frames)[-1]["status"] == "interrupted"
    assert not incidents(frames) and not journal() and not told(frames)


def test_a_failed_chat_dependency_is_reported(visit, journal):  # noqa: F811
    _, frames = visit("""
bot = p.chat(key="assistant")
@bot.on_message(capture={"rows": p.derived(vault.fail)})
def reply(turn, rows): return "Answer\"""")
    assert len(incidents(frames)) == 1 and "ValueError" in journal()[0]


def test_a_screen_that_must_be_replaced_quotes_the_cause(visit, journal):  # noqa: F811
    app, frames = visit("""
show, target = p.toggle("Panel", key="show"), p.state("N")
@p.view
def panel():
    if show():
        target.owner.runtime.constrain(target, p.derived(lambda: ["S"]), lambda *_: vault.fail())""")
    app.update(app.prepare({"k:show": True}))
    [incident], [line] = incidents(frames), journal()
    assert fixed(leaves(frames)[-1]) == "A view could not be committed. Open a new session."
    assert told(frames) == {incident["reference"]} and "ValueError" in line


def test_a_crashed_session_thread_does_not_print_its_message(tmp_path, capfd, monkeypatch):
    path, frames = tmp_path / "app.py", []
    path.write_text("import palier as p\np.text('ok')\n")
    runner = Runner("synthetic", Program.load(path), SimpleNamespace(send=lambda op, _: frames.append(op) or 0),
                    journal=Journal())
    monkeypatch.setattr(runner, "_run", broken)
    runner.start()
    runner.join(5)
    runner.session.close()
    log = capfd.readouterr().err
    assert "PermissionError at test_silent_causes.py:" in log and PRIVATE not in log
    assert "Traceback" not in log and len(incidents(frames)) == 1


def test_a_cancellation_is_an_incident_only_when_nobody_asked_for_it(visit, journal):  # noqa: F811
    _, frames = visit("""
@p.query
async def rows(): raise asyncio.CancelledError
p.text(rows)""")
    [line] = journal()
    assert "CancelledError at app.py:" in line and told(frames) == {line.split()[0]}


def test_a_shared_result_that_cannot_be_copied_keeps_its_reason(tmp_path, causes, vault):  # noqa: F811
    path = tmp_path / "app.py"
    path.write_text("""
import asyncio, threading, palier as p, _vault as vault
@p.query(scope="global")
async def rows():
    await asyncio.to_thread(vault.release.wait, 5)
    return threading.Lock()
p.text(rows)""")
    program, frames = Program.load(path), []
    with closing(ReactiveSession(program, frames.append)) as first, closing(ReactiveSession(program, frames.append)) as second:
        first.run()
        second.run()
        vault.release.set()
        first.settle()
        second.settle()
    assert [str(error) for _, error in causes] == ["A shared query must return a copyable result."] * 2
    assert all(isinstance(error.__cause__, TypeError) for _, error in causes)
    assert [fixed(body) for body in leaves(frames)] == ["This content could not be loaded."] * 2
