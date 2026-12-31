from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import socket
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest
import websockets
from palier.cli import SERVER as SERVER_NAME

ROOT = Path(__file__).resolve().parents[1]
SERVER = Path(os.environ.get("PALIER_SERVER") or ROOT / "server" / "target" / "release" / SERVER_NAME)


@contextmanager
def live_server(script: Path, *, extra_env: dict[str, str] | None = None):
    if not SERVER.exists():
        pytest.skip("palier-server release binary not built")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "PYTHONPATH": str(ROOT / "python"), **(extra_env or {})}
    prefix = env.get("PALIER_BASE_PATH", "").rstrip("/")
    proc = subprocess.Popen(
        [str(SERVER), "127.0.0.1", str(port), sys.executable, str(script)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(120):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{prefix}/health", timeout=0.5):
                    break
            except OSError:
                time.sleep(0.05)
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


async def _recv_until_done(ws, state: dict[str, dict] | None = None):
    elems = {} if state is None else state
    last_query = None
    while True:
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=6.0))
        op = msg.get("op")
        if op == "snapshot":
            elems.clear()
            for el in msg.get("elements", []):
                elems[el["id"]] = el
            if msg.get("query") is not None:
                last_query = msg["query"]
            if msg.get("run") and msg["run"].get("busy") is False and not msg["run"].get("native", {}).get("pending"):
                return elems, msg["run"], last_query
        elif op == "set":
            elems[msg["id"]] = msg
        elif op == "del":
            elems.pop(msg["id"], None)
        elif op == "query":
            last_query = msg.get("params")
        elif op == "run" and msg.get("run", {}).get("busy") is False and not msg["run"].get("native", {}).get("pending"):
            return elems, msg["run"], last_query


def _make_hs256_jwt(payload: dict, secret: str) -> str:
    def b64u(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")

    header = b64u(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64u(json.dumps(payload, separators=(",", ":")).encode())
    sig = b64u(hmac.new(secret.encode(), f"{header}.{body}".encode(), hashlib.sha256).digest())
    return f"{header}.{body}.{sig}"


def test_e2e_auth_headers_and_jwt_rbac_isolation(tmp_path):
    script = tmp_path / "rbac.py"
    script.write_text(textwrap.dedent("""
        import palier as pal

        @pal.query(scope="user", ttl=60)
        async def identity(ctx):
            return ctx.user.email or "anon", "admin" in ctx.user.roles

        @pal.view
        def content():
            who, is_admin = identity()
            pal.text(f"user={who}|admin={is_admin}")
            if is_admin:
                pal.text("SECRET_ADMIN_DATA")
    """).strip() + "\n")

    # Header auth mode
    with live_server(script, extra_env={"PALIER_AUTH_MODE": "headers"}) as port:
        async def drive():
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/ws",
                additional_headers={"X-Forwarded-User": "u1", "X-Forwarded-Email": "alice@example.org", "X-Forwarded-Groups": "admin,data"},
            ) as ws_a:
                await ws_a.recv()
                ea, _, _ = await _recv_until_done(ws_a)
                texts_a = [e["props"]["body"] for e in ea.values() if e.get("kind") == "text"]

            async with websockets.connect(
                f"ws://127.0.0.1:{port}/ws",
                additional_headers={"X-Forwarded-User": "u2", "X-Forwarded-Email": "bob@example.org", "X-Forwarded-Groups": "viewer"},
            ) as ws_b:
                await ws_b.recv()
                eb, _, _ = await _recv_until_done(ws_b)
                texts_b = [e["props"]["body"] for e in eb.values() if e.get("kind") == "text"]
            return texts_a, texts_b

        ta, tb = asyncio.run(drive())
        assert "user=alice@example.org|admin=True" in ta
        assert "SECRET_ADMIN_DATA" in ta
        assert "user=bob@example.org|admin=False" in tb
        assert "SECRET_ADMIN_DATA" not in tb

    # HS256 JWT auth mode
    secret = "super-secret-palier-test-key"
    tok = _make_hs256_jwt({"sub": "jwt-42", "email": "jwt@example.org", "roles": ["admin"], "exp": int(time.time()) + 300}, secret)
    with live_server(script, extra_env={"PALIER_AUTH_MODE": "jwt", "PALIER_JWT_SECRET": secret}) as port:
        async def drive_jwt():
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/ws",
                additional_headers={"Authorization": f"Bearer {tok}"},
            ) as ws:
                await ws.recv()
                e, _, _ = await _recv_until_done(ws)
                return [x["props"]["body"] for x in e.values() if x.get("kind") == "text"]

        t_jwt = asyncio.run(drive_jwt())
        assert "user=jwt@example.org|admin=True" in t_jwt
        assert "SECRET_ADMIN_DATA" in t_jwt

def test_native_session_reopened_after_role_change_starts_on_a_fresh_projection(tmp_path):
    script = tmp_path / "native_roles.py"
    script.write_text('''import palier as p
@p.query(scope="user", ttl=60)
async def total(ctx):
    return 6 if "manager" in ctx.user.roles else 1

@p.view
def inventory():
    p.metric("Stock", total())
    if total() == 6:
        p.metric("Projection", 15)
''')
    with live_server(script, extra_env={"PALIER_AUTH_MODE":"headers", "PALIER_WORKERS":"2"}) as port:
        async def drive():
            sid, previous = "", None
            for role, expected in (("manager","6"),("viewer","1"),("manager","6")):
                url = f"ws://127.0.0.1:{port}/ws" + (f"?sid={sid}" if sid else "")
                headers = {"X-Forwarded-User":"pilot", "X-Forwarded-Groups":role}
                async with websockets.connect(url, additional_headers=headers) as ws:
                    hello = json.loads(await asyncio.wait_for(ws.recv(),timeout=5))
                    assert not hello["resumed"] and hello["sid"] != sid
                    screen, run, _ = await _recv_until_done(ws)
                    metrics = {e["props"]["label"]:e["props"]["value"] for e in screen.values() if e["kind"] == "metric"}
                    assert metrics["Stock"] == expected
                    assert ("Projection" in metrics) == (role == "manager")
                    assert run["native"]["generation"] != previous
                    sid, previous = hello["sid"], run["native"]["generation"]
        asyncio.run(drive())
