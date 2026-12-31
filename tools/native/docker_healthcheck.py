"""Container readiness probe for Palier: follows PALIER_BASE_PATH and the configured port."""

from __future__ import annotations

import argparse
import os
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8600
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SERVER_NAMES = frozenset({"palier-server", "palier-server.exe"})


def normalize_base_path(raw: str) -> str:
    """Normalize PALIER_BASE_PATH identically to server/src/main.rs."""
    prefix = raw.strip().rstrip("/")
    if not prefix:
        return ""
    if not prefix.startswith("/"):
        raise ValueError("Invalid PALIER_BASE_PATH; expected /my-app/")
    segments = prefix[1:].split("/")
    if any(not seg or not _SEGMENT_RE.match(seg) for seg in segments):
        raise ValueError("Invalid PALIER_BASE_PATH; expected /my-app/")
    return prefix


def parse_port(raw: str) -> int:
    text = raw.strip()
    if not text.isdigit():
        raise ValueError(f"Invalid port value: expected integer in 1..=65535 (got {raw!r})")
    port = int(text)
    if not 1 <= port <= 65535:
        raise ValueError(f"Invalid port value: expected integer in 1..=65535 (got {port})")
    return port


def probe_host_for_bind(host: str) -> str:
    """Map a bind address to a local probe address without leaving the container."""
    cleaned = host.strip()
    if not cleaned or cleaned in ("0.0.0.0", "127.0.0.1", "localhost"):
        return "127.0.0.1"
    if cleaned in ("::", "::1", "[::]", "[::1]"):
        return "[::1]"
    bare = cleaned.strip("[]")
    return f"[{bare}]" if ":" in bare else bare


def parse_cmdline_bind(argv: Sequence[str]) -> tuple[str | None, int | None]:
    """Extract bind host and port from PID 1 argv (palier run ... or palier-server <host> <port>)."""
    if not argv:
        return None, None
    first_name = Path(argv[0]).name
    if first_name in _SERVER_NAMES and len(argv) >= 3:
        try:
            return argv[1], parse_port(argv[2])
        except ValueError:
            return argv[1], None

    host: str | None = None
    port: int | None = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--port" and i + 1 < len(argv):
            port = parse_port(argv[i + 1])
            i += 2
            continue
        if arg.startswith("--port="):
            port = parse_port(arg.split("=", 1)[1])
            i += 1
            continue
        if arg == "--host" and i + 1 < len(argv):
            host = argv[i + 1]
            i += 2
            continue
        if arg.startswith("--host="):
            host = arg.split("=", 1)[1]
            i += 1
            continue
        i += 1
    return host, port


def read_pid1_cmdline(proc_path: Path = Path("/proc/1/cmdline")) -> list[str]:
    try:
        raw = proc_path.read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]


def build_ready_url(
    *,
    env: Mapping[str, str] | None = None,
    cmdline: Sequence[str] | None = None,
    host: str | None = None,
    port: int | None = None,
    base_path: str | None = None,
) -> str:
    environ = os.environ if env is None else env
    cmd_host, cmd_port = parse_cmdline_bind(cmdline or ())

    # An explicit command bypasses the entrypoint defaults. A bare
    # "palier run app.py" uses the CLI defaults, even if PORT is set.
    if cmdline and "run" in cmdline[:4]:
        cmd_host = cmd_host or DEFAULT_HOST
        cmd_port = cmd_port or DEFAULT_PORT
    raw_host = host if host is not None else (cmd_host or environ.get("HOST") or DEFAULT_HOST)
    resolved_host = probe_host_for_bind(raw_host)

    if port is not None:
        resolved_port = parse_port(str(port))
    elif cmd_port is not None:
        resolved_port = cmd_port
    elif environ.get("PORT", "").strip():
        resolved_port = parse_port(environ["PORT"])
    else:
        resolved_port = DEFAULT_PORT

    raw_base = environ.get("PALIER_BASE_PATH", "") if base_path is None else base_path
    prefix = normalize_base_path(raw_base)
    return f"http://{resolved_host}:{resolved_port}{prefix}/ready"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def check_ready(url: str, *, timeout: float = 2.0) -> tuple[bool, int | None, str]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    request = urllib.request.Request(url, method="GET")
    try:
        with opener.open(request, timeout=timeout) as response:
            status = int(response.status)
            body = response.read(256).decode("utf-8", errors="replace").strip()
            return status == 200 and body == "ready", status, "unexpected response" if body != "ready" else body
    except urllib.error.HTTPError as err:
        return False, int(err.code), err.reason or ""
    except (urllib.error.URLError, OSError, TimeoutError) as err:
        return False, None, type(err).__name__


def main(cli_args: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=None, help="Override probe host")
    parser.add_argument("--port", type=int, default=None, help="Override probe port")
    parser.add_argument("--base-path", default=None, help="Override PALIER_BASE_PATH")
    parser.add_argument("--timeout", type=float, default=2.0, help="HTTP timeout in seconds")
    parser.add_argument("--proc-cmdline", type=Path, default=Path("/proc/1/cmdline"))
    args = parser.parse_args(cli_args)

    try:
        cmdline = read_pid1_cmdline(args.proc_cmdline)
        url = build_ready_url(
            cmdline=cmdline,
            host=args.host,
            port=args.port,
            base_path=args.base_path,
        )
    except ValueError as err:
        print(f"palier-healthcheck: {err}", file=sys.stderr)
        return 2

    ok, status, detail = check_ready(url, timeout=args.timeout)
    if ok:
        return 0
    print(f"palier-healthcheck: {url} failed (status={status}, detail={detail})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
