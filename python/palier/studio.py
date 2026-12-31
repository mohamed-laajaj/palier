"""Loopback-only brand editor. The native app gets a frame parent, never a file-writing API."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import socket
import socketserver
import tempfile
import threading
import tomllib
import webbrowser
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .config import load_project
from .design import Theme
from .errors import PalierError

HOST = "127.0.0.1"
LIMIT = 1 << 20
MARKER = "/* Palier-Ligne/1 "


def _configure(original: bytes, filename: str) -> bytes:
    """Edit a single line, preserving comments, other sections and line endings."""
    text = original.decode()
    expected = tomllib.loads(text)
    ui = expected.setdefault("ui", {})
    newline = "\r\n" if "\r\n" in text else "\n"
    line = f'theme = "{filename}"'
    section = re.search(r"(?m)^[ \t]*\[[ \t]*ui[ \t]*\][ \t]*(?:#.*)?\r?$", text)
    if "theme" in ui:
        start = section.end() if section else 0
        prefix = "" if section else r"ui[ \t]*\.[ \t]*"
        match = re.search(
            rf"""(?m)^[ \t]*{prefix}theme[ \t]*=[ \t]*(?P<value>"(?:\\.|[^"\\\n])*"|'[^'\n]*')[ \t]*(?:#.*)?\r?$""",
            text[start:],
        )
        if not match:
            raise ValueError("Declare the theme on one line in [ui] before saving in Studio.")
        left, right = match.span("value")
        text = text[: start + left] + f'"{filename}"' + text[start + right :]
    elif section:
        pos = text.find("\n", section.end())
        if pos < 0:
            text += newline + line + newline
        else:
            text = text[: pos + 1] + line + newline + text[pos + 1 :]
    else:
        separator = newline if text and not text.endswith("\n") else ""
        text += separator + "[ui]" + newline + line + newline
    ui["theme"] = filename
    if tomllib.loads(text) != expected:
        raise ValueError("Cannot preserve the other palier.toml settings.")
    return text.encode()


def _read(path: Path) -> bytes | None:
    if path.is_symlink():
        raise ValueError(f"{path.name} is a symbolic link. No changes were made.")
    return path.read_bytes() if path.exists() else None


def _replace(path: Path, previous: bytes | None, content: bytes | None) -> None:
    if _read(path) != previous:
        raise ValueError(f"{path.name} changed. Restart Studio to pick up that version.")
    if content == previous:
        return
    if content is None:
        path.unlink()
        return
    # Exclusive publication for a new file, atomic replacement for existing
    # files. No half-written sheet or configuration is visible to the watcher.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(content)
            stream.close()
            if previous is None:
                os.link(tmp, path)
            else:
                tmp.chmod(path.stat().st_mode & 0o777)
                os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


class ProjectTheme:
    def __init__(self, script: Path):
        self.script = script.resolve(strict=True)
        if not self.script.is_file():
            raise ValueError("Expected an application script.")
        self.config = self.script.with_name("palier.toml")
        self.before = self.current = _read(self.config)
        project = load_project(self.script)
        self.initial = project.theme or "default"
        self.locale = project.locale
        self.original: Path | None = None
        self.sheet: bytes | None = None
        if self.initial.lower().endswith(".css"):
            path = (self.config.parent / self.initial).resolve()
            if path.is_relative_to(self.config.parent) and path.is_file() and path.stat().st_size <= LIMIT:
                self.original, self.sheet = path, _read(path)
        # Never overwrite an existing stylesheet, even a hand-modified editor export.
        self.target = self.config.with_name("theme.css")
        suffix = 1
        while self.target.exists() or self.target.is_symlink():
            suffix += 1
            self.target = self.config.with_name(f"theme-{suffix}.css")
        self.written: bytes | None = None
        self.revision = secrets.token_urlsafe(24)
        self.lock = threading.Lock()

    def info(self) -> dict[str, Any]:
        sheet = self.written or self.sheet or b""
        spec = self.target.name if self.written else self.initial
        return {
            "script": self.script.name,
            "locale": self.locale,
            "name": Path(spec).name,
            "destination": self.target.name,
            "css": sheet.decode() if sheet.startswith(MARKER.encode()) else None,
            "original": {
                "name": Path(self.initial).name,
                "css": self.sheet.decode() if self.sheet and self.sheet.startswith(MARKER.encode()) else None,
            },
            "revision": self.revision,
            "canRestore": self.written is not None,
        }

    def apply(self, revision: str, css: str | None) -> dict[str, Any]:
        with self.lock:
            if not secrets.compare_digest(revision.encode(), self.revision.encode()):
                raise ValueError("The theme changed in another tab. Reload Studio.")
            if _read(self.config) != self.current or (self.original and _read(self.original) != self.sheet):
                raise ValueError("The project changed on disk. Restart Studio before saving.")
            if css is None:
                if self.written is None or _read(self.target) != self.written:
                    raise ValueError("The saved version is no longer available.")
                _replace(self.config, self.current, self.before)
                self.current = self.before
                _replace(self.target, self.written, None)
                self.written = None
            else:
                if not css.startswith(MARKER) or len(css.encode()) > LIMIT:
                    raise ValueError("Invalid Palier theme.")
                try:
                    validated = Theme(name="studio", css=css)
                except PalierError as exc:
                    raise ValueError("Invalid style sheet.") from exc
                if not validated.css:
                    raise ValueError("The theme is empty.")
                config = _configure(self.current or b"", self.target.name)
                content = css.encode()
                _replace(self.target, self.written, content)
                try:
                    _replace(self.config, self.current, config)
                except (ValueError, OSError):
                    _replace(self.target, content, self.written)
                    raise
                self.written, self.current = content, config
            self.revision = secrets.token_urlsafe(24)
            return self.info()


def _assets() -> dict[str, tuple[str, bytes]]:
    package = Path(__file__).parent
    assets_dir = package / "web"
    font = assets_dir / "fonts/geist.woff2"
    if not (assets_dir / "studio.html").is_file() and package.parent.name == "python":
        assets_dir = package.parents[1] / "assets/studio"
        font = package.parents[1] / "server/web/fonts/geist.woff2"
    return {
        "/": ("text/html; charset=utf-8", (assets_dir / "studio.html").read_bytes()),
        "/studio.css": ("text/css", (assets_dir / "studio.css").read_bytes()),
        "/geist.woff2": ("font/woff2", font.read_bytes()),
        **{
            "/" + name: ("text/javascript", (assets_dir / name).read_bytes())
            for name in ("strings.js", "identity.js", "logo.js", "studio.js")
        },
    }


def _handler(project: ProjectTheme, app: str) -> type[BaseHTTPRequestHandler]:
    assets = _assets()

    class Handler(BaseHTTPRequestHandler):
        server: ThreadingHTTPServer

        def log_message(self, format: str, *args: Any) -> None:
            pass

        @property
        def host(self) -> str:
            return f"{HOST}:{self.server.server_address[1]}"

        def reply(self, status: int, data: Any, mime: str = "application/json") -> None:
            body = data if isinstance(data, bytes) else json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data: blob:; "
                f"frame-src {app}; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.headers.get("Host") != self.host:
                return self.reply(403, {})
            if self.path == "/project":
                with project.lock:
                    return self.reply(200, {**project.info(), "app": app})
            # Studio's language selector may be initialized from the root URL.
            path = self.path.partition("?")[0]
            if path not in assets:
                return self.reply(404, {})
            mime, data = assets[path]
            self.reply(200, data, mime)

        def do_POST(self) -> None:
            if (
                self.path not in ("/save", "/restore")
                or self.headers.get("Host") != self.host
                or self.headers.get("Origin") != "http://" + self.host
                or self.headers.get("Content-Type") != "text/css"
                or not self.headers.get("X-Palier-Studio")
            ):
                return self.reply(403, {})
            try:
                size = int(self.headers.get("Content-Length", "-1"))
                if not 0 <= size <= LIMIT or self.headers.get("Transfer-Encoding"):
                    return self.reply(413, {"error": "Theme too large."})
                self.connection.settimeout(5)
                body = self.rfile.read(size)
                if len(body) != size:
                    return self.reply(400, {})
                result = project.apply(
                    self.headers["X-Palier-Studio"], body.decode() if self.path == "/save" else None
                )
            except ValueError as exc:
                return self.reply(409, {"error": str(exc)})
            except OSError:
                return self.reply(
                    409, {"error": "Cannot write. Check project files and permissions."}
                )
            self.reply(200, result)

    return Handler


class _LoopbackHTTPServer(ThreadingHTTPServer):
    def server_bind(self) -> None:
        # Skip HTTPServer's socket.getfqdn("127.0.0.1"), which can stall startup
        # for 30s+ on offline hosts or macOS runners with slow reverse DNS.
        socketserver.TCPServer.server_bind(self)
        self.server_name = HOST
        self.server_port = int(self.server_address[1])


@contextmanager
def studio(script: Path, *, port: int = 0, launch: bool = True) -> Iterator[argparse.Namespace]:
    if not 0 <= port <= 65535:
        raise ValueError("Invalid Studio port.")
    project = ProjectTheme(script)
    with socket.socket() as vacant:
        vacant.bind((HOST, 0))
        native = vacant.getsockname()[1]
        server = _LoopbackHTTPServer((HOST, port), _handler(project, f"http://{HOST}:{native}"))
    origin = f"http://{HOST}:{server.server_port}"
    stop = threading.Event()

    def announce() -> None:
        while not stop.wait(0.08):
            try:
                with socket.create_connection((HOST, native), timeout=0.4):
                    break
            except OSError:
                continue
        if not stop.is_set():
            print(f"Palier Studio: {origin}/", flush=True)
            if launch:
                webbrowser.open(origin + "/", new=2)

    with server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        threading.Thread(target=announce, daemon=True).start()
        try:
            yield argparse.Namespace(script=project.script, host=HOST, port=native, studio_origin=origin)
        finally:
            stop.set()
            server.shutdown()
            thread.join()
