"""What a real visitor and the service journal receive when an application fails."""

import asyncio
import json
import subprocess
import sys

import pytest
import websockets
from test_server_e2e import _reactive_server

PRIVATE = "PRIVATE-VALUE-7F3A"
# The value lives next to the script: finding it anywhere means a message leaked, not a source line.
SOURCE = '''
import asyncio
from pathlib import Path
import palier as p

def fail():
    raise ValueError("refused for " + Path(__file__).with_name("value.txt").read_text())
'''
EVERYWHERE = SOURCE + '''
p.text("Healthy sibling")
p.text(p.derived(fail))
@p.view
def panel(): fail()
@p.query
async def rows(): fail()
p.text(rows)
p.text(p.derived(lambda: f"State: {rows.error()}"))
@p.stream
async def ticks():
    yield 1
    fail()
p.text(ticks)
@p.command
async def act(): fail()
p.button("Act", command=act, key="act")
bot = p.chat(key="assistant")
@bot.block
def report(): fail()
@bot.on_message()
def reply(turn): yield turn.block(report)
'''


@pytest.fixture
def app(tmp_path):
    def write(source):
        (tmp_path / "value.txt").write_text(PRIVATE)
        path = tmp_path / "app.py"
        path.write_text(source)
        return path
    return write


class Visitor:
    def __init__(self, ws):
        self.ws, self.raw, self.leaves, self.run = ws, [], {}, {}

    async def until(self, ready):
        async with asyncio.timeout(10):
            while not ready():
                self.raw.append(await self.ws.recv())
                op = json.loads(self.raw[-1])
                for leaf in op.get("elements", [op] if op["op"] == "set" else []):
                    self.leaves[leaf["id"]] = leaf
                if op["op"] in ("snapshot", "run"):
                    self.run = op.get("run") or self.run

    def idle(self):
        return self.run.get("busy") is False and "native" in self.run

    async def send(self, values):
        await self.until(self.idle)
        native, self.run = self.run["native"], {}
        stamp = {"v": 1, "id": next(iter(values)), "generation": native["generation"], "base": native["revision"]}
        await self.ws.send(json.dumps({**values, "__palier_event__": stamp}))

    def props(self, kind, name):
        return [leaf["props"].get(name) for leaf in self.leaves.values() if leaf["kind"] == kind]


@pytest.mark.parametrize("flags", [(), ("--isolate-sessions",), ("--inspect",)], ids=lambda f: f[0] if f else "service")
def test_every_failure_is_neutral_for_the_visitor(app, tmp_path, capfd, flags):
    async def visit(port):
        url = f"ws://127.0.0.1:{port}/ws"
        async with websockets.connect(url, max_size=None) as ws:
            visitor = Visitor(ws)
            await visitor.until(lambda: len(visitor.props("error", "body")) == 4 and visitor.idle())
            await visitor.send({"k:act": True})
            await visitor.until(lambda: any(visitor.props("button", "error")))
            [conversation] = visitor.props("chat", "conversation")
            await visitor.send({"k:assistant": {"action": "send", "conversation": conversation, "text": "Report"}})
            await visitor.until(lambda: len(visitor.props("error", "body")) == 5 and visitor.idle())
        sid = json.loads(visitor.raw[0])["sid"]
        async with websockets.connect(f"{url}?sid={sid}", max_size=None) as ws:
            again = Visitor(ws)
            await again.until(lambda: again.leaves and again.idle())
        return visitor, again

    with _reactive_server(app(EVERYWHERE), tmp_path, *flags) as port:
        visitor, again = asyncio.run(visit(port))
    for reader in (visitor, again):
        assert PRIVATE not in "".join(reader.raw)
        assert set(reader.props("error", "body")) == {"This content could not be loaded."}
        assert {"Healthy sibling", "State: This content could not be loaded."} <= set(reader.props("text", "body"))
        assert reader.props("button", "error") == ["Command failed."]
    printed = "".join(capfd.readouterr())
    if "--inspect" in flags:  # The developer's terminal has the detail, and only on request.
        assert "Traceback" in printed and printed.count(f"ValueError: refused for {PRIVATE}") >= 6
    else:
        assert PRIVATE not in printed


@pytest.mark.parametrize("flags", [(), ("--isolate-sessions",)], ids=["service", "isolated"])
def test_script_that_fails_to_start_is_not_described(app, tmp_path, capfd, flags):
    async def visit(port):
        async with websockets.connect(f"ws://127.0.0.1:{port}/ws") as ws:
            visitor = Visitor(ws)
            await visitor.until(lambda: visitor.props("error", "body") and visitor.idle())
            return visitor

    with _reactive_server(app(SOURCE + "fail()\n"), tmp_path, *flags) as port:
        visitor = asyncio.run(visit(port))
    assert visitor.props("error", "body") == ["This content could not be loaded."]
    assert PRIVATE not in "".join(visitor.raw) + "".join(capfd.readouterr())


def test_export_command_explains_the_failure_to_its_caller(app, tmp_path):
    path, report = app(SOURCE + "p.text(p.derived(fail))\n"), tmp_path / "report.html"
    done = subprocess.run([sys.executable, "-B", "-m", "palier.cli", "export", "html", str(path), "-o", str(report)],
                          cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode and not report.exists()
    assert f"ValueError: refused for {PRIVATE}" in done.stderr
