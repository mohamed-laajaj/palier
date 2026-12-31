"""Local loopback reverse-proxy contract for Host, Origin, prefix, and WebSocket (PAL-008)."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager, suppress

import websockets

from tests.test_auth import _recv_until_done, live_server

_STRIP = frozenset({"x-forwarded-user", "x-auth-request-user", "x-forwarded-email", "x-auth-request-email", "x-forwarded-groups", "x-auth-request-groups", "x-forwarded-roles", "x-palier-proxy-secret", "x-forwarded-for", "x-real-ip", "forwarded"})
_APP = 'import palier as p\nn = p.slider("Qty", 1, 20, 4, key="n")\np.metric("Amount", p.derived(lambda: n() * 25))\n@p.query(scope="user", ttl=60)\nasync def who(ctx): return f"user={ctx.user.id}|roles={\',\'.join(ctx.user.roles)}"\np.text(who)\n'


async def _raw(port: int, target: str, headers: dict[str, str], *, ws: bool = False) -> tuple[int, bytes]:
    extra = {"Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==", "Sec-WebSocket-Version": "13"} if ws else {"Connection": "close"}
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(("\r\n".join([f"GET {target} HTTP/1.1", *(f"{k}: {v}" for k, v in {**headers, **extra}.items())]) + "\r\n\r\n").encode("latin-1"))
        await writer.drain()
        lines = (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0))[:-4].decode("latin-1").split("\r\n")
        status = int(lines[0].split(" ", 2)[1])
        cl = next((int(ln.split(":", 1)[1]) for ln in lines[1:] if ln.lower().startswith("content-length:")), None)
        body = b"" if ws and status == 101 else await asyncio.wait_for(reader.readexactly(cl) if cl is not None else reader.read(), timeout=5.0)
        return status, body
    finally:
        writer.close()


@asynccontextmanager
async def _local_proxy(upstream: int, *, mode: str, allowed_origin: str, secret: str):
    tasks: set[asyncio.Task[None]] = set()

    async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        with suppress(OSError, asyncio.CancelledError):
            while chunk := await src.read(32768):
                dst.write(chunk)
                await dst.drain()
        with suppress(OSError):
            if dst.can_write_eof():
                dst.write_eof()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_w: asyncio.StreamWriter | None = None
        try:
            with suppress(OSError, asyncio.IncompleteReadError, TimeoutError, asyncio.CancelledError):
                lines = (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0))[:-4].decode("latin-1").split("\r\n")
                hdrs = [(k.strip(), v.strip()) for ln in lines[1:] if ":" in ln for k, v in [ln.split(":", 1)]]
                origin = next((v for k, v in hdrs if k.lower() == "origin"), None)
                if mode == "trusted_local" and origin is not None and origin != allowed_origin:
                    writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 15\r\nConnection: close\r\n\r\norigin rejected")
                    await writer.drain()
                    return
                up_host = f"127.0.0.1:{upstream}"
                out = [(k, up_host if k.lower() == "host" and mode != "preserve_public" else f"http://{up_host}" if k.lower() == "origin" and mode == "trusted_local" else v) for k, v in hdrs if k.lower() not in _STRIP]
                out += [("X-Forwarded-For", "198.51.100.10"), ("X-Palier-Proxy-Secret", secret), ("X-Forwarded-User", "alice"), ("X-Forwarded-Groups", "analyst")]
                up_r, up_w = await asyncio.open_connection("127.0.0.1", upstream)
                up_w.write(("\r\n".join([lines[0], *(f"{k}: {v}" for k, v in out)]) + "\r\n\r\n").encode("latin-1"))
                await up_w.drain()
                await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))
        finally:
            writer.close()
            if up_w is not None:
                up_w.close()

    srv = await asyncio.start_server(lambda r, w: tasks.add(t := asyncio.create_task(handle(r, w))) or t.add_done_callback(tasks.discard), "127.0.0.1", 0)
    try:
        yield srv.sockets[0].getsockname()[1]
    finally:
        srv.close()
        for t in list(tasks):
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def test_local_prefixed_proxy_host_origin_and_ws_contract(tmp_path):
    script = tmp_path / "app.py"
    script.write_text(_APP, encoding="utf-8")
    secret, pub_host, pub_origin = "synthetic-proxy-secret-at-least-32-bytes-long!", "app.example.test", "https://app.example.test"
    env = {"PALIER_BASE_PATH": "/dash/", "PALIER_AUTH_MODE": "headers", "PALIER_TRUSTED_PROXIES": "127.0.0.1/32", "PALIER_PROXY_SECRET": secret}

    async def verify(up: int) -> None:
        assert (await _raw(up, "/dash/", {"Host": f"localhost:{up}"}))[0] == 200 and (await _raw(up, "/dash/", {"Host": f"[::1]:{up}"}))[0] == 200
        for bad_host in (pub_host, "*", "localhost.evil.test"):
            assert (await _raw(up, "/dash/", {"Host": bad_host}))[0] == 403
        async with _local_proxy(up, mode="preserve_public", allowed_origin=pub_origin, secret=secret) as px:
            assert (await _raw(px, "/dash/", {"Host": pub_host}))[0] == 403 and (await _raw(px, "/dash/ws", {"Host": pub_host, "Origin": pub_origin}, ws=True))[0] == 403
        async with _local_proxy(up, mode="rewrite_host_only", allowed_origin=pub_origin, secret=secret) as px:
            st_ws, body_ws = await _raw(px, "/dash/ws", {"Host": pub_host, "Origin": pub_origin}, ws=True)
            assert (await _raw(px, "/dash/", {"Host": pub_host}))[0] == 200 and st_ws == 403 and b"cross-origin" in body_ws
        async with _local_proxy(up, mode="trusted_local", allowed_origin=pub_origin, secret=secret) as px:
            assert (await _raw(px, "/dash/ws", {"Host": pub_host, "Origin": "https://other.example.test"}, ws=True))[0] == 403
            assert (await _raw(px, "/dash", {"Host": pub_host}))[0] == 307 and (await _raw(px, "/dash/health", {"Host": pub_host}))[0] == 200 and (await _raw(px, "/dash/metrics", {"Host": pub_host}))[0] == 403
            st_page, html = await _raw(px, "/dash/", {"Host": pub_host})
            assert st_page == 200 and b'src="/dash/app.js"' in html and b'href="/dash/style.css"' in html
            async with websockets.connect(f"ws://127.0.0.1:{px}/dash/ws", additional_headers={"Host": pub_host, "X-Auth-Request-User": "spoofed-admin"}, origin=pub_origin) as ws:
                await ws.recv()
                elems, run, _ = await _recv_until_done(ws)
                assert any(e["props"].get("body") == "user=alice|roles=analyst" for e in elems.values() if e.get("kind") == "text")
                wire = run["native"]
                await ws.send(json.dumps({"k:n": 7, "__palier_event__": {"v": 1, "id": "e1", "generation": wire["generation"], "base": wire["revision"]}}))
                elems, _, _ = await _recv_until_done(ws, elems)
                assert next(e["props"]["value"] for e in elems.values() if e.get("kind") == "metric") == "175"

    with live_server(script, extra_env=env) as up:
        asyncio.run(verify(up))
