"""End-to-end integration tests: real Rust palier-server <-> Python worker over HTTP & WebSocket."""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.request
import zipfile
from contextlib import contextmanager
from pathlib import Path

import pytest
import websockets
from palier.cli import SERVER as SERVER_NAME

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "server" / "target" / "release" / SERVER_NAME


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_health(port: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=0.5) as resp:
                if resp.status == 200:
                    return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError("palier-server did not become healthy in time")


@pytest.fixture
def live_server(tmp_path):
    if not SERVER.exists():
        pytest.skip("palier-server release binary not built")

    app_file = tmp_path / "e2e_app.py"
    app_file.write_text('import palier as p\np.title("Assets")\n')
    with _reactive_server(app_file, tmp_path) as port:
        yield port


async def _recv_until_idle(ws, elements: dict[str, dict] | None = None) -> tuple[dict[str, dict], dict]:
    elements = {} if elements is None else elements
    last_run: dict = {}
    while True:
        raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
        msg = json.loads(raw)
        op = msg.get("op")
        if op == "snapshot":
            elements.clear()
            for el in msg.get("elements", []):
                elements[el["id"]] = el
            if msg.get("run") and msg["run"].get("busy") is False:
                last_run = msg["run"]
                return elements, last_run
        elif op == "set":
            elements[msg["id"]] = msg
        elif op == "del":
            elements.pop(msg["id"], None)
        elif op == "run" and msg.get("run", {}).get("busy") is False:
            last_run = msg["run"]
            return elements, last_run


@contextmanager
def _reactive_server(script, cwd, *flags):
    """Run the actual CLI, including the installed API and the Rust/worker boundary."""
    if not SERVER.is_file():
        pytest.skip("palier-server release binary not built")
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("PALIER_")}
    env.update(PYTHONPATH=str(ROOT / "python"), PALIER_SERVER=str(SERVER))
    command = [sys.executable, "-B", "-m", "palier.cli", "run", "--no-uv", "--port", str(port)]
    proc = subprocess.Popen([*command, *flags, str(script)], env=env, cwd=cwd)
    try:
        _wait_health(port)
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


async def _reactive_edit(ws, run, intent, values):
    version = run["native"]
    stamp = {"id": intent, "v": 1, "generation": version["generation"], "base": version["revision"]}
    await ws.send(json.dumps({**values, "__palier_event__": stamp}))
    # Start empty to assert exactly which leaves crossed the wire.
    return await _recv_until_idle(ws)


def test_reactive_cli_mount_once_deltas_rejections_and_reconnect(tmp_path):
    app = tmp_path / "devis.py"
    sample = (ROOT / "examples/reactive/app.py").read_text()
    app.write_text('with open("mounts", "a") as log: print("mounted", file=log)\n' + sample)

    async def scenario(port):
        url = f"ws://127.0.0.1:{port}/ws"
        async with websockets.connect(url) as first, websockets.connect(url) as second:
            sid = json.loads(await asyncio.wait_for(first.recv(), 5))["sid"]
            assert json.loads(await asyncio.wait_for(second.recv(), 5))["sid"] != sid
            ui, initial = await _recv_until_idle(first)
            other, right = await _recv_until_idle(second)
            assert initial["native"]["v"] == 1 and "api" not in initial["native"]
            assert initial["execution"]["schema"] == "palier-reactive/v1"
            assert initial["native"]["generation"] != right["native"]["generation"]
            assert all(e["kind"] != "error" for e in ui.values()), ui
            ids = {e["kind"]: key for key, e in ui.items()}
            slider, metric, price = ids["slider"], ids["metric"], ids["number_input"]
            assert ui[metric]["props"]["value"] == other[metric]["props"]["value"] == "100.00 €"
            delta, changed = await _reactive_edit(first, initial, "quantity", {slider: 7})
            assert set(delta) == {slider, metric}
            assert delta[metric]["props"]["value"] == "175.00 €"
            assert changed["native"]["event"] == "quantity"
            assert changed["native"]["revision"] == 2
            assert changed["execution"]["last"]["evaluated"] == [ui[metric]["props"]["_inspect_node"]]
            assert changed["ran"] == 2 and changed["total"] == 3
            for ws, version, values, reason in (
                (first, initial, {slider: 90}, "stale_view"),
                (second, initial, {slider: 90}, "stale_view"),
                (first, changed, {price: 5, slider: 101}, "invalid_input"),
            ):
                delta, refused = await _reactive_edit(ws, version, "bad", values)
                assert not delta and refused["rejected"] == reason
            delta, stable = await _reactive_edit(first, changed, "same", {slider: 7})
            assert not delta and stable["ran"] == 0
            delta, _ = await _reactive_edit(second, right, "price", {price: 20})
            assert delta[metric]["props"]["value"] == "80.00 €"
        async with websockets.connect(f"{url}?sid={sid}") as ws:
            assert json.loads(await asyncio.wait_for(ws.recv(), 5))["resumed"]
            restored, latest = await _recv_until_idle(ws)
            assert latest["native"]["revision"] == stable["native"]["revision"]
            assert restored[metric]["props"]["value"] == "175.00 €"
            delta, _ = await _reactive_edit(ws, latest, "more", {slider: 8})
            assert delta[metric]["props"]["value"] == "200.00 €"
        assert (tmp_path / "mounts").read_text().splitlines() == ["mounted", "mounted"]

    with _reactive_server(app, tmp_path, "--inspect") as port:
        asyncio.run(scenario(port))


def test_reactive_project_sales_arrow_filter_and_export(tmp_path):
    pytest.importorskip("polars")

    def fetch(url):
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.read()

    async def scenario(port):
        async with websockets.connect(f"ws://127.0.0.1:{port}/ws") as ws:
            sid = json.loads(await asyncio.wait_for(ws.recv(), 5))["sid"]
            ui, initial = await _recv_until_idle(ws)
            assert initial["native"]["v"] == 1 and "api" not in initial["native"] and "execution" not in initial
            assert all(e["kind"] != "error" and "_inspect_node" not in e["props"] for e in ui.values()), ui
            ids = {e["kind"]: key for key, e in ui.items()}
            table = ids["dataframe"]
            assert ui[table]["props"]["rows"] == 3
            delta, changed = await _reactive_edit(ws, initial, "south", {ids["selectbox"]: "South"})
            assert changed["native"]["revision"] == 2
            metrics = {e["props"]["value"] for e in delta.values() if e["kind"] == "metric"}
            assert metrics == {"3250.00 €", "4"}
            chart = delta[ids["chart"]]["props"]
            assert dict(zip(chart["x"], chart["series"][0]["values"], strict=True)) == {
                "Desk": 950, "Stool": 900, "Lamp": 1400,
            }
            ref = delta[table]["props"]["ref"]
            assert ref != ui[table]["props"]["ref"]
            url = f"http://127.0.0.1:{port}/table/{sid}/{ref}"
            page = json.loads(await asyncio.to_thread(fetch, f"{url}?offset=0&limit=2&sort=2&desc=true"))
            assert page["total"] == 4 and page["rows"] == [["South", "Lamp", "1400"], ["South", "Desk", "950"]]
            csv = await asyncio.to_thread(fetch, f"{url}/export?format=csv")
            assert csv.count(b"South") == 4 and b"North" not in csv
            xlsx = await asyncio.to_thread(fetch, f"{url}/export?format=xlsx")
            with zipfile.ZipFile(io.BytesIO(xlsx)) as book:
                sheet = book.read("xl/worksheets/sheet1.xml")
            assert sheet.count(b"South") == 4 and b"North" not in sheet

    with _reactive_server(ROOT / "examples/reactive/sales.py", tmp_path, "--isolate-sessions") as port:
        asyncio.run(scenario(port))


def test_parquet_live_sharing_is_local_to_a_worker_and_a_file_revision(tmp_path):
    pl = pytest.importorskip("polars")
    path = tmp_path / "input.parquet"
    pl.DataFrame({"team": ["N", "S"], "id": [1, 2]}).write_parquet(path)
    script = tmp_path / "rows.py"
    script.write_text(textwrap.dedent("""
        import palier as p
        team = p.select("Team", ["N", "S"], key="team")
        p.table(p.data("input.parquet").where(team=team), row_key="id", key="t")
    """))

    def values(ui):
        return [int(row[1]) for row in ui["k:t"]["props"]["initial_page"]["rows"]]

    async def scenario(port):
        url = f"ws://127.0.0.1:{port}/ws"
        async with websockets.connect(url) as first:
            ui, run = await _recv_until_idle(first)
            assert values(ui) == [1] and run["execution"]["work"]["scans"] == 1
            async with websockets.connect(url) as other:
                right, joined = await _recv_until_idle(other)
                assert values(right) == [1] and joined["execution"]["work"]["parquet_hits"] == 1
                changed, _ = await _reactive_edit(other, joined, "south", {"k:team": "S"})
                assert values(changed) == [2]
                updated = path.with_suffix(".next")
                pl.DataFrame({"team": ["N", "S"], "id": [3, 4]}).write_parquet(updated)
                mtime = path.stat().st_mtime_ns
                os.utime(updated, ns=(mtime, mtime))
                updated.replace(path)
                refreshed = await asyncio.gather(_recv_until_idle(first), _recv_until_idle(other))
                # Named filters survive refresh independently. Distinct predicates
                # now require two plans; neither session should scan its default first.
                assert [values(view) for view, _ in refreshed] == [[3], [4]]
                assert [r["execution"]["work"]["scans"] for _, r in refreshed] == [1, 1]

    with _reactive_server(script, tmp_path, "--inspect", "--workers", "1") as port:
        asyncio.run(scenario(port))


def test_reactive_linked_projections_retire_http_handles_and_restore_base(tmp_path):
    pytest.importorskip("polars")
    script = tmp_path / "linked.py"
    script.write_text(textwrap.dedent("""
        import palier as p
        import polars as pl
        d = p.data(pl.DataFrame({"team": ["N","S","N"], "id": [1,2,3]}))
        bars = p.bar(d, x="team", y="id", select="team", key="areas")
        view = d.where(team=bars.selection)
        p.metric("Rows", view.count())
        p.metric("Sum", view.sum("id"))
        p.table(view, row_key="id", key="rows")
    """))

    def fetch(url):
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.read()

    async def scenario(port):
        url = f"ws://127.0.0.1:{port}/ws"
        async with websockets.connect(url) as first, websockets.connect(url) as other:
            sid = json.loads(await asyncio.wait_for(first.recv(), 5))["sid"]
            sid2 = json.loads(await asyncio.wait_for(other.recv(), 5))["sid"]
            ui, run = await _recv_until_idle(first)
            original, _ = await _recv_until_idle(other)
            root = ui["k:rows"]["props"]["ref"]
            assert root == original["k:rows"]["props"]["ref"]
            version = ui["k:areas"]["props"]["data_version"]
            previous = root
            for name, rows, ids, size in (
                ("north", [0], [1, 3], 8), ("south", [1], [2], 4), ("all", [], [1, 2, 3], 0)
            ):
                change = {"k:areas": {"data_version": version, "selection": {"rows": rows}}}
                delta, run = await _reactive_edit(first, run, name, change)
                props = delta["k:rows"]["props"]
                ref = props["ref"]
                assert (ref == root) == (not rows)
                assert ref != previous
                assert [int(r[1]) for r in props["initial_page"]["rows"]] == ids
                last = run["execution"]["last_work"]
                assert last["table_bytes"] == 0 and last["slice_bytes"] == size
                assert last["aggregates"] == 2 and last["aggregate_plans"] == 1
                assert last["browser_bytes"] > 0 and run["execution"]["resident_table_bytes"] > 0
                base = f"http://127.0.0.1:{port}/table"
                endpoint = f"{base}/{sid}/{ref}?offset=0&limit=200&sort=1&desc=true"
                page = json.loads(await asyncio.to_thread(fetch, endpoint))
                assert [int(r[1]) for r in page["rows"]] == ids[::-1]
                with pytest.raises(urllib.error.HTTPError) as error:
                    await asyncio.to_thread(fetch, f"{base}/{sid}/{previous}/export?format=csv")
                assert error.value.code == 404
                if rows:
                    with pytest.raises(urllib.error.HTTPError) as error:
                        await asyncio.to_thread(fetch, f"{base}/{sid2}/{ref}")
                    assert error.value.code == 404
                assert json.loads(await asyncio.to_thread(fetch, f"{base}/{sid2}/{root}"))["total"] == 3
                previous = ref

    with _reactive_server(script, tmp_path, "--inspect", "--isolate-sessions") as port:
        asyncio.run(scenario(port))


@pytest.mark.parametrize("flags", [(), ("--isolate-sessions",)])
def test_reactive_async_receipts_filter_race_and_mutation(tmp_path, flags):
    script = tmp_path / "async_app.py"
    script.write_text("""
import palier as p, asyncio
n = p.number("N", value=3, key="n")
@p.query(inputs={"n":n})
async def doubled(n): return n*2
p.metric("Double", doubled)
@p.command
async def save(ctx, value):
    with open("writes", "a") as out:
        print(ctx.intent_id, value, file=out)
    return value
p.button("Submit", command=save, key="send", args=(n,))
p.text(save.result)
""")

    async def scenario(port):
        url = f"ws://127.0.0.1:{port}/ws"
        async with websockets.connect(url) as ws:
            ui, mount = await _recv_until_idle(ws)
            assert mount["native"]["pending"] and any(e["kind"] == "spinner" for e in ui.values()), ui
            delta, ready = await _recv_until_idle(ws)
            assert ready["native"]["background"]
            assert next(iter(delta.values()))["props"]["value"] == "6"
            # Same race, distinct semantics: don't replay a command, but
            # accept a control if there was only an intervening async read.
            click = {"k:send": True}
            _, stale = await _reactive_edit(ws, mount, "stale", click)
            assert stale["rejected"] == "stale_view"
            _, editing = await _reactive_edit(ws, mount, "n", {"k:n": 4})
            assert editing["native"]["event"] == "n" and not editing.get("rejected")
            _, fresh = await _recv_until_idle(ws)
            delta, receipt = await _reactive_edit(ws, fresh, "abc", click)
            assert delta["k:send"]["props"]["pending"]
            assert receipt["native"]["event"] == "abc"
            delta, final = await _recv_until_idle(ws)
            assert not delta["k:send"]["props"]["disabled"]
            assert final["native"]["background"]
            _, duplicate = await _reactive_edit(ws, final, "abc", click)
            assert duplicate["rejected"] == "invalid_input"
            assert (tmp_path / "writes").read_text().splitlines() == ["abc 4"]

    with _reactive_server(script, tmp_path, *flags) as port:
        asyncio.run(scenario(port))


@pytest.mark.parametrize("flags", [(), ("--isolate-sessions",)])
def test_reactive_disconnect_cancels_pending_read_and_resume_keeps_session(tmp_path, flags):
    script = tmp_path / "async_app.py"
    script.write_text("""
import palier as p, asyncio
from pathlib import Path
attempt = []
@p.query
async def load(ctx):
    attempt.append(True)
    if len(attempt)==1:
        Path("started").touch()
        try:
            await asyncio.Event().wait()
        finally:
            if ctx.cancel_token.is_set():
                Path("cancelled").touch()
    return len(attempt)
p.metric("Attempt",load)
""")

    async def signal(name):
        async with asyncio.timeout(6):
            while not (tmp_path / name).exists():
                await asyncio.sleep(0.01)

    async def scenario(port):
        url = f"ws://127.0.0.1:{port}/ws"
        async with websockets.connect(url) as ws:
            sid = json.loads(await asyncio.wait_for(ws.recv(), 5))["sid"]
            _, mount = await _recv_until_idle(ws)
            assert mount["native"]["pending"]
            await signal("started")
        await signal("cancelled")
        async with websockets.connect(f"{url}?sid={sid}") as ws:
            assert json.loads(await asyncio.wait_for(ws.recv(), 5))["resumed"]
            ui, info = await _recv_until_idle(ws)
            for _ in range(3):
                if any(e["kind"] == "metric" for e in ui.values()):
                    break
                ui, info = await _recv_until_idle(ws, ui)
            assert not info["native"].get("pending")
            assert next(e for e in ui.values() if e["kind"] == "metric")["props"]["value"] == "2"

    with _reactive_server(script, tmp_path, *flags) as port:
        asyncio.run(scenario(port))


def test_reactive_hot_reload_toml_changes_warehouse_projection_without_touching_script(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    with duckdb.connect(str(tmp_path / "demo.db")) as db:
        db.execute("CREATE TABLE a AS SELECT 1 AS id")
        db.execute("CREATE TABLE b AS SELECT * FROM range(3)")
    script, config = tmp_path / "app.py", tmp_path / "palier.toml"
    script.write_text('import palier as p\np.metric("N", p.data("sales").count())')

    def target(table):
        config.write_text(
            '[warehouses.sales]\ndriver="duckdb"\ndatabase="demo.db"\ntable="' + table + '"'
        )

    target("a")

    async def scenario(port):
        async with websockets.connect(f"ws://127.0.0.1:{port}/ws") as ws:

            async def metric():
                ui = {}
                for _ in range(3):
                    ui, _ = await _recv_until_idle(ws, ui)
                    for el in ui.values():
                        assert el["kind"] != "error", el
                        if el["kind"] == "metric":
                            return el["props"]["value"]

            assert await metric() == "1"
            original = config.stat()
            target("b")
            os.utime(config, ns=(original.st_atime_ns, original.st_mtime_ns))
            assert await metric() == "3"

    with _reactive_server(script, tmp_path) as port:
        asyncio.run(scenario(port))
