"""Exercise session recovery across accounts, roles and server restarts on loopback."""

from __future__ import annotations

import argparse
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
import tempfile
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from palier.cli import _find_server
from playwright.sync_api import sync_playwright

HEX64 = re.compile(r"^[0-9a-f]{64}$")
SENTINEL = "SENTINEL_ALICE_ONLY"
OFFLINE_MARKER = "OFFLINE_ALICE_MARKER"
DRAFT_MARKER = "DRAFT_ALICE_ONLY"

WITNESS_APP = """from __future__ import annotations

import json
import os
import time
from pathlib import Path

import palier as p

ORACLE_LOG = Path(os.environ["REPLAY_WITNESS_LOG"])


def _log(event: dict) -> None:
    event = {"ts": round(time.time(), 4), **event}
    with ORACLE_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\\n")


p.page(title="Identity check", locale="en")

note = p.input("Note", "", placeholder="Type note", key="note")
category = p.select("Category", ["All", "Alpha", "Beta"], key="category")
region = p.select("Region", ["Nord", "Sud", "Est"], url="region", key="region")


@p.query(scope="user", ttl=60)
async def identity(ctx):
    uid = ctx.user.id if ctx.user and ctx.user.authenticated else "anon"
    roles = sorted(ctx.user.roles) if ctx.user and ctx.user.roles else []
    secret = f"SECRET_SRV_{uid.upper()}" if uid != "anon" else "NONE"
    rec = {"user_id": uid, "roles": roles, "server_secret": secret}
    _log({"event": "identity_query", "user_id": uid, "roles": roles, "server_secret_tag": f"has:{uid}"})
    return rec


@p.query(
    inputs={"note_val": note, "cat_val": category, "reg_val": region},
    scope="session",
    ttl=0,
)
async def server_calc(ctx, note_val: str, cat_val: str, reg_val: str):
    uid = ctx.user.id if ctx.user and ctx.user.authenticated else "anon"
    roles = sorted(ctx.user.roles) if ctx.user and ctx.user.roles else []
    summary = f"uid={uid}|roles={','.join(roles)}|note={note_val}|cat={cat_val}|reg={reg_val}"
    _log({
        "event": "server_calc",
        "user_id": uid,
        "roles": roles,
        "note": note_val,
        "category": cat_val,
        "region": reg_val,
        "summary": summary,
    })
    return summary


@p.command
def apply_action(ident: dict, note_val: str, cat_val: str, reg_val: str):
    _log({
        "event": "command_apply",
        "user_id": ident["user_id"],
        "roles": ident["roles"],
        "note": note_val,
        "category": cat_val,
        "region": reg_val,
    })


@p.command
def submit_draft(values: dict):
    ident = identity()
    _log({
        "event": "command_submit_draft",
        "user_id": ident["user_id"],
        "roles": ident["roles"],
        "values": values,
    })


p.button("Apply", command=apply_action, args=(identity, note, category, region), key="apply")

with p.form("Submit draft", on_submit=submit_draft, key="submit_draft"):
    p.input("Draft", "", placeholder="Draft text", key="draft_note")


@p.view
def summary_view():
    ident = identity()
    calc = server_calc()
    p.text(f"USER:{ident['user_id']}")
    p.text(f"ROLES:{','.join(ident['roles'])}")
    p.text(f"CALC:{calc}")
    p.text(f"SRV_MARKER:{ident['server_secret']}")
    if "manager" in ident["roles"]:
        p.text("MANAGER_ONLY_PANEL")
"""


def _server_bin() -> Path:
    return Path(os.environ.get("PALIER_SERVER") or _find_server())


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_jwt(sub: str, roles: list[str], secret: str, ttl_s: int = 300) -> str:
    def b64u(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    header = b64u(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = b64u(
        json.dumps(
            {
                "sub": sub,
                "email": f"{sub}@example.invalid",
                "roles": roles,
                "exp": int(time.time()) + ttl_s,
            },
            separators=(",", ":"),
        ).encode()
    )
    sig = b64u(hmac.new(secret.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def _wait_health(base_url: str, proc: subprocess.Popen, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while proc.poll() is None and time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=0.5) as resp:
                if resp.status == 200:
                    return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"Server did not become healthy at {base_url} (rc={proc.poll()})")


def _get_metrics(base_url: str) -> dict:
    with urllib.request.urlopen(f"{base_url}/metrics", timeout=1.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _wait_total_sessions(base_url: str, expected: int, timeout: float = 12.0) -> dict:
    deadline = time.monotonic() + timeout
    last = {}
    while time.monotonic() < deadline:
        last = _get_metrics(base_url)
        if last.get("total_sessions") == expected:
            return last
        time.sleep(0.15)
    raise TimeoutError(f"Expected total_sessions={expected}, got {last}")


def _read_oracle(oracle_path: Path) -> list[dict]:
    if not oracle_path.exists():
        return []
    return [json.loads(line) for line in oracle_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _wait_oracle_event(oracle_path: Path, event_name: str, *, min_count: int = 1, timeout: float = 5.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        matches = [e for e in _read_oracle(oracle_path) if e.get("event") == event_name]
        if len(matches) >= min_count:
            return matches
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for {event_name} >= {min_count}")


class _LoopbackProxy:
    """Minimal TCP loopback proxy injecting auth headers and toggling WebSocket reachability."""

    def __init__(self, target_port: int) -> None:
        self.target_port = target_port
        self.ws_up = True
        self.headers: dict[str, str] = {}
        self.live: list[socket.socket] = []
        self._lock = threading.Lock()
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def _accept_loop(self) -> None:
        while True:
            try:
                client, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client: socket.socket) -> None:
        try:
            first = b""
            while b"\r\n\r\n" not in first:
                block = client.recv(65536)
                if not block or len(first) + len(block) > 65536:
                    client.close()
                    return
                first += block
            path = first.split(b"\r\n", 1)[0].decode("latin-1").split(" ")[1].split("?", 1)[0]
            is_ws = path.endswith("/ws")
            with self._lock:
                if is_ws and not self.ws_up:
                    client.close()
                    return
                hdrs = dict(self.headers)
            if hdrs and not is_ws:
                # The injector sees one request per TCP connection. Do not let a
                # later /session-check reuse a tunnel without the proxy headers.
                head, body = first.split(b"\r\n\r\n", 1)
                lines = [line for line in head.split(b"\r\n") if not line.lower().startswith(b"connection:")]
                first = b"\r\n".join([*lines, b"Connection: close", b"", body])
            if hdrs:
                line, rest = first.split(b"\r\n", 1)
                first = line + b"\r\n" + b"".join(f"{k}: {v}\r\n".encode("latin-1") for k, v in hdrs.items()) + rest
            upstream = socket.create_connection(("127.0.0.1", self.target_port))
            upstream.sendall(first)
        except (OSError, IndexError, ValueError):
            client.close()
            return
        if is_ws:
            with self._lock:
                self.live.extend((client, upstream))

        def pump(src: socket.socket, dst: socket.socket) -> None:
            try:
                while data := src.recv(65536):
                    dst.sendall(data)
            except OSError:
                pass
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        t = threading.Thread(target=pump, args=(upstream, client), daemon=True)
        t.start()
        pump(client, upstream)
        t.join(timeout=1.0)
        for s in (client, upstream):
            try:
                s.close()
            except OSError:
                pass

    def down(self) -> None:
        with self._lock:
            self.ws_up = False
            sockets_copy = list(self.live)
            self.live.clear()
        for s in sockets_copy:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def up(self) -> None:
        with self._lock:
            self.ws_up = True

    def close(self) -> None:
        self.down()
        try:
            self.srv.close()
        except OSError:
            pass


def _has_alice_markers(dom: dict, storage: dict) -> bool:
    blob = json.dumps(
        {
            "texts": dom["texts"],
            "note": dom["note"],
            "category": dom["category"],
            "draft": dom["draft"],
            "widget_cache": storage["sessionStorage"].get("palier-widget-state:/"),
        },
        ensure_ascii=False,
    )
    return any(m in blob for m in (SENTINEL, "SECRET_SRV_ALICE-SYN", "MANAGER_ONLY_PANEL", "Alpha"))


def _run_s3_live_switch(browser, app_file: Path, tmp: Path, *, mode: str, reload_page: bool) -> dict:
    label = f"s3_{mode}_{'reload' if reload_page else 'noreload'}"
    oracle = tmp / f"{label}.jsonl"
    jwt_secret = secrets.token_hex(32) if mode == "jwt" else None
    proxy_secret = secrets.token_hex(32) if mode == "headers" else None
    with _run_server(app_file, oracle, auth_mode=mode, jwt_secret=jwt_secret, proxy_secret=proxy_secret, ttl_s=30) as (_direct_url, port):
        proxy = _LoopbackProxy(port)
        base_url = f"http://127.0.0.1:{proxy.port}"
        ctx = _make_context(browser)
        try:
            page = ctx.new_page()
            rec = _new_record()
            _attach_ws_recorder(page, rec)
            if mode == "jwt":
                _set_actor(ctx, base_url, "alice-syn", ["manager"], jwt_secret)
            else:
                proxy.headers = {"X-Palier-Proxy-Secret": proxy_secret, "X-Forwarded-User": "alice-syn", "X-Forwarded-Groups": "manager"}
            st_alice = _setup_alice(page, base_url, oracle)
            alice_sid = st_alice["sessionStorage"]["palier-session:/"]
            alice_ctx = _assert_opaque_context(rec["hellos"][0], "alice-syn", "manager")
            rec["hellos"].clear()
            rec["ws_sent"].clear()
            if not reload_page:
                proxy.down()
                page.locator("body.offline").wait_for(state="attached", timeout=5000)
            if mode == "jwt":
                _set_actor(ctx, base_url, "bob-syn", ["viewer"], jwt_secret)
            else:
                proxy.headers = {"X-Palier-Proxy-Secret": proxy_secret, "X-Forwarded-User": "bob-syn", "X-Forwarded-Groups": "viewer"}
            if reload_page:
                page.reload(wait_until="domcontentloaded")
            else:
                proxy.up()
            _wait_calc(page, "USER:bob-syn", timeout=12.0)
            time.sleep(0.5)
            bob_hellos = list(rec["hellos"])
            bob_dom = _dom_state(page)
            bob_storage = _storage_state(page)
            assert bob_hellos and bob_hellos[-1]["resumed"] is False
            assert bob_hellos[-1]["sid"] != alice_sid
            bob_ctx = _assert_opaque_context(bob_hellos[-1], "bob-syn", "viewer")
            assert bob_ctx != alice_ctx
            assert bob_dom["body_offline"] is False
            assert not _has_alice_markers(bob_dom, bob_storage)
            ev = _read_oracle(oracle)
            bob_calcs = [e for e in ev if e["event"] == "server_calc" and e["user_id"] == "bob-syn"]
            alice_cmds = [e for e in ev if e["event"] == "command_apply" and e["user_id"] == "alice-syn"]
            bob_cmds = [e for e in ev if e["event"] == "command_apply" and e["user_id"] == "bob-syn"]
            assert bob_calcs and all(e["note"] == "" and e["category"] == "All" for e in bob_calcs)
            assert len(alice_cmds) == 1 and len(bob_cmds) == 0 and not rec["pageerrors"]

            # Return check in no-reload mode: Bob's post-switch typing must never reach Alice.
            if not reload_page:
                bob_note = page.locator('[data-id="k:note"] input')
                bob_note.fill("BOB_AFTER_SWITCH")
                bob_note.press("Enter")
                _wait_calc(page, "note=BOB_AFTER_SWITCH", timeout=8.0)
                rec["hellos"].clear()
                proxy.down()
                page.locator("body.offline").wait_for(state="attached", timeout=5000)
                if mode == "jwt":
                    _set_actor(ctx, base_url, "alice-syn", ["manager"], jwt_secret)
                else:
                    proxy.headers = {"X-Palier-Proxy-Secret": proxy_secret, "X-Forwarded-User": "alice-syn", "X-Forwarded-Groups": "manager"}
                proxy.up()
                _wait_calc(page, "USER:alice-syn", timeout=12.0)
                time.sleep(0.5)
                alice_return_hellos = list(rec["hellos"])
                assert alice_return_hellos and alice_return_hellos[-1]["resumed"] is False
                ev_after = _read_oracle(oracle)
                assert not any(
                    e["event"] == "server_calc" and e["user_id"] == "alice-syn" and e["note"] == "BOB_AFTER_SWITCH"
                    for e in ev_after
                )
            return {
                "ok": True,
                "mode": mode,
                "reload": reload_page,
                "fresh_sid": True,
                "marker_leaked": False,
                "command_count": len(alice_cmds),
            }
        finally:
            ctx.close()
            proxy.close()


@contextmanager
def _run_server(
    app_file: Path,
    oracle_path: Path,
    *,
    auth_mode: str = "jwt",
    jwt_secret: str | None = None,
    proxy_secret: str | None = None,
    port: int | None = None,
    ttl_s: int = 1,
):
    port = _free_port() if port is None else port
    base_url = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "PALIER_WORKERS": "1",
        "PALIER_AUTH_MODE": auth_mode,
        "PALIER_SESSION_TTL_S": str(ttl_s),
        "REPLAY_WITNESS_LOG": str(oracle_path),
    }
    if auth_mode == "jwt":
        assert jwt_secret
        env["PALIER_JWT_SECRET"] = jwt_secret
        env.pop("PALIER_PROXY_SECRET", None)
    elif auth_mode == "headers":
        assert proxy_secret
        env["PALIER_PROXY_SECRET"] = proxy_secret
        env.pop("PALIER_JWT_SECRET", None)
    else:
        env.pop("PALIER_JWT_SECRET", None)
        env.pop("PALIER_PROXY_SECRET", None)
    with tempfile.TemporaryFile() as logs:
        proc = subprocess.Popen(
            [str(_server_bin()), "127.0.0.1", str(port), sys.executable, str(app_file)],
            env=env,
            cwd=str(app_file.parent),
            stdout=logs,
            stderr=logs,
        )
        try:
            _wait_health(base_url, proc)
            yield base_url, port
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


def _set_actor(context, base_url: str, sub: str, roles: list[str], secret: str) -> None:
    context.clear_cookies()
    context.add_cookies(
        [
            {
                "name": "palier_token",
                "value": _make_jwt(sub, roles, secret),
                "url": base_url,
                "httpOnly": True,
                "sameSite": "Lax",
            }
        ]
    )


def _new_record() -> dict:
    return {"ws_urls": [], "ws_sent": [], "hellos": [], "pageerrors": []}


def _attach_ws_recorder(page, record: dict) -> None:
    def on_ws(ws):
        record["ws_urls"].append(ws.url)

        def on_sent(payload):
            try:
                record["ws_sent"].append(json.loads(payload))
            except (TypeError, ValueError):
                record["ws_sent"].append({"raw": str(payload)[:200]})

        def on_recv(payload):
            try:
                data = json.loads(payload)
            except (TypeError, ValueError):
                return
            if data.get("op") == "hello":
                record["hellos"].append(data)

        ws.on("framesent", on_sent)
        ws.on("framereceived", on_recv)

    page.on("websocket", on_ws)
    page.on("pageerror", lambda err: record["pageerrors"].append(str(err)))


def _make_context(browser):
    ctx = browser.new_context(
        locale="en-US",
        viewport={"width": 1280, "height": 900},
        reduced_motion="reduce",
        service_workers="block",
    )
    ctx.route(
        "**/*",
        lambda route: route.continue_()
        if urlsplit(route.request.url).hostname in ("localhost", "127.0.0.1", None)
        else route.abort(),
    )
    return ctx


def _dom_state(page) -> dict:
    return page.evaluate(
        """() => {
            const texts = [...document.querySelectorAll('.text')].map(el => el.textContent);
            const note = document.querySelector('[data-id="k:note"] input')?.value ?? null;
            const category = document.querySelector('[data-id="k:category"] select')?.value ?? null;
            const region = document.querySelector('[data-id="k:region"] select')?.value ?? null;
            const draft = document.querySelector('[data-id="k:draft_note"] input')?.value ?? null;
            const offline = document.getElementById('offline');
            return {
                texts,
                note,
                category,
                region,
                draft,
                offline_hidden: offline ? offline.hidden : null,
                body_offline: document.body.classList.contains('offline'),
                url: location.href,
            };
        }"""
    )


def _storage_state(page) -> dict:
    return page.evaluate(
        """() => ({
            sessionStorage: Object.fromEntries(Object.keys(sessionStorage).sort().map(k => [k, sessionStorage.getItem(k)])),
            localStorage: Object.fromEntries(Object.keys(localStorage).sort().map(k => [k, localStorage.getItem(k)])),
        })"""
    )


def _wait_calc(page, expected_substr: str, timeout: float = 10.0) -> None:
    page.get_by_text(expected_substr, exact=False).wait_for(timeout=int(timeout * 1000))


def _setup_alice(page, base_url: str, oracle: Path, *, query: str = "", click_apply: bool = True, set_cat: str | None = "Alpha") -> dict:
    page.goto(base_url + "/" + query, wait_until="domcontentloaded")
    _wait_calc(page, "USER:alice-syn")
    _wait_calc(page, "CALC:uid=alice-syn|")
    note_input = page.locator('[data-id="k:note"] input')
    note_input.fill(SENTINEL)
    note_input.press("Enter")
    _wait_calc(page, f"note={SENTINEL}")
    if set_cat is not None:
        page.locator('[data-id="k:category"] select').select_option(set_cat)
        _wait_calc(page, f"cat={set_cat}")
    if click_apply:
        before = len([e for e in _read_oracle(oracle) if e.get("event") == "command_apply"])
        page.get_by_role("button", name="Apply").click()
        _wait_oracle_event(oracle, "command_apply", min_count=before + 1)
    return _storage_state(page)


def _assert_opaque_context(hello: dict, *forbidden: str) -> str:
    ctx = hello.get("replay_context")
    assert isinstance(ctx, str) and HEX64.match(ctx), f"Expected 64-hex replay_context, got {hello}"
    for term in forbidden:
        assert term not in ctx, "Raw identity value leaked in replay_context"
    return ctx


def run_suite(engine: str = "chromium") -> dict:
    secret = secrets.token_hex(32)
    results: dict[str, dict] = {}
    with tempfile.TemporaryDirectory(prefix="palier-replay-") as tmp_dir:
        tmp = Path(tmp_dir)
        app_file = tmp / "replay_app.py"
        app_file.write_text(WITNESS_APP, encoding="utf-8")
        with sync_playwright() as pw:
            browser = getattr(pw, engine).launch(headless=True)
            try:
                # S1: Same user, live session, reload same tab.
                oracle = tmp / "s1.jsonl"
                with _run_server(app_file, oracle, jwt_secret=secret, ttl_s=10) as (base_url, _):
                    ctx = _make_context(browser)
                    try:
                        _set_actor(ctx, base_url, "alice-syn", ["manager"], secret)
                        page = ctx.new_page()
                        rec = _new_record()
                        _attach_ws_recorder(page, rec)
                        st_before = _setup_alice(page, base_url, oracle)
                        rec["hellos"].clear()
                        rec["ws_sent"].clear()
                        page.reload(wait_until="domcontentloaded")
                        _wait_calc(page, f"note={SENTINEL}")
                        _wait_calc(page, "cat=Alpha")
                        st_after = _storage_state(page)
                        cmds = [e for e in _read_oracle(oracle) if e["event"] == "command_apply"]
                        assert rec["hellos"][0]["resumed"] is True
                        c1 = _assert_opaque_context(rec["hellos"][0], "alice-syn", "manager")
                        assert st_before["sessionStorage"]["palier-session:/"] == st_after["sessionStorage"]["palier-session:/"]
                        assert len(cmds) == 1 and not rec["pageerrors"]
                        results["S1_same_user_live_reload"] = {"ok": True, "context_len": len(c1), "command_count": len(cmds)}
                    finally:
                        ctx.close()

                # S2: Same user, expired session, reload same tab -> legitimate replay, no action replay.
                oracle = tmp / "s2.jsonl"
                with _run_server(app_file, oracle, jwt_secret=secret, ttl_s=1) as (base_url, _):
                    ctx = _make_context(browser)
                    try:
                        _set_actor(ctx, base_url, "alice-syn", ["manager"], secret)
                        page = ctx.new_page()
                        rec = _new_record()
                        _attach_ws_recorder(page, rec)
                        st_before = _setup_alice(page, base_url, oracle)
                        page.goto("about:blank")
                        _wait_total_sessions(base_url, 0)
                        rec["hellos"].clear()
                        rec["ws_sent"].clear()
                        page.goto(base_url + "/", wait_until="domcontentloaded")
                        _wait_calc(page, f"note={SENTINEL}")
                        _wait_calc(page, "cat=Alpha")
                        cmds = [e for e in _read_oracle(oracle) if e["event"] == "command_apply"]
                        assert rec["hellos"][0]["resumed"] is False
                        _assert_opaque_context(rec["hellos"][0], "alice-syn", "manager")
                        assert _storage_state(page)["sessionStorage"]["palier-session:/"] != st_before["sessionStorage"]["palier-session:/"]
                        assert len(cmds) == 1 and not rec["pageerrors"]
                        results["S2_same_user_expired_reload"] = {"ok": True, "command_count": len(cmds)}
                    finally:
                        ctx.close()

                # S3: Different user, live session -> fresh Bob session, zero Alice markers (jwt & headers, reload & no-reload).
                results["S3a_jwt_live_reload"] = _run_s3_live_switch(browser, app_file, tmp, mode="jwt", reload_page=True)
                results["S3b_jwt_live_no_reload"] = _run_s3_live_switch(browser, app_file, tmp, mode="jwt", reload_page=False)
                results["S3c_headers_live_reload"] = _run_s3_live_switch(browser, app_file, tmp, mode="headers", reload_page=True)
                results["S3d_headers_live_no_reload"] = _run_s3_live_switch(browser, app_file, tmp, mode="headers", reload_page=False)

                # S3e: Same user network blip keeps sid and resumes without replaying commands.
                oracle_blip = tmp / "s3e.jsonl"
                with _run_server(app_file, oracle_blip, jwt_secret=secret, ttl_s=30) as (_, port_blip):
                    proxy_blip = _LoopbackProxy(port_blip)
                    base_blip = f"http://127.0.0.1:{proxy_blip.port}"
                    ctx = _make_context(browser)
                    try:
                        _set_actor(ctx, base_blip, "alice-syn", ["manager"], secret)
                        page = ctx.new_page()
                        rec = _new_record()
                        _attach_ws_recorder(page, rec)
                        st_before = _setup_alice(page, base_blip, oracle_blip)
                        alice_sid = st_before["sessionStorage"]["palier-session:/"]
                        rec["hellos"].clear()
                        proxy_blip.down()
                        page.locator("body.offline").wait_for(state="attached", timeout=5000)
                        proxy_blip.up()
                        page.locator("body:not(.offline)").wait_for(state="attached", timeout=8000)
                        time.sleep(0.3)
                        assert rec["hellos"] and rec["hellos"][-1]["sid"] == alice_sid and rec["hellos"][-1]["resumed"] is True
                        assert _storage_state(page)["sessionStorage"]["palier-session:/"] == alice_sid
                        assert len([e for e in _read_oracle(oracle_blip) if e["event"] == "command_apply"]) == 1
                        results["S3e_same_user_blip_keeps_sid"] = {"ok": True, "sid_preserved": True}
                    finally:
                        ctx.close()
                        proxy_blip.close()

                # S4: Different user, expired session -> NO replay in DOM or server calc.
                oracle = tmp / "s4.jsonl"
                with _run_server(app_file, oracle, jwt_secret=secret, ttl_s=1) as (base_url, _):
                    ctx = _make_context(browser)
                    try:
                        _set_actor(ctx, base_url, "alice-syn", ["manager"], secret)
                        page = ctx.new_page()
                        rec = _new_record()
                        _attach_ws_recorder(page, rec)
                        _setup_alice(page, base_url, oracle)
                        alice_ctx = _assert_opaque_context(rec["hellos"][0], "alice-syn", "manager")
                        page.goto("about:blank")
                        _wait_total_sessions(base_url, 0)
                        rec["hellos"].clear()
                        rec["ws_sent"].clear()
                        _set_actor(ctx, base_url, "bob-syn", ["viewer"], secret)
                        page.goto(base_url + "/", wait_until="domcontentloaded")
                        _wait_calc(page, "USER:bob-syn")
                        time.sleep(0.6)
                        dom = _dom_state(page)
                        bob_ctx = _assert_opaque_context(rec["hellos"][0], "bob-syn", "viewer")
                        bob_calcs = [e for e in _read_oracle(oracle) if e["event"] == "server_calc" and e["user_id"] == "bob-syn"]
                        bob_cmds = [e for e in _read_oracle(oracle) if e["event"] == "command_apply" and e["user_id"] == "bob-syn"]
                        alice_cmds = [e for e in _read_oracle(oracle) if e["event"] == "command_apply" and e["user_id"] == "alice-syn"]
                        assert alice_ctx != bob_ctx
                        assert rec["ws_sent"] == []
                        assert dom["note"] == "" and dom["category"] == "All"
                        assert not any(SENTINEL in t or "SECRET_SRV_ALICE-SYN" in t for t in dom["texts"])
                        assert bob_calcs and all(e["note"] == "" and e["category"] == "All" for e in bob_calcs)
                        assert len(alice_cmds) == 1 and len(bob_cmds) == 0 and not rec["pageerrors"]
                        assert "palier-widget-state:/" not in _storage_state(page)["sessionStorage"]
                        results["S4_diff_user_expired_reload"] = {"ok": True, "marker_leaked": False}
                    finally:
                        ctx.close()

                # S5: Other tab (live and expired).
                oracle = tmp / "s5.jsonl"
                with _run_server(app_file, oracle, jwt_secret=secret, ttl_s=1) as (base_url, _):
                    ctx = _make_context(browser)
                    try:
                        _set_actor(ctx, base_url, "alice-syn", ["manager"], secret)
                        tab1 = ctx.new_page()
                        _setup_alice(tab1, base_url, oracle)
                        _set_actor(ctx, base_url, "bob-syn", ["viewer"], secret)
                        tab2 = ctx.new_page()
                        tab2.goto(base_url + "/", wait_until="domcontentloaded")
                        _wait_calc(tab2, "USER:bob-syn")
                        time.sleep(0.4)
                        dom2 = _dom_state(tab2)
                        tab1.close()
                        tab2.close()
                        _wait_total_sessions(base_url, 0)
                        tab3 = ctx.new_page()
                        tab3.goto(base_url + "/", wait_until="domcontentloaded")
                        _wait_calc(tab3, "USER:bob-syn")
                        time.sleep(0.4)
                        dom3 = _dom_state(tab3)
                        for dom in (dom2, dom3):
                            assert dom["note"] == "" and dom["category"] == "All"
                            assert not any(SENTINEL in t or "SECRET_SRV_ALICE-SYN" in t for t in dom["texts"])
                        results["S5_other_tab_live_and_expired"] = {"ok": True}
                    finally:
                        ctx.close()

                # S6: URL-bound field follows current URL while non-URL field is purged for Bob.
                oracle = tmp / "s6.jsonl"
                with _run_server(app_file, oracle, jwt_secret=secret, ttl_s=1) as (base_url, _):
                    for label, bob_query, expected_reg in (("6a_root", "", "Nord"), ("6b_est", "?region=Est", "Est")):
                        ctx = _make_context(browser)
                        try:
                            _set_actor(ctx, base_url, "alice-syn", ["manager"], secret)
                            page = ctx.new_page()
                            st_a = _setup_alice(page, base_url, oracle, query="?region=Sud", click_apply=False, set_cat=None)
                            assert "k:region" not in json.loads(st_a["sessionStorage"].get("palier-widget-state:/", "{}"))
                            page.goto("about:blank")
                            _wait_total_sessions(base_url, 0)
                            _set_actor(ctx, base_url, "bob-syn", ["viewer"], secret)
                            page.goto(base_url + "/" + bob_query, wait_until="domcontentloaded")
                            _wait_calc(page, "USER:bob-syn")
                            time.sleep(0.6)
                            dom = _dom_state(page)
                            assert dom["region"] == expected_reg and dom["note"] == "", (label, dom)
                        finally:
                            ctx.close()
                    ctx = _make_context(browser)
                    try:
                        _set_actor(ctx, base_url, "alice-syn", ["manager"], secret)
                        page = ctx.new_page()
                        _setup_alice(page, base_url, oracle, query="?region=Sud", click_apply=False, set_cat=None)
                        page.goto("about:blank")
                        _wait_total_sessions(base_url, 0)
                        page.goto(base_url + "/?region=Est", wait_until="domcontentloaded")
                        _wait_calc(page, f"note={SENTINEL}")
                        _wait_calc(page, "reg=Est")
                    finally:
                        ctx.close()
                    results["S6_url_bound_field"] = {"ok": True}

                # S7: Full server restart (HS256 same secret): Alice restores, Bob purges.
                port7 = _free_port()
                oracle7a = tmp / "s7a.jsonl"
                ctx_a = _make_context(browser)
                try:
                    with _run_server(app_file, oracle7a, jwt_secret=secret, port=port7, ttl_s=10) as (base_url, _):
                        _set_actor(ctx_a, base_url, "alice-syn", ["manager"], secret)
                        page_a = ctx_a.new_page()
                        _setup_alice(page_a, base_url, oracle7a)
                        page_a.goto("about:blank")
                    with _run_server(app_file, oracle7a, jwt_secret=secret, port=port7, ttl_s=10) as (base_url, _):
                        page_a.goto(base_url + "/", wait_until="domcontentloaded")
                        _wait_calc(page_a, f"note={SENTINEL}")
                        _wait_calc(page_a, "cat=Alpha")
                        assert len([e for e in _read_oracle(oracle7a) if e["event"] == "command_apply"]) == 1
                finally:
                    ctx_a.close()

                oracle7b = tmp / "s7b.jsonl"
                ctx_b = _make_context(browser)
                try:
                    with _run_server(app_file, oracle7b, jwt_secret=secret, port=port7, ttl_s=10) as (base_url, _):
                        _set_actor(ctx_b, base_url, "alice-syn", ["manager"], secret)
                        page_b = ctx_b.new_page()
                        _setup_alice(page_b, base_url, oracle7b)
                        page_b.goto("about:blank")
                    with _run_server(app_file, oracle7b, jwt_secret=secret, port=port7, ttl_s=10) as (base_url, _):
                        _set_actor(ctx_b, base_url, "bob-syn", ["viewer"], secret)
                        page_b.goto(base_url + "/", wait_until="domcontentloaded")
                        _wait_calc(page_b, "USER:bob-syn")
                        time.sleep(0.6)
                        dom_7b = _dom_state(page_b)
                        bob_calcs_7b = [e for e in _read_oracle(oracle7b) if e["event"] == "server_calc" and e["user_id"] == "bob-syn"]
                        assert dom_7b["note"] == "" and dom_7b["category"] == "All"
                        assert bob_calcs_7b and all(e["note"] == "" and e["category"] == "All" for e in bob_calcs_7b)
                finally:
                    ctx_b.close()
                results["S7_server_restart"] = {"ok": True}

                # S8: Reconnect without reload (offline unsent + form draft + focused typing).
                port8 = _free_port()
                oracle8 = tmp / "s8.jsonl"
                ctx8 = _make_context(browser)
                try:
                    page8 = ctx8.new_page()
                    rec8 = _new_record()
                    _attach_ws_recorder(page8, rec8)
                    with _run_server(app_file, oracle8, jwt_secret=secret, port=port8, ttl_s=10) as (base_url, _):
                        _set_actor(ctx8, base_url, "alice-syn", ["manager"], secret)
                        _setup_alice(page8, base_url, oracle8)
                        draft_in = page8.locator('[data-id="k:draft_note"] input')
                        draft_in.fill(DRAFT_MARKER)
                        draft_in.dispatch_event("input")
                        rec8["hellos"].clear()
                        rec8["ws_sent"].clear()
                    page8.locator("#offline:not([hidden])").wait_for(timeout=5000)
                    note_in = page8.locator('[data-id="k:note"] input')
                    note_in.fill(OFFLINE_MARKER)
                    note_in.press("Enter")
                    # Re-focus and leave uncommitted typing active across reconnect.
                    note_in.focus()
                    note_in.evaluate("el => { el.value = 'TYPING_ALICE_ACTIVE'; }")
                    _set_actor(ctx8, base_url, "bob-syn", ["viewer"], secret)
                    with _run_server(app_file, oracle8, jwt_secret=secret, port=port8, ttl_s=10) as (base_url, _):
                        _wait_calc(page8, "USER:bob-syn", timeout=12.0)
                        time.sleep(0.6)
                        dom8 = _dom_state(page8)
                        page8.get_by_role("button", name="Submit draft").click()
                        _wait_oracle_event(oracle8, "command_submit_draft", min_count=1)
                        ev8 = _read_oracle(oracle8)
                        bob_calcs8 = [e for e in ev8 if e["event"] == "server_calc" and e["user_id"] == "bob-syn"]
                        bob_draft8 = [e for e in ev8 if e["event"] == "command_submit_draft" and e["user_id"] == "bob-syn"]
                        assert dom8["note"] == "" and dom8["category"] == "All" and dom8["draft"] == ""
                        assert bob_calcs8 and all(e["note"] == "" and e["category"] == "All" for e in bob_calcs8)
                        assert bob_draft8 and bob_draft8[0]["values"] == {"draft_note": ""}
                        assert not rec8["pageerrors"]
                finally:
                    ctx8.close()
                results["S8_reconnect_no_reload_same_tab"] = {"ok": True}

                # S9: Same user, role change (manager -> viewer) live -> no replay into viewer.
                oracle9 = tmp / "s9.jsonl"
                with _run_server(app_file, oracle9, jwt_secret=secret, ttl_s=10) as (base_url, _):
                    ctx9 = _make_context(browser)
                    try:
                        _set_actor(ctx9, base_url, "alice-syn", ["manager"], secret)
                        page9 = ctx9.new_page()
                        rec9 = _new_record()
                        _attach_ws_recorder(page9, rec9)
                        _setup_alice(page9, base_url, oracle9)
                        mgr_ctx = _assert_opaque_context(rec9["hellos"][0], "alice-syn", "manager")
                        rec9["hellos"].clear()
                        rec9["ws_sent"].clear()
                        _set_actor(ctx9, base_url, "alice-syn", ["viewer"], secret)
                        page9.reload(wait_until="domcontentloaded")
                        _wait_calc(page9, "ROLES:viewer")
                        time.sleep(0.6)
                        dom9 = _dom_state(page9)
                        vwr_ctx = _assert_opaque_context(rec9["hellos"][0], "alice-syn", "viewer")
                        vwr_calcs = [e for e in _read_oracle(oracle9) if e["event"] == "server_calc" and e["roles"] == ["viewer"]]
                        assert mgr_ctx != vwr_ctx
                        assert "MANAGER_ONLY_PANEL" not in dom9["texts"]
                        assert dom9["note"] == "" and dom9["category"] == "All"
                        assert vwr_calcs and all(e["note"] == "" and e["category"] == "All" for e in vwr_calcs)
                        assert not rec9["pageerrors"]
                    finally:
                        ctx9.close()
                results["S9_same_user_role_change_live"] = {"ok": True}

                # S10: Auth mode switch (jwt -> none local) purges, then local anonymous restart keeps state.
                port10 = _free_port()
                oracle10 = tmp / "s10.jsonl"
                ctx10 = _make_context(browser)
                try:
                    with _run_server(app_file, oracle10, auth_mode="jwt", jwt_secret=secret, port=port10, ttl_s=10) as (base_url, _):
                        _set_actor(ctx10, base_url, "alice-syn", ["manager"], secret)
                        page10 = ctx10.new_page()
                        _setup_alice(page10, base_url, oracle10)
                        page10.goto("about:blank")
                    with _run_server(app_file, oracle10, auth_mode="none", port=port10, ttl_s=10) as (base_url, _):
                        ctx10.clear_cookies()
                        page10.goto(base_url + "/", wait_until="domcontentloaded")
                        _wait_calc(page10, "USER:anon")
                        time.sleep(0.6)
                        dom10 = _dom_state(page10)
                        assert dom10["note"] == "" and dom10["category"] == "All"
                        # Now save an anonymous edit and confirm continuity across local anonymous restart.
                        note_in = page10.locator('[data-id="k:note"] input')
                        note_in.fill("LOCAL_ANON_VALUE")
                        note_in.press("Enter")
                        _wait_calc(page10, "note=LOCAL_ANON_VALUE")
                        page10.goto("about:blank")
                    with _run_server(app_file, oracle10, auth_mode="none", port=port10, ttl_s=10) as (base_url, _):
                        page10.goto(base_url + "/", wait_until="domcontentloaded")
                        _wait_calc(page10, "note=LOCAL_ANON_VALUE")
                finally:
                    ctx10.close()
                results["S10_mode_switch_and_local_anon"] = {"ok": True}
            finally:
                browser.close()
    return {"browser": engine, "scenarios": results}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON summary path")
    parser.add_argument("--browser", choices=("chromium", "webkit"), default="chromium")
    args = parser.parse_args()
    summary = run_suite(args.browser)
    text = json.dumps(summary, indent=2)
    if args.output:
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
