"""Lot 0 over the real local Rust socket (including the optional child process)."""

from __future__ import annotations

import json
from time import monotonic, sleep

import pytest
from test_server_boundaries import SERVER, _app, _run, _send
from websockets.sync.client import connect

pytestmark = pytest.mark.skipif(not SERVER.is_file(), reason="build palier-server first")


def _recv(ws):
    message = json.loads(ws.recv(timeout=10))
    assert message.get("kind") != "error", message
    if message["op"] == "run":
        assert not message["run"].get("rejected") and not message["run"].get("cancelled"), message
        if not message["run"]["busy"]:
            ws.palier_view = message["run"]["native"]
    return message


def _open(ws):
    hello = _recv(ws)
    elements, _ = _run(ws)
    chat, = [e for e in elements if e["kind"] == "chat"]
    assert not chat["props"]["disabled"]
    return hello["sid"], chat["props"]["conversation"]


def _send_question(ws, conversation, question="Why?"):
    _send(ws, {"k:assistant": {"conversation": conversation, "action": "send", "text": question}})


@pytest.mark.parametrize("isolated", ["0", "1"])
def test_only_current_view_confirms_running_receipt_resumes_and_effect_is_not_replayed(tmp_path, isolated):
    source = """
        import asyncio, palier as p
        from pathlib import Path
        bot = p.chat(key="assistant")
        @p.command
        async def change(ctx, value):
            with Path("writes").open("a") as out:
                print(ctx.intent_id, value, file=out)
            while not Path("finish").exists():
                await asyncio.sleep(.005)
        @bot.on_message()
        def respond(turn):
            yield "before"
            yield turn.propose("Confirm", command=change, args=("private-argument",), key="private-key")
            yield "after"
    """
    with _app(tmp_path, source, PALIER_ISOLATE_SESSIONS=isolated) as url:
        endpoint = url.replace("http:", "ws:") + "/ws"
        with connect(endpoint) as ws:
            sid, conversation = _open(ws)
            old = ws.palier_view
            _send_question(ws, conversation)
            card = None
            ended = False
            while not ended or ws.palier_view == old:
                event = _recv(ws)
                if event["op"] == "chat_proposal":
                    card = event
                if event["op"] == "chat_end":
                    ended = True
            assert card and "private-" not in json.dumps(card)
            decision = {"conversation": conversation, "action": "confirm", "run": card["run"],
                        "proposal_id": card["proposal_id"]}

            def refuse(view, reason, **payload):
                ws.send(json.dumps({"k:assistant": {**decision, **payload}, "__palier_event__": {
                    "v": 1, "id": "browser-test", "generation": view["generation"], "base": view["revision"],
                }}))
                assert json.loads(ws.recv(timeout=5))["run"]["rejected"] == reason

            refuse(old, "stale_view")
            refuse({**ws.palier_view, "generation": "other"}, "stale_view")
            refuse(ws.palier_view, "invalid_input", args=["replacement"])
            refuse(ws.palier_view, "invalid_input", run="different")
            assert not (tmp_path / "writes").exists()
            before = ws.palier_view
            _send(ws, {"k:assistant": decision})
            running = False
            while not running or ws.palier_view == before:
                event = _recv(ws)
                if event["op"] == "chat_decision":
                    assert event["status"] == "running"
                    running = True
            refuse(ws.palier_view, "invalid_input")
        with connect(f"{endpoint}?sid={sid}") as ws:
            assert _recv(ws)["resumed"]
            ws.palier_view = _recv(ws)["run"]["native"]
            snapshot = _recv(ws)
            assert "private-" not in json.dumps(snapshot)
            parts = snapshot["chats"][conversation]["turns"][0]["parts"]
            assert parts[0] == {"text": "before"} and parts[2] == {"text": "after"}
            assert parts[1]["status"] == "running" and parts[1]["proposal_id"] == card["proposal_id"]
            before = ws.palier_view
            (tmp_path / "finish").touch()
            done = False
            while not done or ws.palier_view == before:
                event = _recv(ws)
                if event["op"] == "chat_decision":
                    assert event["status"] == "done" and event["proposal_id"] == card["proposal_id"]
                    done = True
            ws.send(json.dumps({"op": "chat_resync"}))
            receipt = _recv(ws)["chats"][conversation]["turns"][0]["parts"][1]
            assert receipt == {**parts[1], "status": "done"}
            assert (tmp_path / "writes").read_text().splitlines() == [card["proposal_id"] + " private-argument"]


def test_ten_thousand_fragments_rust_snapshot_exact_only_one_view_commit(tmp_path):
    source = """
        from palier.ui.chat import chat
        assistant = chat(key="assistant")
        @assistant.on_message()
        async def answer(turn):
            for i in range(10_000):
                yield f"é{i}."
    """
    with _app(tmp_path, source) as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        _, conversation = _open(ws)
        base = ws.palier_view["revision"]
        _send_question(ws, conversation)
        events = []
        while not events or events[-1]["op"] != "chat_end" or ws.palier_view["revision"] == base:
            msg = _recv(ws)
            if msg["op"] != "run":
                assert msg["op"].startswith("chat_"), msg
                events.append(msg)
        assert events[-1]["status"] == "done"
        assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
        expected = "".join(f"é{i}." for i in range(10_000))
        assert "".join(e["text"] for e in events[1:-1]) == expected
        ws.send(json.dumps({"op": "chat_resync"}))
        cut = _recv(ws)
        assert cut["op"] == "chat_snapshot"
        assert cut["chats"][conversation]["turns"][0]["parts"] == [{"text": expected}]
        assert ws.palier_view["revision"] == base + 1


def test_hundred_non_replayable_intents_while_tokens_arrive(tmp_path):
    source = """
        import asyncio
        import palier as p
        from palier.ui.chat import chat
        count = p.state(0)
        @p.command
        def add():
            count.set(count() + 1)
        p.button("Add", key="add", command=add)
        p.text(count)
        assistant = chat(key="assistant")
        @assistant.on_message()
        async def answer(turn):
            while True:
                yield "."
                await asyncio.sleep(.002)
    """
    with _app(tmp_path, source) as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        _, conversation = _open(ws)
        base = ws.palier_view["revision"]
        _send_question(ws, conversation)
        chunks, active = 0, None

        def next_frame():
            nonlocal chunks, active
            msg = _recv(ws)
            if msg["op"] == "chat_start":
                active = msg["run"]
            if msg["op"] == "chat_delta":
                chunks += 1
            return msg

        while not chunks or ws.palier_view["revision"] == base:
            next_frame()
        for i in range(1, 101):
            before = chunks
            _send(ws, {"k:add": True})
            seen = []
            while ws.palier_view["revision"] < base + i + 1 or (i % 10 == 0 and before == chunks):
                msg = next_frame()
                if msg.get("kind") == "text":
                    seen.append(msg["props"]["body"])
            assert seen == [str(i)]
        assert chunks >= 11 and ws.palier_view["revision"] == base + 101
        ws.send(json.dumps({"op": "chat_stop", "conversation": conversation, "run": active}))
        while (msg := next_frame())["op"] != "chat_end":
            assert msg["op"] == "chat_delta"
        assert msg["status"] == "interrupted"


@pytest.mark.parametrize("isolated", ["0", "1"])
def test_disconnect_replay_and_scoped_stop_leave_the_session_alive(tmp_path, isolated):
    source = """
        import asyncio, os
        from pathlib import Path
        import palier as p
        from palier.ui.chat import chat
        saved = p.input("Filter", key="region")
        p.text(p.derived(lambda: str(os.getpid()) + ":" + saved()))
        assistant = chat(key="assistant")
        @assistant.on_message()
        async def answer(turn):
            with Path("starts").open("a") as out:
                print(os.getpid(), file=out)
            try:
                turn.status("Loading local data")
                turn.source("Local", detail="North", url="https://example.org/report")
                yield "First answer"
                await asyncio.sleep(60)
            finally:
                # A driver can be slower to close than the isolated worker's kill grace.
                await asyncio.sleep(.15)
                Path("stopped").write_text(str(turn.cancel_token.cancelled))
    """
    with _app(tmp_path, source, PALIER_ISOLATE_SESSIONS=isolated, PALIER_CANCEL_GRACE_MS="30",
              PALIER_CANCEL_ON_DISCONNECT="1") as url:
        endpoint = url.replace("http:", "ws:") + "/ws"
        with connect(endpoint) as ws:
            sid, conversation = _open(ws)
            _run(ws, {"k:region": "Nord"})
            base = ws.palier_view["revision"]
            _send_question(ws, conversation)
            delta = None
            while not delta or ws.palier_view["revision"] == base:
                msg = _recv(ws)
                if msg["op"] == "chat_delta":
                    delta = msg
            run = delta["run"]
            generation = ws.palier_view["generation"]
        with connect(f"{endpoint}?sid={sid}") as ws:
            hello = _recv(ws)
            assert hello["resumed"] and hello["sid"] == sid
            view = _recv(ws)
            assert view["op"] == "snapshot"
            ws.palier_view = view["run"]["native"]
            assert ws.palier_view["generation"] == generation
            assert next(e["props"]["value"] for e in view["elements"] if e["id"] == "k:region") == "Nord"
            restored = _recv(ws)
            assert restored["op"] == "chat_snapshot"
            turn, = restored["chats"][conversation]["turns"]
            assert turn["run"] == run and turn["parts"] == [{"text": "First answer"}]
            assert turn["progress"] == "Loading local data"
            assert turn["sources"] == [{"label": "Local", "detail": "North", "url": "https://example.org/report"}]
            assert ws.palier_view["revision"] == base + 1
            for cid, attempt in [(conversation, "stale"), ("another", run)]:
                ws.send(json.dumps({"op": "chat_stop", "conversation": cid, "run": attempt}))
            ws.send(json.dumps({"op": "chat_resync"}))
            assert _recv(ws)["chats"][conversation]["turns"][0]["status"] == "running"
            for _ in range(2):
                ws.send(json.dumps({"op": "chat_stop", "conversation": conversation, "run": run}))
            end = _recv(ws)
            assert end["op"] == "chat_end" and end["status"] == "interrupted"
            ws.send(json.dumps({"op": "chat_resync"}))
            after = _recv(ws)["chats"][conversation]["turns"][0]
            assert "progress" not in after and after["sources"] == turn["sources"]
            deadline = monotonic() + 4
            while not (tmp_path / "stopped").exists() and monotonic() < deadline:
                sleep(.01)
            assert (tmp_path / "stopped").read_text() == "True"
            pid, = (tmp_path / "starts").read_text().splitlines()
            elements, info = _run(ws, {"k:region": "Sud"})
            assert info["native"]["generation"] == generation
            assert next(e["props"]["body"] for e in elements if e["kind"] == "text") == f"{pid}:Sud"


def test_remote_projection_releases_retired_arrow_tables_and_cleared_turns(tmp_path):
    from urllib.error import HTTPError

    from palier.ui.chat import MAX_LIVE, MAX_TURNS
    from test_server_boundaries import _get

    source = """
        import palier as p, pyarrow as pa
        from palier.ui.chat import chat
        assistant = chat(key="assistant")
        @assistant.block
        def display(rows):
            p.table(p.data(rows))
        @assistant.on_message()
        async def answer(turn):
            yield "Before"
            yield turn.block(display, rows=turn.snapshot(pa.table({"id": [turn.text]})))
            yield "After"
    """
    with _app(tmp_path, source) as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid, conversation = _open(ws)
        tables = []
        for i in range(100):
            previous = ws.palier_view["revision"]
            _send_question(ws, conversation, str(i))
            while ws.palier_view["revision"] < previous + 2:
                frame = _recv(ws)
                if frame.get("kind") == "dataframe":
                    tables.append(f"{url}/table/{sid}/{frame['props']['ref']}")
        assert len(set(tables)) == 100
        ws.send(json.dumps({"op": "chat_resync"}))
        while (cut := _recv(ws))["op"] != "chat_snapshot":
            assert cut["op"].startswith("chat_")
        turns = cut["chats"][conversation]["turns"]
        assert len(turns) == MAX_TURNS
        assert sum(not t["parts"][1].get("frozen", False) for t in turns) == MAX_LIVE
        assert all(t["parts"][0]["text"] == "Before" and t["parts"][2]["text"] == "After" for t in turns)
        for endpoint in [tables[0], tables[-MAX_LIVE - 1]]:
            with pytest.raises(HTTPError) as error:
                _get(endpoint)
            assert error.value.code == 404
        assert _get(tables[-1])
        _run(ws, {"k:assistant": {"conversation": conversation, "action": "clear"}})
        with pytest.raises(HTTPError) as error:
            _get(tables[-1])
        assert error.value.code == 404
        ws.send(json.dumps({"op": "chat_resync"}))
        while (cut := _recv(ws))["op"] != "chat_snapshot":
            assert cut["op"].startswith("chat_")
        assert cut["chats"] == {}


def test_scoped_stop_reaches_provider_during_a_foreground_command(tmp_path):
    source = """
        import asyncio, time
        from pathlib import Path
        import palier as p
        from palier.ui.chat import chat
        outcome = p.state("idle")
        @p.command
        def wait_for_stop():
            end = time.monotonic() + 3
            while not Path("cancelled").exists() and time.monotonic() < end:
                time.sleep(.01)
            time.sleep(.08)  # longer than the isolated worker's hard-cancel grace
            outcome.set("finished" if Path("cancelled").exists() else "blocked")
        p.button("Do work", command=wait_for_stop, key="work")
        p.text(outcome)
        assistant = chat(key="assistant")
        @assistant.on_message()
        async def answer(turn):
            try:
                yield "Ready"
                await asyncio.sleep(60)
            finally:
                if turn.cancel_token.cancelled:
                    Path("cancelled").touch()
    """
    with (
        _app(tmp_path, source, PALIER_ISOLATE_SESSIONS="1", PALIER_CANCEL_GRACE_MS="30") as url,
        connect(url.replace("http:", "ws:") + "/ws") as ws,
    ):
        _, conversation = _open(ws)
        initial = ws.palier_view
        _send_question(ws, conversation)
        run = None
        while not run or ws.palier_view == initial:
            frame = _recv(ws)
            if frame["op"] == "chat_delta":
                run = frame["run"]
        _send(ws, {"k:work": True})
        busy = _recv(ws)
        assert busy["op"] == "run" and busy["run"]["busy"]
        ws.send(json.dumps({"op": "chat_stop", "conversation": conversation, "run": run}))
        # The two channels can deliver chat_end before or after the commit.
        result = status = None
        while status is None or ws.palier_view["revision"] < initial["revision"] + 2:
            frame = _recv(ws)
            if frame.get("kind") == "text":
                result = frame["props"]["body"]
            if frame["op"] == "chat_end":
                status = frame["status"]
        assert status == "interrupted" and result == "finished"
        assert ws.palier_view["generation"] == initial["generation"]


def test_two_live_chats_on_one_worker_isolate_frames_stops_and_arrow_tables(tmp_path):
    from urllib.error import HTTPError

    from test_server_boundaries import _get

    source = """
        import asyncio, os
        import palier as p, pyarrow as pa
        from palier.ui.chat import chat
        assistant = chat(key="assistant")
        @assistant.block
        def display(rows):
            p.table(p.data(rows))
        @assistant.on_message()
        async def answer(turn):
            yield f"{os.getpid()}:{turn.text}"
            yield turn.block(display, rows=turn.snapshot(pa.table({"secret": [turn.text]})))
            await asyncio.sleep(60)
    """
    with _app(tmp_path, source, workers=1, PALIER_ISOLATE_SESSIONS="0") as url:
        endpoint = url.replace("http:", "ws:") + "/ws"
        with connect(endpoint) as a, connect(endpoint) as b:
            sid_a, cid_a = _open(a)
            sid_b, cid_b = _open(b)
            assert sid_a != sid_b and cid_a != cid_b
            _send_question(a, cid_a, "Alpha")
            _send_question(b, cid_b, "Beta")

            def first_block(ws, cid, expected):
                delta = table = None
                while delta is None or table is None:
                    msg = _recv(ws)
                    if msg["op"].startswith("chat_"):
                        assert msg["conversation"] == cid
                    if msg["op"] == "chat_delta":
                        delta = msg
                    if msg.get("kind") == "dataframe":
                        table = msg["props"]["ref"]
                pid, text = delta["text"].split(":")
                assert text == expected
                return pid, delta["run"], table

            pid_a, run_a, table_a = first_block(a, cid_a, "Alpha")
            pid_b, run_b, table_b = first_block(b, cid_b, "Beta")
            assert pid_a == pid_b and table_a != table_b
            for ws, sid, cid, run, own, other in [
                (a, sid_a, cid_b, run_b, table_a, table_b),
                (b, sid_b, cid_a, run_a, table_b, table_a),
            ]:
                ws.send(json.dumps({"op": "chat_stop", "conversation": cid, "run": run}))
                assert _get(f"{url}/table/{sid}/{own}")
                with pytest.raises(HTTPError) as error:
                    _get(f"{url}/table/{sid}/{other}")
                assert error.value.code == 404

            for ws, cid in [(a, cid_a), (b, cid_b)]:
                ws.send(json.dumps({"op": "chat_resync"}))
                while (msg := _recv(ws))["op"] != "chat_snapshot":
                    assert msg["op"] == "run"
                assert list(msg["chats"]) == [cid]
                assert msg["chats"][cid]["turns"][0]["status"] == "running"
            for ws, cid, run in [(a, cid_a, run_a), (b, cid_b, run_b)]:
                ws.send(json.dumps({"op": "chat_stop", "conversation": cid, "run": run}))
                end = _recv(ws)
                assert end["op"] == "chat_end" and end["conversation"] == cid and end["status"] == "interrupted"


def test_oversize_socket_message_closes_with_1009(tmp_path):
    from websockets.exceptions import ConnectionClosed

    with (
        _app(tmp_path, "import palier as p; p.text('Ready')") as url,
        connect(url.replace("http:", "ws:") + "/ws") as ws,
    ):
        _run(ws)
        ws.send("x" * ((1 << 20) + 1))
        with pytest.raises(ConnectionClosed) as error:
            ws.recv(timeout=5)
        assert error.value.rcvd and error.value.rcvd.code == 1009


def test_chat_files_are_bound_to_one_live_conversation_and_never_replayed(tmp_path):
    from urllib.error import HTTPError
    from urllib.parse import urlencode
    from urllib.request import urlopen

    source = """
        import palier as p
        bot = p.chat(key="assistant", attachments=True, max_bytes=8)
        @bot.on_message
        def reply(turn):
            return str(sum(f.size for f in turn.files))
    """
    with _app(tmp_path, source, workers=1) as url:
        endpoint = url.replace("http:", "ws:") + "/ws"
        with connect(endpoint) as a, connect(endpoint) as b:
            sid, cid = _open(a)
            other_sid, other_cid = _open(b)
            query = urlencode({"control": "k:assistant", "token": cid, "name": "note.txt"})
            def upload(session, body):
                with urlopen(f"{url}/upload/{session}?{query}", body, timeout=4) as response:
                    return json.load(response)["id"]
            for session, size, code in [(other_sid, 1, 404), (sid, 9, 413)]:
                with pytest.raises(HTTPError) as err:
                    upload(session, bytes(size))
                assert err.value.code == code
            receipt = upload(sid, b"private")
            def question(identity):
                return {"k:assistant": {"action": "send", "text": "size?", "conversation": identity,
                                        "files": [receipt]}}
            assert _run(b, question(other_cid))[1]["rejected"] == "invalid_input"
            previous = a.palier_view["revision"]
            _send(a, question(cid))
            answer = ""
            ended = False
            while not ended or a.palier_view["revision"] == previous:
                msg = _recv(a)
                if msg["op"] == "chat_delta":
                    answer += msg["text"]
                if msg["op"] == "chat_end":
                    ended = True
            assert answer == "7"
            a.send(json.dumps({"op": "chat_resync"}))
            snapshot = _recv(a)
            turn, = snapshot["chats"][cid]["turns"]
            assert turn["files"] == ["note.txt"] and turn["intent"]
            assert receipt not in str(snapshot) and "private" not in str(snapshot)
            assert _run(a, question(cid))[1]["rejected"] == "invalid_input"
            _run(a, {"k:assistant": {"action": "clear", "conversation": cid}})
            with pytest.raises(HTTPError) as err:
                upload(sid, b"x")
            assert err.value.code == 404


def _history_open(ws):
    _recv(ws)
    elements, _ = _run(ws)
    props, = [e["props"] for e in elements if e["kind"] == "chat"]
    ws.send(json.dumps({"op": "chat_resync"}))
    while (event := _recv(ws))["op"] != "chat_snapshot":
        pass
    assert set(event["chats"]) <= {props["conversation"]}
    return props, event["chats"].get(props["conversation"], {}).get("turns", [])


def _history_send(ws, conversation, question):
    before = ws.palier_view
    _send_question(ws, conversation, question)
    props = None
    ended = False
    while not ended or ws.palier_view == before or props is None:
        event = _recv(ws)
        if event.get("kind") == "chat":
            props = event["props"]
        if event["op"] == "chat_end":
            assert event["status"] == "done"
            ended = True
    return props["history"]["thread"]


@pytest.mark.parametrize(("mode", "isolated"), [("headers", "0"), ("jwt", "1")])
def test_authenticated_history_survives_server_restart_and_rejects_foreign_ids(tmp_path, mode, isolated):
    from time import time

    from test_auth import _make_hs256_jwt

    source = """
        import palier as p
        bot = p.chat(key="assistant", store=p.chat_store("history.sqlite3"))
        @bot.on_message()
        def answer(turn):
            return "Answer to " + turn.text
    """
    secret = "local-chat-history-test-signing-key"
    env = {"PALIER_AUTH_MODE":mode, "PALIER_ISOLATE_SESSIONS":isolated, "PALIER_JWT_SECRET":secret}

    def login(url, user):
        headers = {"X-Forwarded-User":user}
        if mode == "jwt":
            token = _make_hs256_jwt({"sub":user, "exp":int(time())+120}, secret)
            headers = {"Authorization":f"Bearer {token}"}
        return connect(url.replace("http:", "ws:") + "/ws", additional_headers=headers)

    with _app(tmp_path, source, **env) as url, login(url, "Alice") as alice, login(url, "Bob") as bob:
        a, _ = _history_open(alice)
        parent = _history_send(alice, a["conversation"], "Alpha")
        b, turns = _history_open(bob)
        assert not turns and not b["history"]["items"]
        other = _history_send(bob, b["conversation"], "Bravo")
        assert parent != other
        for action, extra in (("open", {}), ("rename", {"title":"Forged"}), ("branch", {"run":"r"}), ("delete", {})):
            _send(bob, {"k:assistant":{"conversation":b["conversation"], "action":action, "thread":parent, **extra}})
            assert json.loads(bob.recv(timeout=5))["run"]["rejected"] == "invalid_input"
        elements, _ = _run(bob, {"k:assistant":{"conversation":b["conversation"], "action":"search", "query":"Alpha"}})
        assert not next(e for e in elements if e["kind"] == "chat")["props"]["history"]["items"]
    with _app(tmp_path, source, **env) as url:
        for user, ident, question in (("Alice", parent, "Alpha"), ("Bob", other, "Bravo")):
            with login(url, user) as ws:
                props, turns = _history_open(ws)
                assert [v["id"] for v in props["history"]["items"]] == [ident]
                assert props["history"]["title"] == question and len(turns) == 1
                assert turns[0]["historical"] and turns[0]["parts"] == [{"text":"Answer to " + question}]


def test_crash_cut_of_real_worker_and_command_restarts_without_replay(tmp_path):
    import sqlite3
    from contextlib import closing

    # Snapshot the database while BOTH a response and a command are in flight.
    # This gives the next server precisely the durable cut before graceful teardown.
    source = """
        import asyncio, palier as p
        from pathlib import Path
        bot = p.chat(key="assistant", store=p.chat_store("live.db"))
        @p.command
        async def change(ctx):
            with Path("writes").open("a") as out:
                print(ctx.intent_id, file=out)
            while not Path("finish").exists():
                await asyncio.sleep(.01)
        @bot.on_message()
        def answer(turn):
            with Path("calls").open("a") as out:
                print(turn.text, file=out)
            if turn.text == "approve":
                yield turn.propose("Change", command=change)
                yield turn.propose("Other", command=change)
            else:
                yield "partial"
                turn.cancel_token.wait(10)
    """
    with _app(tmp_path, source) as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        _, cid = _open(ws)
        _history_send(ws, cid, "approve")
        ws.send(json.dumps({"op":"chat_resync"}))
        cut = _recv(ws)["chats"][cid]["turns"][0]
        proposal = cut["parts"][0]["proposal_id"]
        before = ws.palier_view
        _send(ws, {"k:assistant":{"conversation":cid, "action":"confirm", "run":cut["run"], "proposal_id":proposal}})
        running = False
        while not running or ws.palier_view == before:
            event = _recv(ws)
            if event["op"] == "chat_decision":
                running = event["status"] == "running"
        _send_question(ws, cid, "unfinished")
        while (event := _recv(ws))["op"] != "chat_delta":
            pass
        assert event["text"] == "partial"
        with closing(sqlite3.connect(tmp_path / "live.db")) as db, closing(sqlite3.connect(tmp_path / "cut.db")) as copy:
            db.backup(copy)
        (tmp_path / "finish").touch()
        ws.send(json.dumps({"op":"chat_stop", "conversation":cid, "run":event["run"]}))
    with _app(tmp_path, source.replace("live.db", "cut.db")) as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        props, turns = _history_open(ws)
        assert props["conversation"] != cid
        assert [p["status"] for p in turns[0]["parts"]] == ["unknown", "expired"]
        assert turns[1]["status"] == "interrupted" and turns[1]["parts"] == [{"text":"partial"}]
        assert all(t["historical"] for t in turns)
        _send(ws, {"k:assistant":{"conversation":props["conversation"], "action":"confirm",
                                 "run":cut["run"], "proposal_id":proposal}})
        assert json.loads(ws.recv(timeout=5))["run"]["rejected"] == "invalid_input"
    assert (tmp_path / "writes").read_text().splitlines() == [proposal]
    assert (tmp_path / "calls").read_text().splitlines() == ["approve", "unfinished"]
