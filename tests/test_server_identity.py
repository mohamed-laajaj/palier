from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest
import websockets
from palier.cli import SERVER as SERVER_NAME

ROOT = Path(__file__).resolve().parents[1]
HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _server_bin() -> Path:
    override = os.environ.get("PALIER_SERVER")
    if override:
        return Path(override)
    return ROOT / "server" / "target" / "release" / SERVER_NAME


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_hs256_jwt(payload: dict, secret: str) -> str:
    def b64u(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    header = b64u(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64u(json.dumps(payload, separators=(",", ":")).encode())
    sig = b64u(hmac.new(secret.encode(), f"{header}.{body}".encode(), hashlib.sha256).digest())
    return f"{header}.{body}.{sig}"


@contextmanager
def _live_server(script: Path, *, port: int | None = None, extra_env: dict[str, str] | None = None):
    binary = _server_bin()
    if not binary.exists():
        pytest.skip(f"palier-server binary not found at {binary}")
    port = _free_port() if port is None else port
    env = {**os.environ, "PYTHONPATH": str(ROOT / "python"), "PALIER_WORKERS": "1", **(extra_env or {})}
    proc = subprocess.Popen(
        [str(binary), "127.0.0.1", str(port), sys.executable, str(script)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 15.0
        while proc.poll() is None and time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=0.5) as resp:
                    if resp.status == 200:
                        break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError(f"palier-server failed to start on port {port}")
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


async def _hello(port: int, *, headers: dict[str, str] | None = None, sid: str = "") -> dict:
    url = f"ws://127.0.0.1:{port}/ws" + (f"?sid={sid}" if sid else "")
    async with websockets.connect(url, additional_headers=headers or {}) as ws:
        return json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))


def _app_script(tmp_path: Path) -> Path:
    script = tmp_path / "identity_app.py"
    script.write_text('import palier as p\np.text("ok")\n', encoding="utf-8")
    return script


def test_hello_replay_context_opacity_roles_and_live_cross_user_block(tmp_path: Path) -> None:
    script = _app_script(tmp_path)
    secret = secrets.token_hex(32)
    alice_mgr = _make_hs256_jwt(
        {"sub": "alice-id", "email": "alice@example.invalid", "roles": ["viewer", "manager", "viewer"], "exp": int(time.time()) + 300},
        secret,
    )
    alice_mgr_reordered = _make_hs256_jwt(
        {"sub": "alice-id", "email": "alice@example.invalid", "roles": ["manager", "viewer"], "exp": int(time.time()) + 300},
        secret,
    )
    alice_viewer = _make_hs256_jwt(
        {"sub": "alice-id", "email": "alice@example.invalid", "roles": ["viewer"], "exp": int(time.time()) + 300},
        secret,
    )
    bob = _make_hs256_jwt(
        {"sub": "bob-id", "email": "bob@example.invalid", "roles": ["viewer"], "exp": int(time.time()) + 300},
        secret,
    )

    with _live_server(script, extra_env={"PALIER_AUTH_MODE": "jwt", "PALIER_JWT_SECRET": secret}) as port:
        async def drive():
            h1 = await _hello(port, headers={"Authorization": f"Bearer {alice_mgr}"})
            h2 = await _hello(port, headers={"Authorization": f"Bearer {alice_mgr_reordered}"})
            h3 = await _hello(port, headers={"Authorization": f"Bearer {alice_viewer}"}, sid=h1["sid"])
            h4 = await _hello(port, headers={"Authorization": f"Bearer {bob}"})
            # Cross-user resume while session is live remains blocked.
            with pytest.raises(websockets.exceptions.InvalidHandshake):
                await _hello(port, headers={"Authorization": f"Bearer {bob}"}, sid=h1["sid"])
            return h1, h2, h3, h4

        h1, h2, h3, h4 = asyncio.run(drive())
        for frame in (h1, h2, h3, h4):
            ctx = frame.get("replay_context")
            assert isinstance(ctx, str) and HEX64.match(ctx), f"invalid replay_context: {frame}"
            for forbidden in ("alice-id", "bob-id", "example.invalid", "manager", "viewer"):
                assert forbidden not in ctx
        assert h1["replay_context"] == h2["replay_context"]
        assert h1["replay_context"] != h3["replay_context"]
        assert h3["resumed"] is False and h3["sid"] != h1["sid"]
        assert h1["replay_context"] != h4["replay_context"]
        assert h3["replay_context"] != h4["replay_context"]


def test_hello_replay_context_restart_and_mode_switches(tmp_path: Path) -> None:
    script = _app_script(tmp_path)
    port = _free_port()
    jwt_secret_1 = secrets.token_hex(32)
    jwt_secret_2 = secrets.token_hex(32)
    proxy_secret = secrets.token_hex(32)

    tok1 = _make_hs256_jwt({"sub": "alice", "roles": ["analyst"], "exp": int(time.time()) + 300}, jwt_secret_1)
    tok2 = _make_hs256_jwt({"sub": "alice", "roles": ["analyst"], "exp": int(time.time()) + 300}, jwt_secret_2)

    # HS256 restart with same secret keeps context; rotated secret invalidates it.
    with _live_server(script, port=port, extra_env={"PALIER_AUTH_MODE": "jwt", "PALIER_JWT_SECRET": jwt_secret_1}):
        c_jwt_1 = asyncio.run(_hello(port, headers={"Authorization": f"Bearer {tok1}"}))["replay_context"]
    with _live_server(script, port=port, extra_env={"PALIER_AUTH_MODE": "jwt", "PALIER_JWT_SECRET": jwt_secret_1}):
        c_jwt_1_restarted = asyncio.run(_hello(port, headers={"Authorization": f"Bearer {tok1}"}))["replay_context"]
    with _live_server(script, port=port, extra_env={"PALIER_AUTH_MODE": "jwt", "PALIER_JWT_SECRET": jwt_secret_2}):
        c_jwt_2 = asyncio.run(_hello(port, headers={"Authorization": f"Bearer {tok2}"}))["replay_context"]
    assert HEX64.match(c_jwt_1)
    assert c_jwt_1 == c_jwt_1_restarted
    assert c_jwt_1 != c_jwt_2

    # Local anonymous keeps a stable context distinct from authenticated modes.
    with _live_server(script, port=port, extra_env={"PALIER_AUTH_MODE": "none"}):
        c_anon_1 = asyncio.run(_hello(port))["replay_context"]
    with _live_server(script, port=port, extra_env={"PALIER_AUTH_MODE": "none"}):
        c_anon_2 = asyncio.run(_hello(port))["replay_context"]
    assert HEX64.match(c_anon_1)
    assert c_anon_1 == c_anon_2
    assert c_anon_1 != c_jwt_1

    # Headers mode with proxy secret survives restart; without secret it rotates per process.
    hdr_alice = {"X-Forwarded-User": "alice", "X-Forwarded-Groups": "analyst"}
    hdr_alice_sec = {**hdr_alice, "X-Palier-Proxy-Secret": proxy_secret}
    with _live_server(script, port=port, extra_env={"PALIER_AUTH_MODE": "headers", "PALIER_PROXY_SECRET": proxy_secret}):
        c_hdr_sec_1 = asyncio.run(_hello(port, headers=hdr_alice_sec))["replay_context"]
    with _live_server(script, port=port, extra_env={"PALIER_AUTH_MODE": "headers", "PALIER_PROXY_SECRET": proxy_secret}):
        c_hdr_sec_2 = asyncio.run(_hello(port, headers=hdr_alice_sec))["replay_context"]
    assert c_hdr_sec_1 == c_hdr_sec_2
    assert c_hdr_sec_1 not in (c_jwt_1, c_anon_1)

    with _live_server(script, port=port, extra_env={"PALIER_AUTH_MODE": "headers"}):
        async def probe_ephemeral():
            first = await _hello(port, headers=hdr_alice)
            second = await _hello(port, headers=hdr_alice)
            anon = await _hello(port)
            return first["replay_context"], second["replay_context"], anon["replay_context"]

        c_eph_1, c_eph_1_again, c_eph_unauth = asyncio.run(probe_ephemeral())
    with _live_server(script, port=port, extra_env={"PALIER_AUTH_MODE": "headers"}):
        c_eph_2 = asyncio.run(_hello(port, headers=hdr_alice))["replay_context"]
    assert c_eph_1 == c_eph_1_again
    assert c_eph_1 != c_eph_2
    assert c_eph_1 not in (c_hdr_sec_1, c_jwt_1, c_anon_1)
    assert c_eph_unauth is None


def test_hello_replay_context_rs256_rotates_on_restart(tmp_path: Path) -> None:
    crypto_rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    crypto_hashes = pytest.importorskip("cryptography.hazmat.primitives.hashes")
    crypto_padding = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.padding")

    def b64u(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    def int_b64u(val: int) -> str:
        return b64u(val.to_bytes((val.bit_length() + 7) // 8, "big"))

    key = crypto_rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = key.public_key().public_numbers()
    jwks_path = tmp_path / "jwks.json"
    jwks_path.write_text(
        json.dumps({"keys": [{"kty": "RSA", "kid": "k1", "use": "sig", "alg": "RS256", "n": int_b64u(pub.n), "e": int_b64u(pub.e)}]}),
        encoding="utf-8",
    )
    header = b64u(json.dumps({"alg": "RS256", "typ": "JWT", "kid": "k1"}, separators=(",", ":")).encode())
    body = b64u(json.dumps({"sub": "alice", "roles": ["viewer"], "exp": int(time.time()) + 300}, separators=(",", ":")).encode())
    sig = b64u(key.sign(f"{header}.{body}".encode(), crypto_padding.PKCS1v15(), crypto_hashes.SHA256()))
    tok = f"{header}.{body}.{sig}"

    script = _app_script(tmp_path)
    port = _free_port()
    env = {"PALIER_AUTH_MODE": "jwt", "PALIER_JWKS_FILE": str(jwks_path)}
    with _live_server(script, port=port, extra_env=env):
        c1 = asyncio.run(_hello(port, headers={"Authorization": f"Bearer {tok}"}))["replay_context"]
    with _live_server(script, port=port, extra_env=env):
        c2 = asyncio.run(_hello(port, headers={"Authorization": f"Bearer {tok}"}))["replay_context"]
    assert HEX64.match(c1) and HEX64.match(c2)
    assert c1 != c2


def test_session_check_header_and_mismatch_semantics(tmp_path: Path) -> None:
    import urllib.error

    def check(port: int, headers: dict[str, str]) -> tuple[int, str, str]:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/session-check", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                return resp.status, resp.headers.get("Cache-Control", ""), resp.headers.get("X-Palier-Session-Mismatch", "")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get("Cache-Control", ""), exc.headers.get("X-Palier-Session-Mismatch", "")

    script = _app_script(tmp_path)
    jwt_secret = secrets.token_hex(32)
    proxy_secret = secrets.token_hex(32)
    alice_mgr = {"Authorization": f"Bearer {_make_hs256_jwt({'sub': 'alice-id', 'roles': ['manager'], 'exp': int(time.time()) + 300}, jwt_secret)}"}
    alice_vwr = {"Authorization": f"Bearer {_make_hs256_jwt({'sub': 'alice-id', 'roles': ['viewer'], 'exp': int(time.time()) + 300}, jwt_secret)}"}
    bob = {"Authorization": f"Bearer {_make_hs256_jwt({'sub': 'bob-id', 'roles': ['viewer'], 'exp': int(time.time()) + 300}, jwt_secret)}"}

    with _live_server(script, extra_env={"PALIER_AUTH_MODE": "jwt", "PALIER_JWT_SECRET": jwt_secret}) as port:
        async def drive():
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws", additional_headers=alice_mgr) as ws:
                sid = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))["sid"]
                # Direct /ws?sid=<alice> remains HTTP 403.
                with pytest.raises(websockets.exceptions.InvalidStatus) as exc_info:
                    await _hello(port, headers=bob, sid=sid)
                assert exc_info.value.response.status_code == 403
                assert check(port, {**bob, "X-Palier-Session": sid}) == (403, "no-store", "1")
                assert check(port, {**alice_mgr, "X-Palier-Session": sid}) == (204, "no-store", "")
                assert check(port, {**alice_vwr, "X-Palier-Session": sid}) == (204, "no-store", "")
                assert check(port, {**bob, "X-Palier-Session": "f" * 32}) == (204, "no-store", "")
                assert check(port, bob) == (204, "no-store", "")
                assert check(port, {"X-Palier-Session": sid}) == (401, "no-store", "")
                assert check(port, {**bob, "X-Palier-Session": sid, "Origin": "https://evil.invalid"}) == (403, "no-store", "")

        asyncio.run(drive())

    hdr_alice = {"X-Palier-Proxy-Secret": proxy_secret, "X-Forwarded-User": "alice-id", "X-Forwarded-Groups": "manager"}
    hdr_bob = {"X-Palier-Proxy-Secret": proxy_secret, "X-Forwarded-User": "bob-id", "X-Forwarded-Groups": "viewer"}
    hdr_anon = {"X-Palier-Proxy-Secret": proxy_secret}
    hdr_bad_secret = {"X-Palier-Proxy-Secret": "wrong", "X-Forwarded-User": "bob-id"}
    with _live_server(script, extra_env={"PALIER_AUTH_MODE": "headers", "PALIER_PROXY_SECRET": proxy_secret}) as port:
        async def drive_hdr():
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws", additional_headers=hdr_alice) as ws:
                sid = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))["sid"]
                assert check(port, {**hdr_bob, "X-Palier-Session": sid}) == (403, "no-store", "1")
                assert check(port, {**hdr_anon, "X-Palier-Session": sid}) == (403, "no-store", "1")
                assert check(port, {**hdr_bad_secret, "X-Palier-Session": sid}) == (403, "no-store", "")
                assert check(port, {**hdr_alice, "X-Palier-Session": sid}) == (204, "no-store", "")

        asyncio.run(drive_hdr())

    with _live_server(script, extra_env={"PALIER_AUTH_MODE": "none"}) as port:
        assert check(port, {"X-Palier-Session": "1" * 32}) == (204, "no-store", "")
