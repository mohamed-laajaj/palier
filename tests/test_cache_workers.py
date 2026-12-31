"""Multi-worker query cache invalidation, identity boundaries and in-flight reads."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from test_server_boundaries import SERVER, _app, _run, _send
from test_server_protocol import _settled
from websockets.sync.client import connect

pytestmark = pytest.mark.skipif(not SERVER.is_file(), reason="build palier-server first")


def _pid_and_value(elements: dict[str, dict[str, Any]], prefix: str) -> tuple[str, str]:
    texts = [el["props"]["body"] for el in elements.values() if el.get("kind") == "text"]
    pid = next(text.removeprefix("pid:") for text in texts if text.startswith("pid:"))
    value = next(text for text in texts if text.startswith(prefix))
    return pid, value


def _counter_app(ttl: float) -> str:
    return f"""
        from pathlib import Path
        import os, palier as p

        p.text("pid:" + str(os.getpid()))

        @p.query(scope="global", ttl={ttl!r}, cache_key="counter")
        def counter():
            return "count:" + Path("value.txt").read_text(encoding="utf-8")

        @p.command(invalidates=[counter])
        def advance():
            Path("value.txt").write_text("2", encoding="utf-8")

        p.text(counter)
        p.button("Advance", command=advance, key="advance")
    """


@pytest.mark.parametrize(("workers", "ttl"), [(1, 60), (2, 60), (2, 0), (2, 0.25)])
def test_cache_freshness_after_a_write(tmp_path: Path, workers: int, ttl: float) -> None:
    (tmp_path / "value.txt").write_text("1", encoding="utf-8")
    with _app(tmp_path, _counter_app(ttl), workers=workers, PALIER_WATCH="0") as url:
        ws_url = url.replace("http:", "ws:") + "/ws"

        def visit(*, advance: bool = False) -> tuple[str, str]:
            with connect(ws_url) as ws:
                ws.recv(timeout=10)
                elems = _settled(ws)
                if advance:
                    _send(ws, {"k:advance": True})
                    elems.update(_settled(ws))
                return _pid_and_value(elems, "count:")

        first, before = visit()
        writer, written = visit(advance=True)
        assert before == "count:1" and written == "count:2"
        assert (first == writer) == (workers == 1)
        if ttl == 0.25:
            # Age the earlier completed read past its TTL, not an active request.
            time.sleep(ttl + 0.05)
        observed = dict(visit() for _ in range(workers))
        assert set(observed) == {first, writer}
        assert observed[writer] == "count:2"
        assert observed[first] == ("count:1" if first != writer and ttl == 60 else "count:2")


def test_user_scope_invalidation_preserves_other_identities_and_stays_worker_local(tmp_path: Path) -> None:
    (tmp_path / "alice.txt").write_text("1", encoding="utf-8")
    (tmp_path / "bob.txt").write_text("1", encoding="utf-8")
    source = """
        from pathlib import Path
        import os, palier as p

        p.text("pid:" + str(os.getpid()))

        @p.query(scope="user", ttl=60, cache_key="user_counter")
        def read(ctx):
            uid = ctx.user.id or "anon"
            return f"val:{uid}:" + Path(f"{uid}.txt").read_text(encoding="utf-8")

        @p.command(invalidates=[read])
        def bump_both():
            Path("alice.txt").write_text("2", encoding="utf-8")
            Path("bob.txt").write_text("2", encoding="utf-8")

        p.text(read)
        p.button("Bump", command=bump_both, key="bump")
    """
    with _app(tmp_path, source, workers=2, PALIER_AUTH_MODE="headers", PALIER_WATCH="0") as url:
        ws_url = url.replace("http:", "ws:") + "/ws"

        def visit(user: str, *, click: bool = False) -> tuple[str, str]:
            headers = {"X-Forwarded-User": user, "X-Forwarded-Groups": "reader"}
            with connect(ws_url, additional_headers=headers) as ws:
                ws.recv(timeout=10)
                elems = _settled(ws)
                pid, val = _pid_and_value(elems, "val:")
                if click:
                    _send(ws, {"k:bump": True})
                    elems.update(_settled(ws))
                    _, val = _pid_and_value(elems, "val:")
                return pid, val

        # Warm both users on both workers, then have alice mutate on the second worker.
        warm: dict[tuple[str, str], str] = {}
        alice_mut_pid: str | None = None
        for user in ("alice", "bob", "bob"):
            pid, val = visit(user)
            warm[(user, pid)] = val
        alice_mut_pid, alice_after = visit("alice", click=True)
        assert alice_after == "val:alice:2"
        all_pids = {pid for _, pid in warm} | {alice_mut_pid}
        assert len(all_pids) == 2
        other_pid = next(pid for pid in all_pids if pid != alice_mut_pid)
        assert warm[("alice", other_pid)] == "val:alice:1"
        assert warm[("bob", alice_mut_pid)] == "val:bob:1"
        assert warm[("bob", other_pid)] == "val:bob:1"

        # Probe every (user, worker) pair after alice's command on alice_mut_pid.
        after: dict[tuple[str, str], str] = {("alice", alice_mut_pid): alice_after}
        for user in ("alice", "bob", "bob", "alice", "bob", "alice"):
            if len(after) == 4:
                break
            pid, val = visit(user)
            after[(user, pid)] = val

        assert after == {
            ("alice", alice_mut_pid): "val:alice:2",
            ("bob", alice_mut_pid): "val:bob:1",
            ("alice", other_pid): "val:alice:1",
            ("bob", other_pid): "val:bob:1",
        }


@pytest.mark.parametrize("workers", [1, 2])
def test_inflight_read_invalidation_detaches_same_worker_but_not_sibling_worker(
    tmp_path: Path, workers: int
) -> None:
    (tmp_path / "value.txt").write_text("1", encoding="utf-8")
    source = """
        from pathlib import Path
        import os, time, palier as p

        p.text("pid:" + str(os.getpid()))

        @p.query(scope="global", ttl=60, cache_key="inflight")
        def counter(ctx):
            val = Path("value.txt").read_text(encoding="utf-8")
            if val == "1" and not Path("started").exists():
                Path("started").write_text(str(os.getpid()), encoding="utf-8")
                deadline = time.monotonic() + 6
                while not Path("release").exists():
                    if time.monotonic() >= deadline:
                        raise TimeoutError("read was never released")
                    if ctx.cancel_token.is_set():
                        break
                    time.sleep(0.01)
            return "count:" + val

        @p.command(invalidates=[counter])
        def advance():
            Path("value.txt").write_text("2", encoding="utf-8")

        p.text(counter)
        p.button("Advance", command=advance, key="advance")
    """
    with _app(tmp_path, source, workers=workers, PALIER_WATCH="0") as url:
        ws_url = url.replace("http:", "ws:") + "/ws"
        with connect(ws_url) as ws1:
            ws1.recv(timeout=10)
            first_elems, _ = _run(ws1)
            e1 = {el["id"]: el for el in first_elems}
            pid1 = next(
                el["props"]["body"].removeprefix("pid:")
                for el in e1.values()
                if el.get("kind") == "text" and el["props"]["body"].startswith("pid:")
            )
            deadline = time.monotonic() + 5
            while not (tmp_path / "started").exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert (tmp_path / "started").exists()

            with connect(ws_url) as ws2:
                ws2.recv(timeout=10)
                second_elems, second_run = _run(ws2)
                e2 = {el["id"]: el for el in second_elems}
                pid2 = next(
                    el["props"]["body"].removeprefix("pid:")
                    for el in e2.values()
                    if el.get("kind") == "text" and el["props"]["body"].startswith("pid:")
                )
                assert (pid1 == pid2) == (workers == 1)
                if workers == 2 and second_run["native"].get("pending"):
                    e2.update(_settled(ws2))
                _send(ws2, {"k:advance": True})
                e2.update(_settled(ws2))
                _, val2 = _pid_and_value(e2, "count:")
                assert val2 == "count:2"

            # Release ws1's pre-invalidation in-flight read of "1".
            (tmp_path / "release").write_text("go", encoding="utf-8")
            e1.update(_settled(ws1))
            _, val1 = _pid_and_value(e1, "count:")
            assert val1 == "count:1"

        # A new session routed back to pid1 sees the exact worker-local cache state.
        observed_on_pid1: str | None = None
        for _ in range(3):
            with connect(ws_url) as ws3:
                ws3.recv(timeout=10)
                pid3, val3 = _pid_and_value(_settled(ws3), "count:")
                if pid3 == pid1:
                    observed_on_pid1 = val3
                    break
        assert observed_on_pid1 == ("count:2" if workers == 1 else "count:1")
