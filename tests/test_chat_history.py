"""Lot 4: a stored transcript is a record, not a way to invoke a renderer or a command."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from importlib import import_module

import palier as p
import pytest
from palier.export import export_html
from palier.ui._chat_history import MAX_HIDDEN, PAGE
from palier.ui.chat import MAX_TURNS
from palier.user import UserContext
from test_chat_actions import _cards, _decide, _until
from test_chat_foundations import _chat, _events, _request

SCRIPT = """
from pathlib import Path
import palier as p
path = Path(__file__).with_suffix(".sqlite3")
bot = p.chat("Assistant", key="assistant", attachments=True, store=p.chat_store(path))
"""

ECHO = SCRIPT + """
@bot.on_message()
def echo(turn):
    return "|".join(m["content"] for m in turn.messages if m["role"] == "user")
"""

ACTIONS = SCRIPT + """
@p.command
def change(ctx, private):
    with path.with_suffix(".writes").open("a") as out:
        print(ctx.intent_id, file=out)

@bot.on_message(capture={"secret": p.state("capture-private")})
def answer(turn, secret):
    import pyarrow as pa
    with path.with_suffix(".calls").open("a") as out:
        print(turn.text, file=out)
    if turn.text == "next":
        yield "|".join(a["status"] for m in turn.messages for a in m.get("actions", ()))
        return
    turn.status("temporary-private")
    yield "A"
    yield turn.block(report, rows=turn.snapshot(pa.table({"id": ["arrow-private"]})), summary="One workshop")
    yield turn.propose("Approve", command=change, args=("argument-private",), key="decision",
                       detail={"Places": 6})
    yield turn.propose("Cancel", command=change, args=(secret,), key="other", tone="danger")
    turn.source("Local", detail="Register")
    yield "B"

@bot.block
def report(rows):
    path.with_suffix(".mounted").touch()
    p.table(p.data(rows))
"""


def _directory(app):
    return _chat(app).view.directory.peek()


def _rows(path, query):
    with closing(sqlite3.connect(path)) as db:
        return db.execute(query).fetchall()


def test_history_is_opt_in_and_static_export_never_opens_storage(tmp_path, mount):
    assert {"chat_store", "ChatStore"} <= set(p.__all__)
    script = tmp_path / "app.py"
    doc, _ = export_html(ACTIONS, str(script), strict=True)
    assert "Assistant" in doc and not script.with_suffix(".sqlite3").exists()
    app, _ = mount(ECHO.replace("p.chat_store(path)", "None"))
    _request(app, text="no trace")
    assert _chat(app).view.directory is None
    with pytest.raises(ValueError):
        _request(app, "new")
    assert not script.with_suffix(".sqlite3").exists()
    for name in ("", ":memory:"):
        with pytest.raises(ValueError):
            p.chat_store(name)


def test_restored_projection_has_only_public_evidence_and_no_capabilities(tmp_path, mount):
    app, ops = mount(ACTIONS)
    db = tmp_path / "app.sqlite3"
    _chat(app).view.stage("id", p.UploadedFile("data.csv", "text/csv", b"upload-private"))
    _request(app, text="Original question", files=["id"])
    first, second = _cards(ops)
    _decide(app, first)
    _decide(app, second, "reject")
    thread = _chat(app).thread
    app.close()
    (tmp_path / "app.mounted").unlink()
    assert b"private" not in db.read_bytes()
    assert not any(b"private" in f.read_bytes() for f in tmp_path.glob("app.sqlite3-*"))
    doc, _ = export_html(ACTIONS, str(tmp_path / "app.py"), strict=True)
    assert "Original question" not in doc
    app, ops = mount(ACTIONS)
    chat = _chat(app)
    assert chat.thread == thread and chat.exchange.captured is None and not chat.files
    assert not (tmp_path / "app.mounted").exists()
    assert not chat.hub.live and (tmp_path / "app.calls").read_text().splitlines() == ["Original question"]
    event, = _events(ops)
    record = event["record"]
    assert event["op"] == "chat_restore" and record["historical"]
    assert record["files"] == ["data.csv"] and record["sources"][0]["detail"] == "Register"
    a, block, yes, no, b = record["parts"]
    assert (a, b) == ({"text": "A"}, {"text": "B"})
    assert block["frozen"] and block["summary"] == "One workshop"
    assert (yes["status"], no["status"]) == ("done", "rejected")
    assert "key" not in yes and yes["detail"] == [["Places", "6"]]
    assert chat.messages()[-1]["summaries"] == ("One workshop",)
    with pytest.raises(ValueError, match="Historical"):
        _request(app, "regenerate", run=record["run"])
    with pytest.raises(ValueError):
        _request(app, "confirm", run=record["run"], proposal_id=yes["proposal_id"])
    _request(app, text="next")
    assert "".join(chat.exchange.content) == "done|rejected"
    assert (tmp_path / "app.writes").read_text().splitlines() == [first["proposal_id"]]


def test_fork_copies_only_prefix_with_shared_receipt_and_independent_audit(tmp_path, mount):
    app, ops = mount(ACTIONS)
    _request(app, text="root")
    card = _cards(ops)[0]
    _decide(app, card)
    _request(app, "regenerate", run=card["run"])
    parent, cut = _chat(app).thread, _chat(app).exchange.run
    _request(app, text="excluded suffix")
    _request(app, "branch", thread=parent, run=cut)
    fork = _chat(app)
    assert fork.thread != parent and _directory(app)["parent"] == parent
    assert [e.question for e in fork.entries] == ["root"]
    assert [a.status for a in fork.exchange.actions.values()] == ["done", "expired"]
    with pytest.raises(ValueError):
        _request(app, "confirm", run=cut, proposal_id=card["proposal_id"])
    _request(app, text="next")
    assert "".join(fork.exchange.content) == "done|expired"
    _request(app, "open", thread=parent)
    assert [e.question for e in _chat(app).entries] == ["root", "excluded suffix"]
    _request(app, "delete", thread=parent)
    _request(app, "open", thread=fork.thread)
    assert _directory(app)["parent"] is None
    _request(app, "clear")
    db = tmp_path / "app.sqlite3"
    assert not _rows(db, "SELECT * FROM chat_turns")
    assert not _rows(db, "SELECT * FROM chat_threads")
    rows = dict(_rows(db, "SELECT id,status FROM chat_actions"))
    assert rows[card["proposal_id"]] == "done" and len(rows) == 4
    assert (tmp_path / "app.writes").read_text().splitlines() == [card["proposal_id"]]


def test_running_rows_project_as_interrupted_unknown_and_expired_without_replay(mount, tmp_path):
    app, ops = mount(ACTIONS)
    _request(app, text="unfinished")
    thread = _chat(app).thread
    first, second = _cards(ops)
    app.close()
    # Last committed bytes at a simulated process exit, before either finalization.
    db = tmp_path / "app.sqlite3"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE chat_turns SET status='running'")
        conn.execute("UPDATE chat_actions SET status=CASE WHEN id=? THEN 'running' ELSE 'proposed' END",
                     (first["proposal_id"],))
    app, ops = mount(ACTIONS)
    record = _events(ops)[0]["record"]
    assert record["status"] == "interrupted"
    assert [p["status"] for p in record["parts"] if "proposal_id" in p] == ["unknown", "expired"]
    for proposal in (first, second):
        with pytest.raises(ValueError):
            _request(app, "confirm", run=record["run"], proposal_id=proposal["proposal_id"])
    _request(app, "branch", thread=thread, run=record["run"])
    assert _chat(app).exchange.status == "interrupted"
    assert (tmp_path / "app.calls").read_text().splitlines() == ["unfinished"]
    _request(app, text="next")
    assert "".join(_chat(app).exchange.content) == "unknown|expired"
    assert not (tmp_path / "app.writes").exists()


def test_stream_switches_twice_without_mixing_or_reusing_stop_tokens(mount, tmp_path):
    app, ops = mount(SCRIPT + """
@bot.on_message()
def stream(turn):
    yield "start:" + turn.text
    while not path.with_suffix("." + turn.text).exists():
        if turn.cancel_token.wait(.01):
            return
    yield "end:" + turn.text
""")
    _request(app, text="A", wait=False)
    first, token = _chat(app), _chat(app).id
    _until(app, lambda: first.exchange.content)
    _request(app, "new", wait=False)
    ops.clear()
    _request(app, text="B", wait=False)
    second = _chat(app)
    _until(app, lambda: second.exchange.content)
    assert "start:A" not in json.dumps(_events(ops))
    _request(app, "open", thread=first.thread, wait=False)
    assert first is _chat(app) and token != first.id
    assert _events(ops)[-1]["record"]["status"] == "running"
    first.hub.stop(token, first.exchange.run)
    ops.clear()
    (tmp_path / "app.B").touch()
    _until(app, lambda: second.output is None)
    assert not _events(ops)
    (tmp_path / "app.A").touch()
    app.settle()
    assert "".join(first.exchange.content) == "start:Aend:A" and first.exchange.status == "done"
    assert "end:B" not in json.dumps(_events(ops))
    _request(app, "open", thread=second.thread)
    assert "".join(_chat(app).exchange.content) == "start:Bend:B"
    assert not first.hub._active


def test_principals_scoped_on_every_operation_and_search_is_literal(mount, tmp_path):
    alice, ops = mount(ACTIONS, user=UserContext(True, "alice"))
    _request(alice, text="Été_100% ' OR 1=1 --")
    target = _chat(alice)
    _request(alice, "rename", thread=target.thread, title="Mon étude")
    for term in ("ÉTÉ_", "étUDE", "one WORKSHOP", "' OR 1=1 --"):
        _request(alice, "search", query=term)
        assert [d["id"] for d in _directory(alice)["items"]] == [target.thread]
    for term in ("1_0", "É%"):
        _request(alice, "search", query=term)
        assert not _directory(alice)["items"]
    for principal in (UserContext(True, "bob"), UserContext(), UserContext(True, "local")):
        bob, other = mount(ECHO, user=principal)
        _request(bob, "search", query="été")
        assert not _directory(bob)["items"]
        for action, payload in (("open", {}), ("branch", {"run":target.exchange.run}),
                                ("rename", {"title":"no"}), ("delete", {})):
            with pytest.raises(ValueError):
                _request(bob, action, thread=target.thread, **payload)
        assert "Mon étude" not in str(other)
        history = _chat(bob).history
        scope, store = history.scope, history.store
        for operation in (
            partial(store.create, scope, parent=target.thread, through=target.exchange.run),
            partial(store.delete, scope, target.thread),
            partial(store.rename, scope, target.thread, "no"),
            partial(store.decide, scope, _cards(ops)[0]["proposal_id"], "proposed", "running"),
            partial(store.save, scope, target.thread, target.version, {"question":"no"}),
        ):
            with pytest.raises(ValueError):
                operation()
    _decide(alice, _cards(ops)[0])
    assert (tmp_path / "app.writes").exists()


def test_directory_and_transcript_windows_are_bounded_and_navigable(mount):
    app, _ = mount(ECHO)
    for i in range(MAX_TURNS + 2):
        _request(app, text=str(i))
    latest = _chat(app)
    assert _directory(app)["older"] and len(latest.entries) == MAX_TURNS
    _request(app, "older")
    assert [e.question for e in _chat(app).entries] == ["0", "1"]
    with pytest.raises(ValueError):
        _request(app, text="append into past")
    _request(app, "newer")
    assert _chat(app) is latest and latest.entries[0].question == "2"
    for i in range(PAGE + 1):
        _request(app, "new")
        _request(app, text=f"thread {i}")
        assert len(latest.hub.hidden) <= MAX_HIDDEN
    directory = _directory(app)
    assert directory["more"] and len(directory["items"]) == PAGE
    assert directory["items"][0]["title"] == f"thread {PAGE}"
    _request(app, "search", query="", page=1)
    assert len(_directory(app)["items"]) == 2
    _request(app, "open", thread=latest.thread)
    assert _chat(app).exchange.captured is None and _chat(app).older
    assert _chat(app).exchange.question == str(MAX_TURNS + 1)


def test_stale_writer_cannot_erase_another_session_and_stale_action_cannot_run(mount, tmp_path):
    first, ops = mount(ACTIONS)
    _request(first, text="shared")
    second, _ = mount(ACTIONS)
    _request(first, text="winner")
    _request(second, text="loser")
    assert _directory(second)["conflict"] and _chat(second).exchange.status == "failed"
    thread = _chat(first).thread
    _request(second, "open", thread=thread)
    assert _chat(second).exchange.question == "winner"
    _request(second, "delete", thread=thread)
    _decide(first, _cards(ops)[0])
    assert not (tmp_path / "app.writes").exists()
    assert (tmp_path / "app.calls").read_text().splitlines() == ["shared", "winner"]


def test_sqlite_first_open_and_compare_and_set_are_safe_under_contention(tmp_path):
    db = tmp_path / "concurrent.db"

    def start(index):
        return p.chat_store(db).create(str(index % 2))

    with ThreadPoolExecutor(8) as pool:
        ids = list(pool.map(start, range(40)))
    store = p.chat_store(db)
    assert len(store.list_threads("0", "", limit=999, offset=0)) == 20
    record = {"turn":"logical", "run":"run", "question":"ask", "status":"done", "files":[], "sources":[],
              "parts":[{"proposal_id":"one", "label":"ok", "tone":"default", "title":"", "detail":"",
                        "key":None, "status":"proposed"}]}
    store.save("0", ids[0], 0, record)

    def confirm(_):
        try:
            store.decide("0", "one", "proposed", "running")
        except ValueError:
            return False
        return True

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(confirm, range(16))) == 1


def test_wal_activation_retries_a_real_sqlite_busy_outside_a_transaction(tmp_path, monkeypatch):
    module = import_module("palier.chat_store")
    path = tmp_path / "empty.db"
    with closing(sqlite3.connect(path)) as first, closing(sqlite3.connect(path, timeout=0)) as other:
        first.execute("BEGIN")
        first.execute("SELECT * FROM sqlite_schema").fetchall()
        delays = []

        def unlock(delay):
            assert not other.in_transaction
            delays.append(delay)
            first.rollback()

        monkeypatch.setattr(module, "sleep", unlock)
        module._initialize(other)
        assert len(delays) == 1
        assert other.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert other.execute("SELECT count(*) FROM chat_threads").fetchone() == (0,)


def test_branch_never_inherits_a_button_but_observes_later_settlement(mount):
    app, ops = mount(ACTIONS)
    _request(app, text="root")
    parent = _chat(app)
    card = _cards(ops)[0]
    _request(app, "branch", thread=parent.thread, run=card["run"])
    branch = _chat(app)
    assert branch.exchange.actions[card["proposal_id"]].status == "expired"
    _request(app, text="next")
    _request(app, "open", thread=parent.thread)
    _request(app, "confirm", run=card["run"], proposal_id=card["proposal_id"])
    _request(app, "open", thread=branch.thread)
    assert _chat(app).entries[0].actions[card["proposal_id"]].status == "done"
    with pytest.raises(ValueError):
        _request(app, "confirm", run=card["run"], proposal_id=card["proposal_id"])
    _request(app, text="next")
    assert "".join(_chat(app).exchange.content) == "done|expired"


def test_delete_while_command_runs_keeps_auditable_final_outcome(mount, tmp_path):
    app, ops = mount(SCRIPT + """
import asyncio
@p.command
async def write(ctx):
    while not path.with_suffix(".finish").exists():
        await asyncio.sleep(.005)

@bot.on_message()
def propose(turn):
    return turn.propose("Save", command=write)
""")
    _request(app, text="pending")
    card, = _cards(ops)
    _decide(app, card, wait=False)
    db = tmp_path / "app.sqlite3"
    assert _rows(db, "SELECT status FROM chat_actions") == [("running",)]
    _request(app, "delete", thread=_chat(app).thread, wait=False)
    ops.clear()
    (tmp_path / "app.finish").touch()
    app.settle()
    assert _rows(db, "SELECT id,status FROM chat_actions") == [(card["proposal_id"], "done")]
    assert not _events(ops) and not _rows(db, "SELECT * FROM chat_threads")


def test_stored_view_never_falls_back_to_local_namespace_with_auth(mount, monkeypatch):
    monkeypatch.setenv("PALIER_AUTH_MODE", "headers")
    for user in (UserContext(), UserContext(True, " ")):
        _, ops = mount(ECHO, user=user)
        assert [op["kind"] for op in ops if op["op"] == "set"] == ["error"]
        assert not _events(ops)


def test_failed_writes_do_not_dispatch_or_claim_success(mount, tmp_path, monkeypatch):
    app, ops = mount(ACTIONS)
    _request(app, text="pending")
    chat = _chat(app)

    def fail(*args):
        raise OSError("private-store-error")

    monkeypatch.setattr(chat.history.store, "save", fail)
    _request(app, text="lost")
    assert _directory(app)["conflict"] and chat.exchange.status == "failed"
    assert "private-store-error" not in repr(ops)
    assert (tmp_path / "app.calls").read_text().splitlines() == ["pending"]
    with pytest.raises(ValueError):
        _request(app, text="ignored")
    _request(app, "open", thread=chat.thread)
    assert not _directory(app)["conflict"] and _chat(app).exchange.question == "pending"


@pytest.mark.parametrize("event", [
    {"action":"rename", "title":"x" * 257}, {"action":"rename", "title":"  "},
    {"action":"branch", "run":"not-a-turn"}, {"action":"search", "query":"🌿" * 65},
    {"action":"search", "query":"a", "page":True}, {"action":"new", "scope":"foreign"},
    {"action":"open", "thread":123}, {"action":"older"}, {"action":"newer"},
])
def test_untrusted_management_inputs_are_rejected_before_switching(mount, event):
    app, _ = mount(ECHO)
    _request(app, text="ok")
    original = _chat(app)
    if event["action"] in ("branch", "rename"):
        event = {**event, "thread":original.thread}
    with pytest.raises(ValueError):
        _request(app, **event)
    assert _chat(app) is original and original.exchange.question == "ok"


@pytest.mark.parametrize("batch", ["stream", "once", "duplicate"])
def test_conflicted_batch_is_not_published_or_mounted(mount, tmp_path, batch):
    app, ops = mount(SCRIPT + """
from threading import Event
ready, resume, second = Event(), Event(), Event()

@p.command
def write():
    raise AssertionError("unapproved")

@bot.block
def report():
    path.with_suffix(".mounted").touch()
    p.text("uncommitted")

@bot.on_message()
def reply(turn):
    if turn.text == "stream":
        yield turn.propose("Previously published", command=write)
        yield "committed"
        ready.set()
        if not resume.wait(4):
            return
    turn.status("Uncommitted progress")
    yield "uncommitted"
    turn.source("Uncommitted source")
    yield turn.block(report, summary="uncommitted")
    yield turn.propose("Uncommitted offer", command=write, key="new")
    second.set()
    if turn.text == "stream":
        turn.cancel_token.wait(4)
""")
    chat = _chat(app)
    controls = chat.view.handler.__globals__
    final_batch = batch != "stream"
    _request(app, text=batch, wait=False)
    if final_batch:
        assert chat.hub.jobs.wait(4)  # all items + completion in the same pump()
        if batch == "duplicate":
            # Output._append rejects duplicate keys. Simulate duplicate delivery
            # after that guard, once the producer has finished writing.
            queue = chat.output._queue
            assert queue[-1].key == "new"
            queue.append(queue[-1])
    else:
        assert controls["ready"].wait(4)
        app.run()
        assert chat.exchange.content == ["committed"]
        published, = _cards(ops)
    # A second writer takes the next version before this batch is drained.
    other, _ = mount(ECHO)
    _request(other, text="concurrent")
    controls["resume"].set()
    assert controls["second"].wait(4)
    start = chat.seq
    ops.clear()
    app.settle()
    wire = _events(ops)
    assert [e["seq"] for e in wire] == list(range(start + 1, start + 1 + len(wire)))
    if final_batch:
        assert [e["op"] for e in wire] == ["chat_end"]
        assert not chat.exchange.content and not chat.exchange.actions
    else:
        assert [e["op"] for e in wire] == ["chat_decision", "chat_end"]
        assert wire[0]["proposal_id"] == published["proposal_id"] and wire[0]["status"] == "expired"
        assert chat.exchange.content == ["committed"]
        assert chat.exchange.parts[-1] == {"text": "committed"}
    assert wire[-1]["status"] == "failed" and chat.conflict and chat.outbox is None
    assert not chat.hub.live and not chat.hub._mounts and not (tmp_path / "app.mounted").exists()
    assert not chat.exchange.summaries and not chat.exchange.sources
    assert not chat.hub.journal.active and len(chat.hub.journal.records) == int(not final_batch)
    assert "uncommitted" not in repr(ops).lower()


@pytest.mark.parametrize("outcome", ["failed", "done"])
def test_open_current_thread_refreshes_only_inert_receipts(mount, tmp_path, outcome):
    source = SCRIPT + f"""
import asyncio
@p.command
async def write(ctx):
    while not path.with_suffix(".finish").exists():
        await asyncio.sleep(.005)
    with path.with_suffix(".writes").open("a") as out:
        print(ctx.intent_id, file=out)
    if {outcome!r} == "failed":
        raise RuntimeError("no")
@bot.on_message()
def propose(turn):
    yield turn.propose("Save", command=write)
"""
    first, ops = mount(source)
    _request(first, text="pending")
    card, = _cards(ops)
    _decide(first, card, wait=False)
    ident = card["proposal_id"]
    try:
        second, seen = mount(source)
        chat = _chat(second)
        receipt = chat.exchange.actions[ident]
        assert receipt.status == "unknown"
        version = chat.version
    finally:
        (tmp_path / "app.finish").touch()
    first.settle()
    assert _chat(first).exchange.actions[ident].status == outcome
    seen.clear()
    _request(second, "open", thread=chat.thread)
    _request(second, "open", thread=chat.thread)
    assert _chat(second) is chat and chat.version == version
    assert receipt.status == outcome and receipt.pending is None
    event, = _events(seen)
    assert (event["op"], event["status"], event["proposal_id"]) == ("chat_decision", outcome, ident)
    with pytest.raises(ValueError):
        _request(second, "confirm", run=card["run"], proposal_id=ident)
    assert (tmp_path / "app.writes").read_text().splitlines() == [ident]
