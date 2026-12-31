"""End-to-end JWT lifetime enforcement and permissive startup warning tests (PAL-007, PAL-016)."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import secrets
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
from test_server_identity import _make_hs256_jwt, _server_bin

ROOT = Path(__file__).resolve().parents[1]
WS_CLOSE_TOKEN_EXPIRED = 4401


def _free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return sock.getsockname()[1]


def _http_probe(url: str, *, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str]]:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}


@contextmanager
def _live_server(
    script: Path,
    *,
    host: str = "127.0.0.1",
    extra_env: dict[str, str] | None = None,
):
    binary = _server_bin()
    if not binary.exists():
        pytest.skip(f"palier-server binary not found at {binary}")
    port = _free_port(host)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PALIER_")}
    env.update(
        PYTHONPATH=str(ROOT / "python"),
        PALIER_WORKERS="1",
        PALIER_WATCH="0",
        **(extra_env or {}),
    )
    proc = subprocess.Popen(
        [str(binary), host, str(port), sys.executable, str(script)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    logs: dict[str, str] = {"stdout": "", "stderr": ""}
    try:
        deadline = time.monotonic() + 12.0
        while proc.poll() is None and time.monotonic() < deadline:
            try:
                status, _ = _http_probe(f"http://127.0.0.1:{port}/ready")
                if status == 200:
                    break
            except OSError:
                time.sleep(0.05)
        else:
            out, err = proc.communicate(timeout=3)
            raise RuntimeError(f"palier-server failed to start (rc={proc.returncode}): {err}")
        yield port, logs
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate(timeout=5)
        else:
            out, err = proc.communicate(timeout=5)
        logs["stdout"] = out
        logs["stderr"] = err


async def _recv_settled(ws, state: dict[str, dict] | None = None, timeout: float = 6.0):
    elems = {} if state is None else state
    while True:
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
        op = msg.get("op")
        if op == "snapshot":
            elems.clear()
            for el in msg.get("elements", []):
                elems[el["id"]] = el
            if msg.get("run") and msg["run"].get("busy") is False and not msg["run"].get("native", {}).get("pending"):
                return elems, msg["run"]
        elif op == "set":
            elems[msg["id"]] = msg
        elif op == "del":
            elems.pop(msg["id"], None)
        elif op == "run" and msg.get("run", {}).get("busy") is False and not msg["run"].get("native", {}).get("pending"):
            return elems, msg["run"]


def _event_frame(view: dict, event_id: str, values: dict) -> str:
    return json.dumps(
        {
            **values,
            "__palier_event__": {
                "id": event_id,
                "v": 1,
                "generation": view["generation"],
                "base": view["revision"],
            },
        }
    )


async def _wait_for_close(ws, *, timeout: float) -> websockets.exceptions.ConnectionClosed:
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("WebSocket did not close before timeout")
        try:
            await asyncio.wait_for(ws.recv(), timeout=remaining)
        except websockets.exceptions.ConnectionClosed as exc:
            return exc


def _command_app(tmp_path: Path) -> tuple[Path, Path]:
    receipts = tmp_path / "receipts.log"
    script = tmp_path / "lifetime_app.py"
    script.write_text(
        textwrap.dedent(
            f"""
            from pathlib import Path
            import palier as p
            import pyarrow as pa

            receipts = Path({str(receipts)!r})
            n = p.slider("N", 1, 10, 2, key="n")

            @p.command
            def commit():
                with receipts.open("a", encoding="utf-8") as fh:
                    fh.write(f"n={{n()}}\\n")

            p.button("Commit", command=commit, key="commit")
            p.text(p.derived(lambda: f"n={{n()}}"))
            p.table(pa.table({{"id": [1, 2], "v": ["a", "b"]}}), row_key="id", key="t")
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    return script, receipts


def _minimal_app(tmp_path: Path) -> Path:
    script = tmp_path / "minimal_app.py"
    script.write_text('import palier as p\np.text("ok")\n', encoding="utf-8")
    return script


def test_expired_jwt_closes_open_websocket_and_blocks_post_expiry_command(tmp_path: Path) -> None:
    script, receipts = _command_app(tmp_path)
    secret = secrets.token_hex(32)

    with _live_server(
        script,
        extra_env={"PALIER_AUTH_MODE": "jwt", "PALIER_JWT_SECRET": secret, "PALIER_JWT_REQUIRE_EXP": "1"},
    ) as (port, logs):
        exp = math.ceil(time.time()) + 2
        tok = _make_hs256_jwt({"sub": "alice", "roles": ["editor"], "exp": exp}, secret)
        auth = {"Authorization": f"Bearer {tok}"}

        async def drive():
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws", additional_headers=auth) as ws:
                hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
                sid = hello["sid"]
                elems, run = await _recv_settled(ws)
                ref = next(e["props"]["ref"] for e in elems.values() if e.get("kind") == "dataframe")
                view = run["native"]

                # Before exp: HTTP and WebSocket commands succeed.
                table_before, _ = _http_probe(f"http://127.0.0.1:{port}/table/{sid}/{ref}?limit=1", headers=auth)
                assert table_before == 200
                await ws.send(_event_frame(view, "before-exp", {"k:commit": True}))
                elems, run = await _recv_settled(ws, elems)
                view = run["native"]
                assert receipts.read_text(encoding="utf-8").splitlines() == ["n=2"]

                # At exp: server proactively closes the live WebSocket with code 4401.
                closed = await _wait_for_close(ws, timeout=max(1.0, exp - time.time()) + 3.0)
                assert closed.rcvd is not None
                assert closed.rcvd.code == WS_CLOSE_TOKEN_EXPIRED
                assert closed.rcvd.reason == "token expired"

                # Attempting to send a post-expiry command fails and executes nothing.
                with pytest.raises(websockets.exceptions.ConnectionClosed):
                    await ws.send(_event_frame(view, "after-exp", {"k:commit": True}))

                # Counter-proof: HTTP routes, /session-check, and new WebSockets reject the expired token with 401.
                table_after, _ = _http_probe(f"http://127.0.0.1:{port}/table/{sid}/{ref}?limit=1", headers=auth)
                check_after, check_hdrs = _http_probe(
                    f"http://127.0.0.1:{port}/session-check",
                    headers={**auth, "X-Palier-Session": sid},
                )
                assert table_after == 401
                assert check_after == 401
                assert "x-palier-session-mismatch" not in check_hdrs
                with pytest.raises(websockets.exceptions.InvalidStatus) as new_ws_err:
                    async with websockets.connect(f"ws://127.0.0.1:{port}/ws", additional_headers=auth):
                        pass
                assert new_ws_err.value.response.status_code == 401

        asyncio.run(drive())
        time.sleep(0.2)
        assert receipts.read_text(encoding="utf-8").splitlines() == ["n=2"]

    assert secret not in logs["stderr"]
    assert tok not in logs["stderr"]


def test_two_connections_same_session_enforce_independent_exp_and_renewal_resumes(tmp_path: Path) -> None:
    script, receipts = _command_app(tmp_path)
    secret = secrets.token_hex(32)

    with _live_server(
        script,
        extra_env={"PALIER_AUTH_MODE": "jwt", "PALIER_JWT_SECRET": secret, "PALIER_JWT_REQUIRE_EXP": "1"},
    ) as (port, logs):
        now = math.ceil(time.time())
        short_exp = now + 2
        tok_short = _make_hs256_jwt({"sub": "alice", "roles": ["manager"], "exp": short_exp}, secret)
        tok_long = _make_hs256_jwt({"sub": "alice", "roles": ["manager"], "exp": now + 60}, secret)
        tok_renewed = _make_hs256_jwt({"sub": "alice", "roles": ["manager"], "exp": now + 120}, secret)
        tok_role_changed = _make_hs256_jwt({"sub": "alice", "roles": ["viewer"], "exp": now + 120}, secret)
        tok_bob = _make_hs256_jwt({"sub": "bob", "roles": ["viewer"], "exp": now + 120}, secret)

        hdr_short = {"Authorization": f"Bearer {tok_short}"}
        hdr_long = {"Authorization": f"Bearer {tok_long}"}
        hdr_renewed = {"Authorization": f"Bearer {tok_renewed}"}
        hdr_role_changed = {"Authorization": f"Bearer {tok_role_changed}"}
        hdr_bob = {"Authorization": f"Bearer {tok_bob}"}

        async def drive():
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws", additional_headers=hdr_short) as ws1:
                hello1 = json.loads(await asyncio.wait_for(ws1.recv(), timeout=5.0))
                sid = hello1["sid"]
                elems1, run1 = await _recv_settled(ws1)
                await ws1.send(_event_frame(run1["native"], "set-7", {"k:n": 7}))
                elems1, run1 = await _recv_settled(ws1, elems1)
                await ws1.send(_event_frame(run1["native"], "commit-7", {"k:commit": True}))
                elems1, run1 = await _recv_settled(ws1, elems1)
                assert receipts.read_text(encoding="utf-8").splitlines() == ["n=7"]

                # Second connection on the same session with a longer-lived token.
                async with websockets.connect(
                    f"ws://127.0.0.1:{port}/ws?sid={sid}",
                    additional_headers=hdr_long,
                ) as ws2:
                    hello2 = json.loads(await asyncio.wait_for(ws2.recv(), timeout=5.0))
                    assert hello2["sid"] == sid and hello2["resumed"] is True
                    elems2, run2 = await _recv_settled(ws2)

                    # ws1 closes at its own exp while ws2 stays alive.
                    closed1 = await _wait_for_close(ws1, timeout=max(1.0, short_exp - time.time()) + 3.0)
                    assert closed1.rcvd is not None
                    assert closed1.rcvd.code == WS_CLOSE_TOKEN_EXPIRED

                    await ws2.send(_event_frame(run2["native"], "set-9", {"k:n": 9}))
                    elems2, _ = await _recv_settled(ws2, elems2)
                    texts = [e["props"]["body"] for e in elems2.values() if e.get("kind") == "text"]
                    assert "n=9" in texts

            # Foreign user cannot reopen Alice's detached session and gets H1 mismatch on /session-check.
            with pytest.raises(websockets.exceptions.InvalidStatus) as foreign_err:
                async with websockets.connect(
                    f"ws://127.0.0.1:{port}/ws?sid={sid}",
                    additional_headers=hdr_bob,
                ):
                    pass
            assert foreign_err.value.response.status_code == 403
            check_status, check_hdrs = _http_probe(
                f"http://127.0.0.1:{port}/session-check",
                headers={**hdr_bob, "X-Palier-Session": sid},
            )
            assert check_status == 403
            assert check_hdrs.get("x-palier-session-mismatch") == "1"

            # Same user with renewed token and unchanged roles resumes cleanly without replaying commands.
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/ws?sid={sid}",
                additional_headers=hdr_renewed,
            ) as ws3:
                hello3 = json.loads(await asyncio.wait_for(ws3.recv(), timeout=5.0))
                assert hello3["sid"] == sid
                assert hello3["resumed"] is True
                assert hello3["replay_context"] == hello1["replay_context"]
                elems3, _ = await _recv_settled(ws3)
                texts3 = [e["props"]["body"] for e in elems3.values() if e.get("kind") == "text"]
                assert "n=9" in texts3

            # Same user with changed roles gets a fresh session and a distinct replay_context.
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/ws?sid={sid}",
                additional_headers=hdr_role_changed,
            ) as ws4:
                hello4 = json.loads(await asyncio.wait_for(ws4.recv(), timeout=5.0))
                assert hello4["sid"] != sid
                assert hello4["resumed"] is False
                assert hello4["replay_context"] != hello1["replay_context"]

        asyncio.run(drive())
        assert receipts.read_text(encoding="utf-8").splitlines() == ["n=7"]

    assert secret not in logs["stderr"]


def test_rs256_token_expiration_closes_open_websocket_and_rejects_missing_exp(tmp_path: Path) -> None:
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
        json.dumps(
            {
                "keys": [
                    {
                        "kty": "RSA",
                        "kid": "k1",
                        "use": "sig",
                        "alg": "RS256",
                        "n": int_b64u(pub.n),
                        "e": int_b64u(pub.e),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    def sign_rs256(payload: dict) -> str:
        hdr = b64u(json.dumps({"alg": "RS256", "typ": "JWT", "kid": "k1"}, separators=(",", ":")).encode())
        body = b64u(json.dumps(payload, separators=(",", ":")).encode())
        sig = b64u(key.sign(f"{hdr}.{body}".encode(), crypto_padding.PKCS1v15(), crypto_hashes.SHA256()))
        return f"{hdr}.{body}.{sig}"

    script = _minimal_app(tmp_path)
    # RS256 always requires exp, even if PALIER_JWT_REQUIRE_EXP=0.
    with _live_server(
        script,
        extra_env={"PALIER_AUTH_MODE": "jwt", "PALIER_JWKS_FILE": str(jwks_path), "PALIER_JWT_REQUIRE_EXP": "0"},
    ) as (port, logs):
        no_exp = {"Authorization": f"Bearer {sign_rs256({'sub': 'alice'})}"}

        async def drive():
            with pytest.raises(websockets.exceptions.InvalidStatus) as missing_exp_err:
                async with websockets.connect(f"ws://127.0.0.1:{port}/ws", additional_headers=no_exp):
                    pass
            assert missing_exp_err.value.response.status_code == 401

            exp = math.ceil(time.time()) + 2
            short_tok = {"Authorization": f"Bearer {sign_rs256({'sub': 'alice', 'exp': exp})}"}
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws", additional_headers=short_tok) as ws:
                await asyncio.wait_for(ws.recv(), timeout=5.0)
                await _recv_settled(ws)
                closed = await _wait_for_close(ws, timeout=max(1.0, exp - time.time()) + 3.0)
                assert closed.rcvd is not None
                assert closed.rcvd.code == WS_CLOSE_TOKEN_EXPIRED

        asyncio.run(drive())

    assert "HS256" not in logs["stderr"]


def test_hs256_without_exp_warns_by_default_and_rejects_when_required(tmp_path: Path) -> None:
    script = _minimal_app(tmp_path)
    secret = secrets.token_hex(32)
    tok_no_exp = _make_hs256_jwt({"sub": "internal-svc", "roles": ["viewer"]}, secret)
    tok_with_exp = _make_hs256_jwt({"sub": "internal-svc", "roles": ["viewer"], "exp": int(time.time()) + 60}, secret)
    hdr_no_exp = {"Authorization": f"Bearer {tok_no_exp}"}
    hdr_with_exp = {"Authorization": f"Bearer {tok_with_exp}"}

    # Default: internal HS256 token without exp remains accepted, with explicit startup warning.
    with _live_server(
        script,
        extra_env={"PALIER_AUTH_MODE": "jwt", "PALIER_JWT_SECRET": secret},
    ) as (port, logs_default):
        async def drive_default():
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws", additional_headers=hdr_no_exp) as ws:
                hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
                assert hello["op"] == "hello"

        asyncio.run(drive_default())

    err_default = logs_default["stderr"]
    assert "palier: warning:" in err_default
    assert "HS256" in err_default
    assert "PALIER_JWT_REQUIRE_EXP=1" in err_default
    assert secret not in err_default
    assert tok_no_exp not in err_default

    # Opt-in strict mode: rejects HS256 without exp (WS and HTTP), accepts with exp, no HS256 warning.
    with _live_server(
        script,
        extra_env={"PALIER_AUTH_MODE": "jwt", "PALIER_JWT_SECRET": secret, "PALIER_JWT_REQUIRE_EXP": "1"},
    ) as (port, logs_strict):
        async def drive_strict():
            with pytest.raises(websockets.exceptions.InvalidStatus) as ws_err:
                async with websockets.connect(f"ws://127.0.0.1:{port}/ws", additional_headers=hdr_no_exp):
                    pass
            assert ws_err.value.response.status_code == 401
            check_status, _ = _http_probe(f"http://127.0.0.1:{port}/session-check", headers=hdr_no_exp)
            assert check_status == 401

            async with websockets.connect(f"ws://127.0.0.1:{port}/ws", additional_headers=hdr_with_exp) as ws:
                hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
                assert hello["op"] == "hello"

        asyncio.run(drive_strict())

    err_strict = logs_strict["stderr"]
    assert "HS256" not in err_strict
    assert "unrecognized environment variable" not in err_strict
    assert secret not in err_strict
    assert tok_with_exp not in err_strict


def test_auth_mode_none_warns_on_non_loopback_and_stays_quiet_on_loopback(tmp_path: Path) -> None:
    script = _minimal_app(tmp_path)
    secret = secrets.token_hex(32)

    # Configuration (including warnings) is read before the port. Never
    # start an unauthenticated listener on a public interface in a test.
    def startup_warnings(**options):
        env = {k: v for k, v in os.environ.items() if not k.startswith("PALIER_")}
        result = subprocess.run(
            [str(_server_bin()), "0.0.0.0", "not-a-port", sys.executable, str(script)],
            env={**env, **options}, text=True, capture_output=True, timeout=5, check=False,
        )
        assert result.returncode != 0
        return result.stderr

    with _live_server(script, extra_env={"PALIER_AUTH_MODE": "none"}) as (_port, logs_local):
        pass
    assert "PALIER_AUTH_MODE=none" not in logs_local["stderr"]
    exposed = startup_warnings(PALIER_AUTH_MODE="none")
    assert "palier: warning:" in exposed and "PALIER_AUTH_MODE=none" in exposed and "non-loopback" in exposed
    strict = startup_warnings(PALIER_AUTH_MODE="jwt", PALIER_JWT_SECRET=secret, PALIER_JWT_REQUIRE_EXP="1")
    assert "PALIER_AUTH_MODE=none" not in strict and "HS256" not in strict and secret not in strict
