"""Sales, from a WebSocket send to the correct committed view. No browser timing claims."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import platform
import socket
import sys
import time
import urllib.request
from contextlib import AsyncExitStack
from pathlib import Path

import websockets
from palier.cli import _find_server
from palier.hashing import engine_build_stamp

if __package__:
    from .provenance import provenance
else:
    from provenance import provenance

logger = logging.getLogger(__name__)

EXPECTED = {
    "North": ("2280.00 €", 3, {"Desk": 1800, "Stool": 480}),
    "South": ("3250.00 €", 4, {"Desk": 950, "Stool": 900, "Lamp": 1400}),
    "West": ("3090.00 €", 3, {"Desk": 1600, "Stool": 390, "Lamp": 1100}),
}


def _get(port: int, endpoint: str) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/{endpoint}", timeout=5) as response:
        return json.load(response)


def _sample(pid, port):
    result = _get(port, "metrics")
    try:
        import psutil
    except ModuleNotFoundError as exc:
        if exc.name != "psutil":
            raise
        result["sum_process_rss"] = None
        return result

    server = psutil.Process(pid)
    rss = server.memory_info().rss
    partial = False
    for child in server.children(recursive=True):
        try:
            rss += child.memory_info().rss
        except psutil.NoSuchProcess:
            # An isolated session can end between enumeration and sampling.
            partial = True
    result["sum_process_rss"] = rss
    result["sum_process_rss_partial"] = partial
    return result


def _check(elements, region, run):
    amount, count, products = EXPECTED[region]
    props = {e["kind"]: e["props"] for e in elements.values()}
    metrics = {e["props"]["label"]: e["props"]["value"] for e in elements.values() if e["kind"] == "metric"}
    chart = props["chart"]
    if (run.get("cancelled") or run.get("rejected") or "error" in props
            or props["selectbox"]["value"] != region
            or metrics != {"Revenue": amount, "Orders": str(count)}
            or dict(zip(chart["x"], chart["series"][0]["values"], strict=True)) != products
            or props["dataframe"]["rows"] != count):
        raise ValueError(f"Incorrect or incomplete view: {region}")


class Client:
    def __init__(self):
        self.version = {}
        self.elements = {}
        self.sid = ""
        self.samples = []

    async def open(self, port, stack):
        start = time.perf_counter()
        self.channel = await stack.enter_async_context(websockets.connect(f"ws://127.0.0.1:{port}/ws"))
        await self.receive(start, "North", None)

    async def check_table(self, port):
        table = next(e["props"] for e in self.elements.values() if e["kind"] == "dataframe")
        page = await asyncio.to_thread(_get, port, f"table/{self.sid}/{table['ref']}?limit=10")
        rows = page["rows"]
        region = self.samples[-1]["region"]
        if len(rows) != table["rows"] or any(row[0] != region for row in rows):
            raise ValueError("Published table does not match the committed region")

    async def click(self, n):
        region = ("South", "West", "North")[n % 3]
        envelope = {"v": 1, "generation": self.version["generation"], "base": self.version["revision"], "id": str(n)}
        start = time.perf_counter()
        await self.channel.send(json.dumps({self.region_id: region, "__palier_event__": envelope}))
        await self.receive(start, region, envelope)

    async def receive(self, start, region, request):
        async with asyncio.timeout(30):
            size = 0
            while True:
                raw = await self.channel.recv()
                size += len(raw.encode() if isinstance(raw, str) else raw)
                msg = json.loads(raw)
                op = msg["op"]
                if op == "hello":
                    self.sid = msg["sid"]
                elif op == "snapshot":
                    self.elements = {e["id"]: e for e in msg["elements"]}
                elif op == "set":
                    self.elements[msg["id"]] = msg
                elif op == "del":
                    self.elements.pop(msg["id"], None)
                run = msg.get("run") or {}
                if run.get("busy") is False:
                    elapsed = (time.perf_counter() - start) * 1000
                    _check(self.elements, region, run)
                    self.region_id = next(k for k, e in self.elements.items() if e["kind"] == "selectbox")
                    self.version = run["native"]
                    if request and (self.version["event"] != request["id"]
                                    or self.version["revision"] != request["base"] + 1
                                    or self.version["generation"] != request["generation"]):
                        raise ValueError("unmatched application revision")
                    self.samples.append({"ms": elapsed, "wire_payload_bytes": size, "server_ms": run["ms"],
                                         "region": region, "executed": run["ran"], "total": run["total"]})
                    return


def distribution(times):
    ordered = sorted(times)
    return {f"p{q}": ordered[math.ceil(q / 100 * len(ordered)) - 1] for q in (50, 95)}


async def sample(app, count, repeats, inspect, workers=1, waves=1):
    with socket.socket() as vacant:
        vacant.bind(("127.0.0.1", 0))
        port = vacant.getsockname()[1]
    env = dict(os.environ, PALIER_WORKERS=str(workers), PALIER_SESSION_TTL_S="1", PALIER_INSPECT=str(int(inspect)))
    started = time.perf_counter()
    proc = await asyncio.create_subprocess_exec(
        _find_server(), "127.0.0.1", str(port), sys.executable, str(app),
        env=env, stdout=asyncio.subprocess.DEVNULL,
    )
    try:
        while proc.returncode is None and time.perf_counter() - started < 20:
            try:
                baseline = _sample(proc.pid, port)
                if baseline["ready_workers"] == workers:
                    break
            except OSError:
                pass
            await asyncio.sleep(.05)
        else:
            raise TimeoutError("Worker unavailable")
        startup = (time.perf_counter() - started) * 1000
        history, observations = [], []
        for wave in range(waves):
            clients = [Client() for _ in range(count)]
            async with AsyncExitStack() as stack:
                await asyncio.gather(*(client.open(port, stack) for client in clients))
                if len({c.sid for c in clients}) != count:
                    raise ValueError("Expected distinct sessions")
                for idx in range(repeats):
                    await asyncio.gather(*(client.click(idx) for client in clients))
                # Exercise the actual HTTP grant, outside the WebSocket timing window.
                await asyncio.gather(*(client.check_table(port) for client in clients))
                active = _sample(proc.pid, port)
                if active["publication_failures"] or active["lost_events"] or active["outstanding_events"]:
                    raise ValueError("Incomplete publication or unsettled event")
                if active["active_sessions"] != count or sum(active["worker_loads"]) != count:
                    raise ValueError("Lost session")
            end = time.monotonic() + 8
            while time.monotonic() < end:
                released = _sample(proc.pid, port)
                if not (released["total_sessions"] or released["table_cas_entries"] or any(released["worker_loads"])):
                    break
                await asyncio.sleep(.15)
            else:
                raise ValueError(f"Unreleased sessions, table entries or worker load after wave {wave+1}")
            if released["worker_exits"] or released["ready_workers"] != workers:
                raise ValueError("Unexpected worker exit")
            history.append({"active":active, "released":released})
            observations.extend(c.samples for c in clients)
        return {"sessions": count, "startup_ms": startup, "inspect": inspect,
                "open_ms": distribution([samples[0]["ms"] for samples in observations]),
                "interaction_ms": distribution([s["ms"] for samples in observations for s in samples[1:]]),
                "before": baseline, "active": active, "released": released,
                "history":history, "samples": observations}
    finally:
        if proc.returncode is None:
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=6)
        except TimeoutError:
            proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=6)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sessions", nargs="+", type=int, default=[1, 10, 50])
    parser.add_argument("--repeats", type=int, default=12)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--inspect", action="store_true")
    parser.add_argument("--waves", type=int, default=1)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    if min(*args.sessions, args.repeats, args.workers, args.waves) < 1:
        parser.error("Use positive limits")
    report = {"build": provenance(Path(_find_server())), "scope": "loopback WebSocket to committed UI model, no paint; HTTP table reads verified separately",
              "machine": platform.platform(), "python": platform.python_version(), "workers": args.workers, "waves":args.waves,
              "cpu_count": os.cpu_count(), "engine": engine_build_stamp(), "runs": [], "errors": []}
    app = Path(__file__).resolve().parents[2] / "examples/reactive/sales.py"
    for count in args.sessions:
        try:
            row = asyncio.run(sample(app, count, args.repeats, args.inspect, args.workers, args.waves))
            report["runs"].append(row)
            print(count, row["interaction_ms"], flush=True)
        except Exception as exc:
            logger.exception("Load sample failed for %d sessions", count)
            report["errors"].append({"sessions": count, "reason": repr(exc)})
        args.report.write_text(json.dumps(report, indent=2))
    return int(bool(report["errors"]))


if __name__ == "__main__":
    sys.exit(main())
