"""What a real visitor and the service journal receive when an application fails."""

import asyncio
import json
import re
import subprocess
import sys
from urllib.request import urlopen

import pytest
import websockets
from test_error_privacy import fixed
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
        assert {fixed(body) for body in reader.props("error", "body")} == {"This content could not be loaded."}
        state, = (body for body in reader.props("text", "body") if body.startswith("State: "))
        assert fixed(state) == "State: This content could not be loaded."
        assert "Healthy sibling" in reader.props("text", "body")
        assert [fixed(error) for error in reader.props("button", "error")] == ["Command failed."]
    printed = "".join(capfd.readouterr())
    # What the visitor quotes leads to the cause, and one place is written once.
    journal = [line for line in printed.splitlines() if line.startswith("palier: E-")]
    told = set(re.findall(r"E-[0-9A-F]{8}", "".join(visitor.raw)))
    assert told == {line.split()[1] for line in journal} and len(journal) == len(told) == 6, printed
    assert all(line.split()[2] == "ValueError" and " at app.py:" in line for line in journal)
    if "--inspect" in flags:  # The developer's terminal has the detail, and only on request.
        assert printed.count(f"ValueError: refused for {PRIVATE}") == printed.count("Traceback") == 6
    else:
        assert PRIVATE not in printed and "Traceback" not in printed


def counters(port):
    """The same count in both public formats."""
    base = f"http://127.0.0.1:{port}/metrics"
    with urlopen(base, timeout=5) as reply:
        value = json.load(reply).get("app_errors")
    with urlopen(base + "?format=prometheus", timeout=5) as reply:
        found = re.search(r"^palier_app_errors_total (\d+)$", reply.read().decode(), re.MULTILINE)
    return value, found and int(found[1])


@pytest.mark.parametrize("flags", [(), ("--isolate-sessions",)], ids=["service", "isolated"])
def test_script_that_fails_for_every_visitor_is_written_once(app, tmp_path, capfd, flags):
    async def visit(port):
        async with websockets.connect(f"ws://127.0.0.1:{port}/ws") as ws:
            visitor = Visitor(ws)
            await visitor.until(lambda: visitor.props("error", "body") and visitor.idle())
            return visitor

    with _reactive_server(app(SOURCE + "fail()\n"), tmp_path, *flags) as port:
        visitors = [asyncio.run(visit(port)) for _ in range(3)]
    bodies = [body for visitor in visitors for body in visitor.props("error", "body")]
    assert len(bodies) == 3 and len(set(bodies)) == 1 and fixed(bodies[0]) == "This content could not be loaded."
    printed = "".join(capfd.readouterr())
    assert PRIVATE not in "".join(raw for visitor in visitors for raw in visitor.raw) + printed
    assert [line.split()[1] for line in printed.splitlines() if "ValueError" in line] == bodies[0].split()[-1:]


@pytest.mark.parametrize("flags", [(), ("--isolate-sessions",)], ids=["service", "isolated"])
def test_each_failure_moves_the_public_counter_by_one(app, tmp_path, flags):
    async def visit(port):
        async with websockets.connect(f"ws://127.0.0.1:{port}/ws") as ws:
            visitor = Visitor(ws)
            await visitor.until(visitor.idle)
            seen = [counters(port)]
            for value in (1, 2, 0, 3):
                await visitor.send({"k:level": value})
                await visitor.until(visitor.idle)
                seen.append(counters(port))
            return seen

    source = SOURCE + """
level = p.slider("Level", 0, 9, 0, key="level")
@p.derived
def total(): return fail() if level() else 0
p.text(total)
p.text(p.derived(lambda: f"Total {total()}"))
"""
    with _reactive_server(app(source), tmp_path, *flags) as port:
        seen = asyncio.run(visit(port))
    assert seen == [(count, count) for count in (0, 1, 2, 2, 3)]


def test_export_command_explains_the_failure_to_its_caller(app, tmp_path):
    path, report = app(SOURCE + "p.text(p.derived(fail))\n"), tmp_path / "report.html"
    done = subprocess.run([sys.executable, "-B", "-m", "palier.cli", "export", "html", str(path), "-o", str(report)],
                          cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode and not report.exists()
    assert f"ValueError: refused for {PRIVATE}" in done.stderr
