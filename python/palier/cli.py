"""Command line entry point for Palier."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from ._version import __version__
from .config import load_project
from .knobs import MAX_CANCEL_GRACE_MS, env_bool, validate_runtime_env
from .pep723 import build_uv_command, parse_pep723, uv_launcher

_TEMPLATE_CHOICES = ("quote", "sales", "async")

SERVER = "palier-server.exe" if os.name == "nt" else "palier-server"

EXIT_OK = 0
EXIT_REJECTED = 1
EXIT_USAGE = 2
EXIT_COULD_NOT_TELL = 3


def _find_server() -> str:
    built = Path(__file__).resolve().parents[2] / "server" / "target" / "release" / SERVER
    bundled = Path(__file__).resolve().parent / "bin" / SERVER
    local = next((str(path) for path in (bundled, built) if path.is_file() and os.access(path, os.X_OK)), None)
    found = os.environ.get("PALIER_SERVER") or local or shutil.which(SERVER)
    if not found:
        print(
            "palier: the server is not built. Run: cargo build --release --manifest-path server/Cargo.toml",
            file=sys.stderr,
        )
        sys.exit(EXIT_COULD_NOT_TELL)
    return found


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    if proc.poll() is not None:
        return
    try:
        if sys.platform != "win32" and os.name == "posix":
            try:
                os.killpg(proc.pid, sig)
                return
            except (ProcessLookupError, PermissionError):
                pass  # ok: fallback to direct child signalling
        if sig == getattr(signal, "SIGKILL", -1):
            proc.kill()
        else:
            proc.terminate()
    except OSError:
        pass  # deliberate: process already exited


def _run_managed(command: list[str], env: dict[str, str]) -> int:
    """Keep the service in one private process group, even through uv."""
    # Native argv is [server, host, port, python, script].
    native = (
        len(command) == 5 and command[3] == sys.executable and command[2].isdecimal()
        and (command[0] == env.get("PALIER_SERVER") or Path(command[0]).name == SERVER)
    )
    via_uv = sys.platform != "win32" and os.name == "posix" and env.get("_PALIER_UV_GROUP") == "1"
    popen_kwargs: dict[str, Any] = {"env": env}
    if sys.platform != "win32" and os.name == "posix":
        # A second signal to the outer CLI must reach the server too, not
        # just uv and the inner CLI. Never join an unrelated caller's group.
        nested = native and via_uv and os.getpgrp() == os.getppid()
        if native:
            env.pop("_PALIER_UV_GROUP", None)
        popen_kwargs["start_new_session"] = not nested
    proc = subprocess.Popen(command, **popen_kwargs)
    prev_term = signal.getsignal(signal.SIGTERM)
    prev_int = signal.getsignal(signal.SIGINT)
    signals_received = 0

    def _forward(_signum: int, _frame: Any) -> None:
        nonlocal signals_received
        if proc.poll() is not None:
            return
        signals_received += 1
        if signals_received == 1:
            if not native and not via_uv:
                _signal_group(proc, signal.SIGTERM)
            elif os.name == "posix" or _signum != signal.SIGINT:
                # uv forwards SIGTERM itself. Signalling the group would
                # deliver it twice and kill workers before they can drain.
                # On Windows the console already sent Ctrl+C to Rust.
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
        else:
            _signal_group(proc, getattr(signal, "SIGKILL", signal.SIGTERM))

    try:
        signal.signal(signal.SIGTERM, _forward)
        signal.signal(signal.SIGINT, _forward)
        while True:
            try:
                rc = proc.wait()
                if sys.platform != "win32" and via_uv and not native and rc < 0 and signals_received < 2:
                    # A killed wrapper can leave its children running.
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass  # The group may already have been killed.
                return EXIT_OK if signals_received and rc in (0, -signal.SIGINT, -signal.SIGTERM) else rc
            except KeyboardInterrupt:
                _forward(signal.SIGINT, None)
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)
        if proc.poll() is None:
            _signal_group(proc, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _signal_group(proc, getattr(signal, "SIGKILL", signal.SIGTERM))
                proc.wait()
            except OSError:
                pass  # deliberate: process already exited


def run(args: argparse.Namespace) -> int:
    package_root = str(Path(__file__).resolve().parents[1])
    paths = [package_root, *filter(None, [os.environ.get("PYTHONPATH")])]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(paths)}
    env.pop("PALIER_ISOLATED_CHILD", None)
    if origin := getattr(args, "studio_origin", None):
        env.pop("PALIER_BASE_PATH", None)
        env.update(PALIER_STUDIO_ORIGIN=origin, PALIER_FRAME_ANCESTORS=origin,
                   PALIER_STUDIO_ORIGINAL=load_project(args.script).theme or "default")
    try:
        if not getattr(args, "inspect", False):
            env_bool("PALIER_INSPECT", default=False, environ=env)
    except ValueError as err:
        print(f"palier run: {err}", file=sys.stderr)
        return EXIT_USAGE
    env.pop("PALIER_INSPECT", None)
    if getattr(args, "inspect", False):
        if args.host not in ("127.0.0.1", "::1"):
            print("palier run: --inspect requires loopback.", file=sys.stderr)
            return EXIT_USAGE
        env["PALIER_INSPECT"] = "1"
    port = getattr(args, "port", 8600)
    if not isinstance(port, int) or isinstance(port, bool) or port < 0 or port > 65535:
        print(f"palier run: --port must be between 0 and 65535 (got {port}).", file=sys.stderr)
        return EXIT_USAGE
    workers = getattr(args, "workers", None)
    if workers is not None:
        if workers < 1 or workers > 32:
            print(f"palier run: --workers must be between 1 and 32 (got {workers}).", file=sys.stderr)
            return EXIT_USAGE
        env["PALIER_WORKERS"] = str(workers)
    if getattr(args, "isolate_sessions", False):
        env["PALIER_ISOLATE_SESSIONS"] = "1"
    run_timeout = getattr(args, "run_timeout", None)
    if run_timeout is not None:
        if run_timeout < 0:
            print("palier run: --run-timeout must be non-negative.", file=sys.stderr)
            return EXIT_USAGE
        env["PALIER_RUN_TIMEOUT_S"] = str(run_timeout)
    cancel_grace_ms = getattr(args, "cancel_grace_ms", None)
    if cancel_grace_ms is not None:
        if cancel_grace_ms < 0 or cancel_grace_ms > MAX_CANCEL_GRACE_MS:
            print(
                f"palier run: --cancel-grace-ms must be between 0 and {MAX_CANCEL_GRACE_MS} (got {cancel_grace_ms}).",
                file=sys.stderr,
            )
            return EXIT_USAGE
        env["PALIER_CANCEL_GRACE_MS"] = str(cancel_grace_ms)
    try:
        _, unknown_vars = validate_runtime_env(env)
    except ValueError as err:
        print(f"palier run: {err}", file=sys.stderr)
        return EXIT_USAGE
    if unknown_vars:
        print(
            "palier: warning: unrecognized environment variable(s) (ignored by Palier): "
            + ", ".join(unknown_vars),
            file=sys.stderr,
        )
    if not getattr(args, "no_uv", False):
        try:
            source = args.script.read_text(encoding="utf-8")
            meta = parse_pep723(source)
        except (OSError, UnicodeDecodeError) as err:
            print(f"palier run: unreadable script {args.script}: {err}", file=sys.stderr)
            return EXIT_USAGE
        except ValueError as err:
            print(f"palier run: invalid PEP 723 metadata in {args.script}: {err}", file=sys.stderr)
            return EXIT_USAGE
        if meta is not None and (meta.dependencies or meta.requires_python or meta.tool_uv):
            uv_bin = shutil.which("uv")
            if uv_bin:
                uv_env = env.copy()
                if os.name == "posix":
                    uv_env["_PALIER_UV_GROUP"] = "1"
                try:
                    with ExitStack() as stack:
                        launcher = stack.enter_context(uv_launcher(args.script, source, meta))
                        if Path(package_root).name in ("site-packages", "dist-packages"):
                            # Do not mix the host's binary extensions into the uv interpreter.
                            temp = stack.enter_context(tempfile.TemporaryDirectory(prefix="palier-uv-"))
                            shutil.copytree(Path(package_root) / "palier", Path(temp) / "palier",
                                            ignore=shutil.ignore_patterns("__pycache__", "bin"))
                            uv_env["PYTHONPATH"] = os.pathsep.join([temp, *paths[1:]])
                            uv_env["PALIER_SERVER"] = _find_server()
                        cmd = build_uv_command(args.script, meta, args, uv_bin=uv_bin,
                                               package_root=package_root, launcher=launcher)
                        return _run_managed(cmd, env=uv_env)
                except (OSError, ValueError) as err:
                    print(f"palier run: could not launch uv: {err}", file=sys.stderr)
                    return EXIT_USAGE
                except KeyboardInterrupt:
                    return EXIT_OK
            print(
                f"palier: PEP 723 requirements declared in {args.script}, but 'uv' was not found; running with current Python.",
                file=sys.stderr,
            )

    command = [_find_server(), args.host, str(args.port), sys.executable, str(args.script)]
    try:
        parent = env.get("TMPDIR") if os.name == "posix" else env.get("TEMP") or env.get("TMP")
        root = tempfile.mkdtemp(prefix="palier-instance-", dir=parent or None)
        owned = os.lstat(root)
        env["_PALIER_UPLOAD_ROOT"] = os.path.abspath(root)
        try:
            return _run_managed(command, env=env)
        finally:
            if not os.path.samestat(owned, os.lstat(root)):
                raise OSError("The upload directory was replaced.")
            shutil.rmtree(root)
    except KeyboardInterrupt:
        return EXIT_OK
    except OSError as exc:
        print(f"palier: could not run server or manage upload_dir: {exc}", file=sys.stderr)
        return EXIT_COULD_NOT_TELL


def _parse_query_params(raw_params: list[str] | None) -> dict[str, list[str]]:
    query: dict[str, list[str]] = {}
    for item in raw_params or []:
        if "=" not in item:
            raise ValueError(f"invalid --param {item!r}: expected KEY=VALUE format")
        key, value = item.split("=", 1)
        if not key:
            raise ValueError(f"invalid --param {item!r}: key must not be empty")
        query.setdefault(key, []).append(value)
    return query


def export_html_cli(args: argparse.Namespace) -> int:
    from .export import ExportScriptError, export_script_to_html

    if not args.script.is_file():
        print(f"palier: no such file: {args.script}", file=sys.stderr)
        return EXIT_USAGE
    max_rows = getattr(args, "max_table_rows", 5000)
    if not isinstance(max_rows, int) or isinstance(max_rows, bool) or max_rows < 0:
        print(f"palier export html: --max-table-rows must be >= 0 (got {max_rows!r})", file=sys.stderr)
        return EXIT_USAGE
    try:
        query = _parse_query_params(getattr(args, "param", None))
    except ValueError as err:
        print(f"palier export html: {err}", file=sys.stderr)
        return EXIT_USAGE

    out_path = args.out if getattr(args, "out", None) is not None else Path(f"{args.script.stem}.html")
    try:
        stats = export_script_to_html(
            args.script,
            out_path,
            title=getattr(args, "title", None),
            query=query or None,
            max_table_rows=max_rows,
            strict=getattr(args, "strict", False),
            timeout=getattr(args, "timeout", 15),
        )
    except (UnicodeDecodeError, SyntaxError, ExportScriptError) as err:
        print(f"palier export html: script failed ({type(err).__name__}: {err})", file=sys.stderr)
        return EXIT_REJECTED
    except ValueError as err:
        print(f"palier export html: {err}", file=sys.stderr)
        return EXIT_USAGE
    except Exception as err:  # noqa: BLE001 - translate unexpected script errors at the CLI boundary
        print(f"palier export html: {type(err).__name__}: {err}", file=sys.stderr)
        return EXIT_COULD_NOT_TELL

    if getattr(args, "json", False):
        print(json.dumps(stats, indent=2, ensure_ascii=False))
    else:
        for warning in stats["warnings"]:
            print(f"palier export: {warning}", file=sys.stderr)
        print(
            f"Exported {args.script} -> {out_path} "
            f"({stats['elements']} elements, {stats['tables']} table(s), "
            f"{stats['charts']} chart(s), {stats['bytes']} bytes)."
        )
    return EXIT_OK


def docs(args: argparse.Namespace) -> int:
    from .reference import guide

    print(guide(args.json))
    return EXIT_OK


def theme(args: argparse.Namespace) -> int:
    """Without a script the editor remains a self-contained, offline file."""
    import webbrowser

    if args.script:
        if args.out:
            raise ValueError("--out exports the offline editor; use it without a script.")
        from .studio import studio

        with studio(args.script, port=args.port, launch=not args.no_open) as app:
            return run(app)
    if args.port or args.no_open:
        raise ValueError("--port and --no-open require an application script.")
    package = Path(__file__).resolve().parent
    ready = package / "web/theme.html"
    assets_dir = package.parents[1] / "assets/studio"
    if not ready.is_file() and not (package.parent.name == "python" and (assets_dir / "studio.html").is_file()):
        raise ValueError("Missing Palier theme editor. Reinstall the package.")
    if args.out:
        if ready.is_file():
            contents = ready.read_bytes()
        else:
            import runpy

            build = runpy.run_path(str(assets_dir / "build.py"))["build"]
            contents = build().encode("utf-8")
        with args.out.open("xb") as file:
            file.write(contents)
        print(args.out.resolve())
    else:
        if not ready.is_file():
            import runpy

            ready = Path(tempfile.mkdtemp(prefix="palier-theme-")) / "theme.html"
            ready.write_text(runpy.run_path(str(assets_dir / "build.py"))["build"](), encoding="utf-8")
        url = ready.as_uri()
        print(url)
        webbrowser.open(url, new=2)
    return EXIT_OK


def demo(args: argparse.Namespace) -> int:
    """Launch the built-in interactive demo directly from the installed package."""
    script = Path(__file__).resolve().with_name("_demo.py")
    if not script.is_file():
        print("palier demo: built-in demo script is missing. Reinstall the package.", file=sys.stderr)
        return EXIT_COULD_NOT_TELL
    run_args = argparse.Namespace(
        script=script,
        host=args.host,
        port=args.port,
        inspect=args.inspect,
        workers=None,
        run_timeout=None,
        isolate_sessions=False,
        cancel_grace_ms=None,
        no_uv=True,
    )
    return run(run_args)


def init(args: argparse.Namespace) -> int:
    import importlib.util

    from .reference import EXAMPLES, TEMPLATE_EXTRAS

    path = args.directory / "app.py"
    args.directory.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as app:
            app.write(EXAMPLES[args.template].rstrip() + "\n")
    except FileExistsError:
        print(
            f"palier init: {path} already exists; refusing to overwrite existing code. "
            f"Choose a new directory or run: palier run {path}",
            file=sys.stderr,
        )
        return EXIT_USAGE
    for extra, module, install_cmd in TEMPLATE_EXTRAS.get(args.template, ()):
        if importlib.util.find_spec(module) is None:
            print(
                f"Template {args.template!r} requires extra {extra!r} "
                f"({module} is not installed): {install_cmd}"
            )
    print(f"palier run {path}")
    return EXIT_OK


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="palier", description="Reactive Python apps on Rust and Arrow.")
    parser.add_argument("--version", action="version", version=f"Palier {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    command = commands.add_parser("init", help="create a working app without overwriting existing code")
    command.add_argument("directory", nargs="?", type=Path, default=Path("."))
    command.add_argument(
        "--template",
        choices=_TEMPLATE_CHOICES,
        default="quote",
        help="starter template: quote (base), sales (requires palier[data]), async (base)",
    )
    command.set_defaults(action=init)

    command = commands.add_parser("run", help="serve a reactive app")
    command.add_argument("--inspect", action="store_true", help="show actual execution decisions, on loopback only")
    command.add_argument("--host", default="127.0.0.1")
    command.add_argument("--port", type=int, default=8600)
    command.add_argument("--workers", type=int, default=None, help="number of Python worker processes (breaks GIL)")
    command.add_argument("--run-timeout", type=int, help="seconds per run (0 disables; positive values require process isolation)")
    command.add_argument("--isolate-sessions", action="store_true", help="use a separate interpreter per session; no cross-process cache reuse")
    command.add_argument("--cancel-grace-ms", type=int, help="milliseconds (0..60000) before terminating a blocked isolated interpreter")
    command.add_argument("--no-uv", action="store_true", help="skip PEP 723 uv environment delegation")
    command.add_argument("script", type=Path)
    command.set_defaults(action=run)

    command = commands.add_parser("demo", help="launch the built-in interactive demo (no clone or extra install needed)")
    command.add_argument("--inspect", action="store_true", help="show actual execution decisions, on loopback only")
    command.add_argument("--host", default="127.0.0.1")
    command.add_argument("--port", type=int, default=8600)
    command.set_defaults(action=demo)

    command = commands.add_parser("docs", help="show the installed API and executable examples")
    fmt = command.add_mutually_exclusive_group()
    fmt.add_argument("--llm", action="store_true", help="compact Markdown (default)")
    fmt.add_argument("--json", action="store_true", help="machine-readable API reference")
    command.set_defaults(action=docs)

    command = commands.add_parser("theme", help="open the offline brand editor or style a live app locally")
    command.add_argument("script", nargs="?", type=Path, help="run this app in Studio on loopback")
    command.add_argument("--port", type=int, default=0, help="Studio port (automatic by default)")
    command.add_argument("--no-open", action="store_true", help="print the Studio URL without opening a browser")
    command.add_argument("-o", "--out", type=Path, help="save a standalone editor instead of opening the browser")
    command.set_defaults(action=theme)

    command = commands.add_parser("export", help="export an app as a standalone offline HTML file")
    export_sub = command.add_subparsers(dest="export_format", required=True)
    export_html_cmd = export_sub.add_parser("html", help="export a standalone offline HTML snapshot")
    export_html_cmd.add_argument("-o", "--out", type=Path, default=None, help="output HTML file path (default: <script.stem>.html)")
    export_html_cmd.add_argument("--title", type=str, default=None, help="override document title")
    export_html_cmd.add_argument("--param", action="append", default=[], metavar="KEY=VALUE", help="set a keyed control (repeatable)")
    export_html_cmd.add_argument("--timeout", type=float, default=15, help="seconds to wait for async reads (default: 15)")
    export_html_cmd.add_argument("--strict", action="store_true", help="reject partial exports and adapted charts")
    export_html_cmd.add_argument(
        "--max-table-rows", type=int, default=5000,
        help="maximum embedded rows per table (default: 5000); does not limit SQL or enable remote=True",
    )
    export_html_cmd.add_argument("--json", action="store_true", help="emit export stats as JSON")
    export_html_cmd.add_argument("script", type=Path)
    export_html_cmd.set_defaults(action=export_html_cli)

    args = parser.parse_args(argv)
    try:
        if args.action is run:
            if not args.script.is_file():
                parser.error(f"no such file: {args.script}")
            load_project(args.script)
        sys.exit(args.action(args))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
