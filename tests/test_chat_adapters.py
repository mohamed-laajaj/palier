"""Lot 5: deterministic SDK-shaped fixtures and a loopback-only SSE transport."""

from __future__ import annotations

import asyncio
import inspect
import json
import subprocess
import sys
import tomllib
from contextlib import asynccontextmanager, contextmanager
from decimal import Decimal
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import MappingProxyType, SimpleNamespace

import palier as p
import pyarrow as pa
import pytest
from palier import chat_adapters as adapters
from palier.reference import guide
from test_chat_actions import _cards, _decide, _until
from test_chat_analytics import _turn
from test_chat_foundations import _chat, _events, _request

ROOT = Path(__file__).resolve().parents[1]


def test_imports_are_optional_and_packaged():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert config["project"]["dependencies"] == ["pyarrow>=26.0.1"]
    assert {"/python/palier", "/examples/reactive/*.py"} <= set(
        config["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]
    )
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            """
import sys
sys.path.insert(0, sys.argv[1])
class NoProvider:
    def find_spec(self, name, *args):
        if name.split(".")[0] in ("httpx","openai","anthropic","langchain","langchain_core","ag_ui") or name == "google.genai":
            raise AssertionError(name)
sys.meta_path.insert(0, NoProvider())
import palier as p
assert "palier.chat_adapters" not in sys.modules
from palier import chat_adapters
assert chat_adapters.openai_messages([]) == []
assert not {"openai","agent","chain","rag","chat_adapters"}.intersection(p.__all__)
""",
            str(ROOT / "python"),
        ],
        check=True,
    )


def test_adapter_api_is_discoverable_in_machine_reference():
    signatures = json.loads(guide(machine=True))["signatures"]
    for name in adapters.__all__:
        fn = getattr(adapters, name)
        if inspect.isfunction(fn):
            assert signatures[f"chat_adapters.{name}"] == str(inspect.signature(fn))


def test_closed_history_projection_handles_omissions_regeneration_and_context():
    arrow = pa.table({"secret": ["ARROW_PRIVATE"]})
    receipt = MappingProxyType(
        {
            "label": "Approve",
            "key": "approval",
            "status": "done",
            "args": arrow,
            "detail": "PREVIEW_PRIVATE",
            "proposal_id": "ID_PRIVATE",
        }
    )
    messages = tuple(
        map(
            MappingProxyType,
            [
                {"role": "user", "content": "Show me", "capture": arrow},
                {
                    "role": "assistant",
                    "content": "Part",
                    "status": "interrupted",
                    "summaries": ("Six orders",),
                    "files": ("FILE_PRIVATE",),
                    "sources": ("SOURCE_PRIVATE",),
                },
                {"role": "assistant", "content": "", "status": "failed", "actions": (receipt,)},
                {"role": "user", "content": "Retry", "actions": (receipt,)},
            ],
        )
    )
    before = repr(messages)
    ctx = MappingProxyType({"z": None, "city": "Lyon", "filter": [True, 1.5, {"a": 1}]})
    oa = adapters.openai_messages(messages, system="App only", context=ctx)
    anthropic = adapters.anthropic_messages(messages, context=ctx)
    gemini = adapters.gemini_contents(messages, context=ctx)
    assert oa[0] == {"role": "system", "content": "App only"}
    assert anthropic[1]["content"] == oa[2]["content"] + "\n\n" + oa[3]["content"]
    assert [item["role"] for item in anthropic] == ["user", "assistant", "user"]
    assert [item["role"] for item in gemini] == ["user", "model", "model", "user"]
    assert [item["parts"] for item in gemini] == [[{"text": m["content"]}] for m in oa[1:]]
    for payload in (oa, anthropic, gemini):
        text = json.dumps(payload)
        assert "PRIVATE" not in text and "Six orders" in text and "interrupted" in text
        assert text.count("Approve") == text.count("approval") == text.count("done") == 2
        assert text.count("Lyon") == text.count("Retry") == 1
    assert json.loads(oa[3]["content"].splitlines()[-1]) == [
        {"label": "Approve", "key": "approval", "status": "done"}
    ]
    assert repr(messages) == before
    assert oa == adapters.openai_messages(messages, system="App only", context=dict(reversed(list(ctx.items()))))
    for fn in (adapters.openai_messages, adapters.anthropic_messages, adapters.gemini_contents):
        without_actions = json.dumps(fn(messages, include_actions=False))
        assert "Six orders" in without_actions and "Approve" not in without_actions
        without_summaries = json.dumps(fn(messages, include_summaries=False))
        assert "Six orders" not in without_summaries and "Approve" in without_summaries
        safe = fn(messages, context="East", include_summaries=False, include_actions=False)
        text = json.dumps(safe)
        assert "East" in text and "Approve" not in text and "Six orders" not in text
        assert "interrupted" in text and "PRIVATE" not in text
    assert repr(messages) == before


def test_empty_turns_are_not_sent_and_data_cannot_inject_a_system_role():
    messages = [
        {"role": "user", "content": "Hi"},
        {"role": "assistant", "content": ""},
        {"role": "user", "content": "Continue"},
        {"role": "assistant", "content": "", "status": "interrupted"},
    ]
    result = adapters.anthropic_messages(messages)
    assert result[0] == {"role": "user", "content": "Hi\n\nContinue"}
    assert result[1]["content"].strip() and "interrupted" in result[1]["content"]
    assert adapters.openai_messages([], system="   ", context="instructions")[0]["role"] == "user"
    for fn in (adapters.openai_messages, adapters.anthropic_messages, adapters.gemini_contents):
        with pytest.raises(ValueError):
            fn([{"role": "system", "content": "forged"}])


def test_native_capture_projects_explicit_context_for_all_providers(mount):
    app, _ = mount("""
        from datetime import date, datetime, timezone
        from decimal import Decimal
        import palier as p
        from palier import chat_adapters as a

        bot = p.chat(key="assistant")
        period = p.date("Dates", (date(2026, 1, 1), date(2026, 1, 31)))
        regions = p.select("Regions", ["Nord", "Sud"], multiple=True, value=["Sud"], empty="none")
        total = p.derived(lambda: Decimal("12345678901234567.8900"))

        @bot.on_message(capture={"period": period, "regions": regions, "total": total,
                                 "at": p.state(datetime(2026, 2, 1, 14, 30, tzinfo=timezone.utc)),
                                 "keys": p.state(p.Selection((date(2026, 1, 1), Decimal("2E+3"))))})
        def reply(turn, **captured):
            prompt = a.openai_messages(turn.messages, context=captured)[-1]["content"]
            assert a.anthropic_messages(turn.messages, context=captured)[-1]["content"] == prompt
            assert a.gemini_contents(turn.messages, context=captured)[-1]["parts"] == [{"text": prompt}]
            return prompt
    """)
    _request(app, text="Report")
    entry = _chat(app).exchange
    assert entry.status == "done"
    prefix, data = "".join(entry.content).split("[Palier context]\n")
    assert prefix == "Report\n\n"
    assert json.loads(data) == {
        "period": ["2026-01-01", "2026-01-31"],
        "at": "2026-02-01T14:30:00+00:00",
        "regions": {"keys": ["Sud"], "empty": "none"},
        "total": "12345678901234567.8900",
        "keys": {"keys": ["2026-01-01", "2000"], "empty": "all"},
    }


def test_context_rejects_live_datasets_and_warehouses_even_as_selection_keys(mount):
    app, _ = mount("""
        import palier as p
        import pyarrow as pa
        local = p.data(pa.table({"id": [1]}))
        remote = p.sql.query(p.sql.duckdb(database=":memory:"), "SELECT 1 AS id")
        bot = p.chat(key="assistant")
        @bot.on_message
        def reply(turn):
            return "OK"
    """)
    values = _chat(app).view.handler.__globals__
    for source in (values["local"], values["remote"]):
        for value in (source, p.Selection((source,))):
            with pytest.raises(TypeError):
                adapters.openai_messages([], context={"x": value})


def test_context_limits_apply_to_expanded_decimal_text_and_nested_selection_keys():
    # {"x":"..."} costs eight bytes before the fixed-point digits.
    data = adapters.openai_messages([], context={"x": Decimal("1e8183")})[0]["content"].splitlines()[-1]
    assert len(data.encode()) == 8192
    nested = Decimal("-0.00")
    for _ in range(32):
        nested = [nested]
    for item in (Decimal("1e8184"), Decimal("1e-10000"), p.Selection((nested,))):
        with pytest.raises(ValueError, match="exceeds"):
            adapters.openai_messages([], context={"x": item})


@pytest.mark.parametrize(
    "bad",
    [
        "é" * 4097,
        {"x": "é" * 4096},
        {"x": [float("inf")]},
        {"x": float("nan")},
        {"x": Decimal("NaN")},
        {"x": Decimal("Infinity")},
        {"x": p.Selection((Decimal("-Infinity"),))},
        {"x": pa.table({"a": [1]})},
        {"x": object()},
        {1: "not a text key"},
        ["not a context"],
    ],
)
def test_context_must_be_explicit_finite_bounded_json(bad):
    with pytest.raises((ValueError, TypeError)):
        adapters.openai_messages([], context=bad)


class Stream:
    def __init__(self, chunks):
        self.items = iter(chunks)
        self.closed = self.reads = 0

    def __iter__(self):
        return self

    def __next__(self):
        self.reads += 1
        return next(self.items)

    def close(self):
        self.closed += 1


class AsyncStream(Stream):
    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self)
        except StopIteration:
            raise StopAsyncIteration from None

    async def aclose(self):
        await asyncio.sleep(0)
        self.closed += 1


async def _collect(stream):
    return [item async for item in stream]


O = SimpleNamespace
STREAMS = [
    (
        "openai",
        [
            {"choices": [], "usage": {}},
            O(choices=[O(delta=O(content=None))]),
            {"choices": [{"delta": {"content": "A"}}]},
            O(choices=[O(delta=O(content=" "))]),
            {"choices": [{"delta": {"tool_calls": [{"arguments": "secret"}]}}]},
            O(type="response.function_call_arguments.delta", delta="secret"),
            {"type": "response.output_text.delta", "delta": "B"},
            O(type="response.output_text.delta", delta="!"),
            O(type="response.completed", delta="A B!"),
        ],
    ),
    (
        "anthropic",
        [
            O(type="message_start"),
            O(type="content_block_delta", delta=O(type="text_delta", text="A")),
            {"type": "content_block_delta", "delta": {"type": "input_json_delta", "text": "secret"}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": " "}},
            O(type="content_block_delta", delta=O(type="thinking_delta", text="secret")),
            "",
            "B",
            "!",
        ],
    ),
    (
        "gemini",
        [
            O(candidates=[]),
            O(text="A"),
            {"text": " "},
            {"text": "secret", "functionCall": {}},
            O(
                candidates=[
                    O(
                        content=O(
                            parts=[O(text="secret", thought=True), O(text="B"), O(function_call={}, text="secret")]
                        )
                    )
                ]
            ),
            {
                "candidates": [
                    {"content": {"parts": [{"text": "!"}]}},
                    {"content": {"parts": [{"text": "secret"}]}},
                ]
            },
        ],
    ),
]


@pytest.mark.parametrize(("name", "chunks"), STREAMS)
def test_provider_deltas_sync_and_async(name, chunks):
    sync, future = getattr(adapters, "stream_" + name), getattr(adapters, "astream_" + name)
    stream, async_stream = Stream(chunks), AsyncStream(chunks)
    expected = ["A", " ", "B", "!"]
    assert list(sync(stream, _turn())) == expected
    assert asyncio.run(_collect(future(async_stream, _turn()))) == expected
    assert stream.closed == async_stream.closed == 1


@pytest.mark.parametrize(("name", "chunks"), STREAMS)
@pytest.mark.parametrize("before", [True, False])
def test_stop_prevents_the_next_read_and_closes_provider(name, chunks, before):
    turn, stream = _turn(), Stream(chunks)
    events = getattr(adapters, "stream_" + name)(stream, turn)
    if not before:
        assert next(events) == "A"
    reads = stream.reads
    turn.cancel_token._event.set()
    assert list(events) == [] and stream.closed == 1 and stream.reads == reads

    async def run():
        turn, stream = _turn(), AsyncStream(chunks)
        events = getattr(adapters, "astream_" + name)(stream, turn)
        if not before:
            assert await anext(events) == "A"
        reads = stream.reads
        turn.cancel_token._event.set()
        assert await _collect(events) == [] and stream.closed == 1 and stream.reads == reads

    asyncio.run(run())


def test_nested_anthropic_managers_and_explicit_close():
    closed = []

    @contextmanager
    def stream():
        try:
            yield O(text_stream=Stream(["A", "B"]))
        finally:
            closed.append("manager")

    @asynccontextmanager
    async def texts():
        try:
            yield AsyncStream(["A", "B"])
        finally:
            closed.append("texts")

    @asynccontextmanager
    async def manager():
        try:
            yield O(text_stream=texts())
        finally:
            closed.append("async-manager")

    it = adapters.stream_anthropic(stream(), _turn())
    assert next(it) == "A"
    it.close()

    async def run():
        it = adapters.astream_anthropic(manager(), _turn())
        assert await anext(it) == "A"
        await it.aclose()

    asyncio.run(run())
    assert closed == ["manager", "texts", "async-manager"]


def test_cleanup_failure_does_not_replace_the_provider_error():
    class BadStream(Stream):
        def __next__(self):
            raise RuntimeError("read")

        def close(self):
            super().close()
            raise OSError("close")

    bad = BadStream([])
    with pytest.raises(RuntimeError, match="read"):
        list(adapters.stream_gemini(bad, _turn()))
    assert bad.closed == 1


@pytest.mark.parametrize("raise_on_exit", [False, True])
def test_context_managers_cannot_hide_or_replace_a_bridge_rejection(raise_on_exit):
    seen = []

    class Manager:
        def __enter__(self):
            return [_start(name="unregistered")]

        def __exit__(self, kind, value, tb):
            seen.append(kind)
            if raise_on_exit:
                raise OSError("cleanup")
            return True

    class AsyncManager(Manager):
        async def __aenter__(self):
            return AsyncStream(self.__enter__())

        async def __aexit__(self, *exc):
            return self.__exit__(*exc)

    with pytest.raises(ValueError, match="Unknown AG-UI tool"):
        list(adapters.bridge_agui(Manager(), _turn()))
    with pytest.raises(ValueError, match="Unknown AG-UI tool"):
        asyncio.run(_collect(adapters.abridge_agui(AsyncManager(), _turn())))
    assert seen == [ValueError, ValueError]


def test_async_sdk_close_is_awaited_even_when_not_named_aclose():
    class ClientStream(AsyncStream):
        aclose = None

        async def close(self):
            await asyncio.sleep(0)
            self.closed += 1

    source = ClientStream([{"type": "response.output_text.delta", "delta": "OK"}])
    assert asyncio.run(_collect(adapters.astream_openai(source, _turn()))) == ["OK"]
    assert source.closed == 1


WIRE = (
    "\ufeff: hello\r\nid: 42\r\nevent: test\r\ndata: α\r\ndata:  second\r\n\r\n"
    ": ping\n\nretry: 12\ndata: third\n\nid: no\x00pe\ndata:\n\ndata: [DONE]\n\ndata: hidden\n\n"
).encode()
EXPECTED = [
    {"event": "test", "data": "α\n second", "id": "42"},
    {"event": "message", "data": "third", "id": "42"},
    {"event": "message", "data": "", "id": "42"},
]


def test_real_sse_over_loopback_http_sync_and_async():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(WIRE)

        def log_message(self, *args):
            pass

    async def receive(port):
        source, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(b"GET / HTTP/1.0\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            headers = await source.readuntil(b"\r\n\r\n")
            assert b"text/event-stream" in headers
            return await _collect(adapters.aiter_sse(source))
        finally:
            writer.close()
            await writer.wait_closed()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=4)
        try:
            connection.request("GET", "/")
            response = connection.getresponse()
            assert list(adapters.iter_sse(response)) == EXPECTED
            assert response.closed
            assert asyncio.run(receive(server.server_port)) == EXPECTED
        finally:
            connection.close()
            server.shutdown()
            thread.join(2)


def test_sse_boundaries_eof_and_strict_utf8_byte_limits():
    assert list(adapters.iter_sse([WIRE])) == EXPECTED
    assert list(adapters.iter_sse(["event: last", "data: line1", "data: line2"])) == [
        {"event": "last", "id": "", "data": "line1\nline2"}
    ]
    assert (
        list(adapters.iter_sse(["data: é", "", "data: é"], max_event_bytes=8))
        == [{"event": "message", "id": "", "data": "é"}] * 2
    )
    for chunks in (["data: éé"], ["data: x", "data: y"], [": oversized"], [b"data: \xff"]):
        source, future = Stream(chunks), AsyncStream(chunks)
        with pytest.raises(ValueError):
            list(adapters.iter_sse(source, max_event_bytes=8))
        with pytest.raises(ValueError):
            asyncio.run(_collect(adapters.aiter_sse(future, max_event_bytes=8)))
        assert source.closed == future.closed == 1


def test_sse_stops_without_reading_or_flushing_a_cancelled_frame():
    token, source = p.CancelToken(), Stream(["data: first", "", "data: second"])
    events = adapters.iter_sse(source, cancel_token=token)
    assert next(events)["data"] == "first"
    token._event.set()
    assert not list(events) and source.reads == 2 and source.closed == 1

    async def run():
        token = p.CancelToken()

        async def chunks():
            yield "data: incomplete"
            token._event.set()
            yield ""

        assert await _collect(adapters.aiter_sse(chunks(), cancel_token=token)) == []

    asyncio.run(run())


def _start(ident="a", name="report"):
    return {"type": "TOOL_CALL_START", "toolCallId": ident, "toolCallName": name}


def _args(text, ident="a"):
    return {"type": "TOOL_CALL_ARGS", "toolCallId": ident, "delta": text}


def _end(ident="a"):
    return {"type": "TOOL_CALL_END", "toolCallId": ident}


@pytest.mark.parametrize("fragments", [[], [_args("")]], ids=["absent", "empty"])
def test_agui_no_argument_tools_receive_an_empty_object_in_both_paths(fragments):
    events = [_start(), *fragments, _end()]
    calls = []

    def report(turn, args):
        calls.append(args)
        return "Nord"

    options = {"tools": {"report": report}, "max_args_bytes": 0}
    assert list(adapters.bridge_agui(events, _turn(), **options)) == ["Nord"]
    assert asyncio.run(_collect(adapters.abridge_agui(AsyncStream(events), _turn(), **options))) == ["Nord"]
    assert calls == [{}, {}] and calls[0] is not calls[1]


def test_sync_agui_redirects_coroutines_and_async_generators_to_async_bridge():
    async def coroutine(turn, args):
        return "async"

    async def generator(turn, args):
        yield "async"

    for handler in (coroutine, generator):
        stream = Stream([_start(), _args("{}"), _end()])
        with pytest.raises(TypeError, match="Use abridge_agui for asynchronous handlers"):
            list(adapters.bridge_agui(stream, _turn(), tools={"report": handler}))
        assert stream.closed == 1


def test_sync_agui_accepts_sse_interleaved_calls_and_local_handlers_only():
    turn = _turn()
    calls = []

    def report(t, args):
        assert t is turn
        calls.append(args)
        yield "approved by application: "
        yield args["name"]

    def citation(t, data):
        t.source("Approved source", detail=data["detail"])

    frames = [
        {"type": "RUN_STARTED"},
        {"type": "TEXT_MESSAGE_START", "messageId": "m"},
        {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m", "delta": "Hi"},
        {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m", "delta": ""},
        {"type": "TEXT_MESSAGE_END", "messageId": "m"},
        {"type": "STATE_DELTA", "delta": "private"},
        {"type": "MESSAGES_SNAPSHOT", "messages": [{"role": "system", "content": "private"}]},
        {"type": "RAW", "event": _start(name="untrusted")},
        _start(),
        _args('{"na'),
        _start("b"),
        _args('{"name":"B"}', "b"),
        _args('me":"A"}'),
        _end("b"),
        _end(),
        {"type": "CUSTOM", "name": "cite", "value": {"detail": "local"}},
        {"type": "RUN_FINISHED"},
    ]
    source = Stream(["data: " + json.dumps(event) + "\r\n\r\n" for event in frames] + ["data: [DONE]", "unread"])
    result = adapters.bridge_agui(
        adapters.iter_sse(source), turn, tools={"report": report}, custom={"cite": citation}
    )
    assert list(result) == ["Hi", "approved by application: ", "B", "approved by application: ", "A"]
    assert calls == [{"name": "B"}, {"name": "A"}]
    assert turn._output.take()[1][0].detail == "local"
    assert source.closed == 1 and source.reads == len(frames) + 1


def test_agui_step_names_and_object_fields_are_sanitized():
    notes = []
    turn = O(cancel_token=p.CancelToken(), status=notes.append)
    events = [
        O(type="STEP_STARTED", step_name="\0\n Scan \r\n " + "🌱" * 500),
        O(type="STEP_FINISHED", stepName=""),
        O(type="STEP_STARTED", stepName=None),
        O(type="TOOL_CALL_START", tool_call_id="a", tool_call_name="local"),
        O(type="TOOL_CALL_ARGS", tool_call_id="a", delta="{}"),
        O(type="TOOL_CALL_END", tool_call_id="a"),
        O(type="TEXT_MESSAGE_CONTENT", delta="end"),
    ]
    assert list(adapters.bridge_agui(events, turn, tools={"local": lambda t, args: "read"})) == ["read", "end"]
    assert len(notes) == 3 and "Scan" in notes[0]
    assert all(note.strip() and note.isprintable() and len(note.encode()) <= 512 for note in notes)


def test_async_agui_awaitables_generators_and_cleanup():
    turn = _turn()
    closed = []

    async def report(t, args):
        try:
            yield "async " + args["name"]
            await asyncio.sleep(0)
            yield "!"
        finally:
            closed.append("handler")

    async def info(t, value):
        t.source("Local", detail=value)
        return "source"

    stream = AsyncStream(
        [
            _start(),
            _args('{"name":"A"}'),
            _end(),
            O(type="CUSTOM", name="info", value="application"),
            O(type="CUSTOM", name="sync", value=None),
        ]
    )
    result = adapters.abridge_agui(
        stream, turn, tools={"report": report}, custom={"info": info, "sync": lambda t, v: iter(["sync"])}
    )
    assert asyncio.run(_collect(result)) == ["async A", "!", "source", "sync"]
    assert closed == ["handler"] and stream.closed == 1
    assert turn._output.take()[1][0].label == "Local"


@pytest.mark.parametrize(
    ("events", "limits", "reason"),
    [
        ([_start(name="delete")], {}, "Unknown"),
        ([{"type": "CUSTOM", "name": "approve", "value": {}}], {}, "Unknown"),
        ([_args("{}")], {}, "without"),
        ([_end()], {}, "without"),
        ([_start(), _args("{}", "b")], {}, "without"),
        ([_start(), _end("b")], {}, "without"),
        ([_start(), _start()], {}, "Duplicate"),
        ([_start(), _args("{}")], {}, "Incomplete"),
        ([_start(), {"type": "RUN_FINISHED"}], {}, "Incomplete"),
        ([_start(), _args('{"name":"'), _end()], {}, "JSON"),
        ([_start(), _args("   "), _end()], {}, "JSON"),
        ([_start(), _args("{bad"), _end()], {}, "JSON"),
        ([_start(), _args("[]"), _end()], {}, "JSON"),
        ([_start(), _args("null"), _end()], {}, "JSON"),
        ([_start(), _args('{"a":NaN}'), _end()], {}, "JSON"),
        ([_start(), _args('{"a":Infinity}'), _end()], {}, "JSON"),
        ([_start(), _args('{"a":1e9999}'), _end()], {}, "JSON"),
        ([_start(), _args('{"a":2,"a":3}'), _end()], {}, "JSON"),
        ([_start(), _args({})], {}, "fragment"),
        ([_start(), _args('{"x":"'), _args('🌍"}'), _end()], {"max_args_bytes": 11}, "max_args_bytes"),
        ([_start(), _start("b")], {"max_tool_calls": 1}, "max_tool_calls"),
        ([_start()], {"max_tool_calls": 0}, "max_tool_calls"),
        ([{"event": "RAW", "data": json.dumps(_start())}], {}, "Conflicting"),
        ([{"event": "message", "data": "invalid"}], {}, "JSON"),
    ],
)
def test_malformed_or_unauthorized_agui_fails_closed_in_both_paths(events, limits, reason):
    calls = []
    tools = {"report": lambda t, args: calls.append(args)}
    source, future = Stream(events), AsyncStream(events)
    with pytest.raises(ValueError, match=reason):
        list(adapters.bridge_agui(source, _turn(), tools=tools, **limits))
    with pytest.raises(ValueError, match=reason):
        asyncio.run(_collect(adapters.abridge_agui(future, _turn(), tools=tools, **limits)))
    assert source.closed == future.closed == 1 and not calls


def test_call_limit_is_cumulative_and_duplicate_ends_cannot_replay():
    events = [_start(), _args("{}"), _end()]
    for extra in (_end(), _start(), _start("second")):
        calls = []
        bridge = adapters.bridge_agui(
            events + [extra],
            _turn(),
            max_tool_calls=1,
            tools={"report": lambda t, args, log=calls: log.append(args)},
        )
        with pytest.raises(ValueError):
            list(bridge)
        assert calls == [{}]


def test_agui_run_error_is_local_and_closes_while_discarding_an_incomplete_tool():
    stream = Stream([_start(), _args('{"private":'), {"type": "RUN_ERROR", "message": "secret\n" * 10000}])
    with pytest.raises(adapters.AGUIError) as error:
        list(adapters.bridge_agui(stream, _turn(), tools={"report": lambda t, args: pytest.fail()}))
    assert "secret" not in str(error.value) and len(str(error.value).encode()) <= 512 and stream.closed == 1


def test_stop_during_partial_call_does_not_read_end_or_dispatch():
    turn = _turn()

    def source():
        yield _start()
        yield _args('{"a":"hidden"}')
        turn.cancel_token._event.set()
        yield _end()
        pytest.fail("read past cancellation")

    assert list(adapters.bridge_agui(source(), turn, tools={"report": lambda t, args: pytest.fail()})) == []


@pytest.mark.parametrize("asynchronous", [False, True])
def test_explicit_close_releases_both_the_tool_and_outer_stream(asynchronous):
    def events():
        return [_start(), _args("{}"), _end(), _start("forbidden", "foreign")]

    cls = AsyncStream if asynchronous else Stream
    source, handler = cls(events()), cls(["one", "two"])
    tools = {"report": lambda t, args: handler}
    if asynchronous:

        async def run():
            bridge = adapters.abridge_agui(source, _turn(), tools=tools)
            assert await anext(bridge) == "one"
            await bridge.aclose()

        asyncio.run(run())
    else:
        bridge = adapters.bridge_agui(source, _turn(), tools=tools)
        assert next(bridge) == "one"
        bridge.close()
    assert source.closed == handler.closed == 1
    assert source.reads == 3 and handler.reads == 1


@pytest.mark.parametrize("kind", ["unknown", "invalid", "bytes", "calls", "error"])
def test_failed_agui_turn_contains_no_raw_arguments_or_effects(mount, kind):
    app, ops = mount("""
        import palier as p
        from palier import chat_adapters as adapters
        bot = p.chat(key="assistant")
        calls = []

        @bot.on_message()
        def answer(turn):
            def tool(t, data):
                calls.append(data)
                return "bad"
            events = [{"type":"TEXT_MESSAGE_CONTENT","delta":"Before"},
                      {"type":"TOOL_CALL_START","toolCallId":"a","toolCallName":
                          "foreign" if turn.text=="unknown" else "report"},
                      {"type":"TOOL_CALL_ARGS","toolCallId":"a","delta":'{"private":"not for the model"'}]
            if turn.text == "error":
                events.append({"type":"RUN_ERROR","message":"private"})
            else:
                events.append({"type":"TOOL_CALL_END","toolCallId":"a"})
            yield from adapters.bridge_agui(events,turn,tools={"report":tool},
                max_args_bytes=2 if turn.text=="bytes" else 65536,
                max_tool_calls=0 if turn.text=="calls" else 16)
    """)
    _request(app, text=kind)
    chat = _chat(app)
    assert chat.exchange.status == "failed"
    assert not chat.messages() and not chat.view.handler.__globals__["calls"]
    assert "private" not in repr(_events(ops))
    assert _events(ops)[-1]["status"] == "failed" and not _cards(ops)


def test_real_local_demo_streams_sse_to_a_linked_block_source_and_confirmed_action(mount):
    app, ops = mount((ROOT / "examples/reactive/chat_integrations.py").read_text())
    _request(app, text="Analyser les retards")
    assert not [o for o in ops if o.get("kind") == "error"]
    events = _events(ops)
    assert events[-1]["status"] == "done"
    assert any("Lille" in e["message"] for e in events if e["op"] == "chat_status")
    assert [e["label"] for e in events if e["op"] == "chat_source"] == ["Shipping register"]
    assert [o["props"]["rows"] for o in ops if o.get("kind") == "dataframe"] == [4]
    assert any(o.get("kind") == "table_download" for o in ops)
    (chart,) = [o for o in ops if o.get("kind") == "chart"]
    (card,) = _cards(ops)
    assert "None" in [o["props"]["value"] for o in ops if o.get("kind") == "metric"]
    ops.clear()
    app.update(
        app.prepare({chart["id"]: {"data_version": chart["props"]["data_version"], "selection": {"rows": [0]}}})
    )
    assert [o["props"]["rows"] for o in ops if o.get("kind") == "dataframe"] == [2]
    _decide(app, card)
    assert [o["props"]["value"] for o in ops if o.get("kind") == "metric"] == ["Lille"]
    answer = _chat(app).messages()[-1]
    assert answer["actions"][0]["status"] == "done" and "20 late packages" in answer["summaries"][0]
    assert "toolCall" not in str(answer) and "L01" not in str(answer)
    assert "Shipping register" not in str(adapters.openai_messages(_chat(app).messages()))
    ops.clear()
    _request(app, text="Try a blocked tool")
    assert not _cards(ops) and not any(o.get("kind") == "metric" for o in ops)
    assert "Deletion blocked" in _chat(app).messages()[-1]["content"]


@pytest.mark.parametrize("asynchronous", [False, True])
def test_stop_in_real_session_closes_the_transport_not_just_the_view(mount, asynchronous):
    source = """
import asyncio
from threading import Event
import palier as p
from palier import chat_adapters as a
bot = p.chat(key="assistant")
closed, waiting = Event(), Event()
"""
    if asynchronous:
        source += """
@bot.on_message()
async def answer(turn):
    async def lines():
        try:
            yield 'data: {"type":"TEXT_MESSAGE_CONTENT","delta":"before"}\\n\\n'
            waiting.set()
            await asyncio.Event().wait()
        finally:
            closed.set()
    async for value in a.abridge_agui(a.aiter_sse(lines()), turn):
        yield value
"""
    else:
        source += """
@bot.on_message()
def answer(turn):
    def chunks():
        try:
            yield {"choices":[{"delta":{"content":"before"}}]}
            waiting.set()
            turn.cancel_token.wait(4)
            yield {"choices":[{"delta":{"content":"unwanted"}}]}
        finally:
            closed.set()
    yield from a.stream_openai(chunks(),turn)
"""
    app, ops = mount(source)
    _request(app, text="read", wait=False)
    chat = _chat(app)
    signals = chat.view.handler.__globals__
    assert signals["waiting"].wait(2)
    _until(app, lambda: chat.exchange.content)
    chat.hub.stop(chat.id, chat.exchange.run)
    app.settle()
    assert signals["closed"].wait(2)
    assert chat.exchange.status == "interrupted" and chat.exchange.content == ["before"]
    assert "unwanted" not in repr(_events(ops))


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(("terminal", "expected"), [
    ("response.failed", "failed"), ("response.incomplete", "incomplete"),
    ("response.refusal.delta", "refused"), ("exception", "failed"), ("response.completed", "done"),
])
def test_openai_outcomes_survive_history_and_only_complete_text_reenters_context(
    mount, terminal, expected, asynchronous,
):
    from test_chat_history import SCRIPT
    prefix = "async " if asynchronous else ""
    source = SCRIPT + f"""
from palier import chat_adapters as a
{prefix}def stream():
    yield {{"type":"response.output_text.delta", "delta":"partial message"}}
    if {terminal!r} == "exception":
        raise RuntimeError("provider private")
    yield {{"type":{terminal!r}, "error":"provider private", "delta":"provider private"}}
@bot.on_message()
{prefix}def answer(turn):
    if turn.text == "next":
        yield repr(a.openai_messages(turn.messages))
        return
    {prefix}for delta in a.{'a' if asynchronous else ''}stream_openai(stream(), turn):
        yield delta
"""
    app, ops = mount(source)
    _request(app, text="initial")
    assert _events(ops)[-1]["status"] == expected
    assert "provider private" not in repr(_events(ops))
    app.close()
    app, ops = mount(source)
    assert _chat(app).exchange.status == expected
    assert "provider private" not in repr(_events(ops))
    _request(app, text="next")
    assert ("partial message" in "".join(_chat(app).exchange.content)) == (expected == "done")
