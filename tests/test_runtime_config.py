"""End-to-end CLI, isolation matrix, blocking probe and doc-parity tests (PAL-011, PAL-044)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from palier import cli
from palier.knobs import KNOWN_ENV_VARS
from test_server_boundaries import SERVER
from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[1]


def _clean_env(tmp_path: Path, extra: dict[str, str | None] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PALIER_")}
    env.update(
        TMPDIR=str(tmp_path),
        TEMP=str(tmp_path),
        TMP=str(tmp_path),
        PYTHONPATH=str(ROOT / "python"),
        PALIER_SERVER=str(SERVER),
        PALIER_WATCH="0",
        PYTHONDONTWRITEBYTECODE="1",
    )
    if extra:
        for k, v in extra.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
    return env


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_ready_or_exit(proc: subprocess.Popen[str], url: str, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(url + "/metrics", timeout=1.0) as resp:
                if resp.status == 200 and json.loads(resp.read()).get("ready_workers") == 1:
                    return True
        except OSError:
            pass
        time.sleep(0.03)
    return False


def _stop(proc: subprocess.Popen[str]) -> tuple[int | None, str, str]:
    if proc.poll() is None:
        if os.name == "nt":
            # On Windows, proc.terminate() kills only `python -m palier run`,
            # leaving the child `palier-server.exe` holding stdout/stderr pipes open.
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                check=False,
            )
        else:
            proc.terminate()
        try:
            proc.wait(timeout=6)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    out = proc.stdout.read() if proc.stdout else ""
    err = proc.stderr.read() if proc.stderr else ""
    return proc.returncode, out, err


def _recv_run(ws, timeout: float = 10.0) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    events: list[dict[str, Any]] = []
    while True:
        msg = json.loads(ws.recv(timeout=timeout))
        op = msg.get("op")
        if op == "set":
            events.append(msg)
        elif op == "snapshot":
            events.extend(msg.get("elements", []))
        if op in ("run", "snapshot") and msg.get("run") and msg["run"].get("busy") is False:
            return events, msg["run"]


@contextmanager
def _cli_server(
    tmp_path: Path,
    source: str,
    *,
    cli_args: tuple[str, ...] = (),
    env_overrides: dict[str, str | None] | None = None,
):
    if not SERVER.is_file():
        pytest.skip("build palier-server first")
    script = tmp_path / "app.py"
    script.write_text(source, encoding="utf-8")
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    env = _clean_env(tmp_path, env_overrides)
    cmd = [
        sys.executable, "-B", "-m", "palier", "run", "--no-uv",
        "--host", "127.0.0.1", "--port", str(port),
        *cli_args, str(script),
    ]
    proc = subprocess.Popen(cmd, cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        ready = _wait_ready_or_exit(proc, url)
        yield proc, url, ready
    finally:
        _stop(proc)


PID_APP = 'import os, palier as p\np.text(f"pid={os.getpid()}")\n'


# ---------------------------------------------------------------------------
# PAL-011: CLI startup validation (fast unit + subprocess boundary)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("var", "val"),
    [
        ("PALIER_ISOLATE_SESSIONS", "enabled"),
        ("PALIER_ISOLATE_SESSIONS", "beaucoup"),
        ("PALIER_ISOLATE_SESSIONS", "2"),
        ("PALIER_CANCEL_GRACE_MS", "beaucoup"),
        ("PALIER_CANCEL_GRACE_MS", "-10"),
        ("PALIER_CANCEL_GRACE_MS", "60001"),
        ("PALIER_CANCEL_ON_DISCONNECT", "disabled"),
        ("PALIER_CANCEL_ON_DISCONNECT", "beaucoup"),
        ("PALIER_WORKER_CHECKPOINT", "disabled"),
        ("PALIER_WATCH", "enabled"),
        ("PALIER_INSPECT", "enabled"),
        ("PALIER_RESULT_MAX_BYTES", "beaucoup"),
        ("PALIER_RESULT_MAX_BYTES", "0"),
        ("PALIER_MAX_SESSIONS", "beaucoup"),
    ],
)
def test_cli_run_rejects_invalid_env_before_launching_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], var: str, val: str
) -> None:
    script = tmp_path / "app.py"
    script.write_text(PID_APP, encoding="utf-8")
    launched: list[list[str]] = []
    monkeypatch.setattr(cli, "_run_managed", lambda cmd, env: launched.append(cmd) or 0)
    for key in list(os.environ):
        if key.startswith("PALIER_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(var, val)
    with pytest.raises(SystemExit) as result:
        cli.main(["run", "--no-uv", str(script)])
    assert result.value.code == cli.EXIT_USAGE
    assert launched == []
    assert var in capsys.readouterr().err


def test_cli_run_warns_on_unknown_palier_var_without_blocking_or_leaking_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "app.py"
    script.write_text(PID_APP, encoding="utf-8")
    seen_token: list[str | None] = []
    monkeypatch.setattr(cli, "_find_server", lambda: "palier-server")
    monkeypatch.setattr(cli, "_run_managed", lambda cmd, env: seen_token.append(env.get("PALIER_PRIVATE_APP_TOKEN")) or 0)
    for key in list(os.environ):
        if key.startswith("PALIER_"):
            monkeypatch.delenv(key, raising=False)
    secret_value = "SYNTHETIC-APP-SECRET-3319"
    monkeypatch.setenv("PALIER_MAX_SESSION", "3")
    monkeypatch.setenv("PALIER_PRIVATE_APP_TOKEN", secret_value)
    with pytest.raises(SystemExit) as result:
        cli.main(["run", "--no-uv", str(script)])
    assert result.value.code == cli.EXIT_OK
    assert seen_token == [secret_value]
    err = capsys.readouterr().err
    assert "PALIER_MAX_SESSION" in err
    assert "PALIER_PRIVATE_APP_TOKEN" in err
    assert secret_value not in err


@pytest.mark.skipif(not SERVER.is_file(), reason="build palier-server first")
@pytest.mark.parametrize(("config", "expected"), [
    ({"PALIER_WATCH": "enabled"}, "invalid PALIER_WATCH"),
    ({"PALIER_ISOLATE_SESSIONS": "disabled"}, "invalid PALIER_ISOLATE_SESSIONS"),
    ({"PALIER_JWT_REQUIRE_EXP": "enabled"}, "invalid PALIER_JWT_REQUIRE_EXP"),
    ({"PALIER_CANCEL_GRACE_MS": "60001"}, "invalid PALIER_CANCEL_GRACE_MS"),
    ({"PALIER_RESULT_MAX_BYTES": "0"}, "invalid PALIER_RESULT_MAX_BYTES"),
    ({"PALIER_RUN_TIMEOUT_S": "5", "PALIER_ISOLATE_SESSIONS": "0"}, "conflicting configuration"),
    ({"PALIER_RUN_TIMEOUT_S": "5", "PALIER_ISOLATED_CHILD": "1"}, "AddrInUse"),
])
def test_direct_server_validates_config_before_binding(tmp_path, config, expected):
    # A valid configuration reaches bind; neither path needs to spawn workers.
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        result = subprocess.run(
            [str(SERVER), "127.0.0.1", str(busy.getsockname()[1]), sys.executable, os.devnull],
            env=_clean_env(tmp_path, config), capture_output=True, timeout=10, check=False,
        )
    assert result.returncode != 0
    assert expected in result.stderr.decode(errors="replace")


def test_cli_run_strips_inherited_anti_recursion_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "app.py"
    script.write_text(PID_APP, encoding="utf-8")
    seen_marker: list[str | None] = []
    monkeypatch.setattr(cli, "_find_server", lambda: "palier-server")
    monkeypatch.setattr(cli, "_run_managed", lambda cmd, env: seen_marker.append(env.get("PALIER_ISOLATED_CHILD")) or 0)
    for key in list(os.environ):
        if key.startswith("PALIER_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PALIER_ISOLATED_CHILD", "1")
    with pytest.raises(SystemExit) as result:
        cli.main(["run", "--no-uv", "--run-timeout", "5", str(script)])
    assert result.value.code == cli.EXIT_OK
    assert seen_marker == [None]


# ---------------------------------------------------------------------------
# PAL-044: Full 3x3x2 matrix + PAL-011 precedence + live blocking probes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cli_timeout", [None, 0, 5])
@pytest.mark.parametrize("env_isolate", [None, "0", "1", "enabled"])
@pytest.mark.parametrize("cli_isolate", [False, True])
def test_cli_isolation_timeout_precedence_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cli_timeout: int | None,
    env_isolate: str | None,
    cli_isolate: bool,
) -> None:
    script = tmp_path / "app.py"
    script.write_text(PID_APP, encoding="utf-8")
    seen_env: list[dict[str, str]] = []
    monkeypatch.setattr(cli, "_find_server", lambda: "palier-server")

    def record_policy(cmd, env):
        names = ("PALIER_ISOLATE_SESSIONS", "PALIER_RUN_TIMEOUT_S")
        seen_env.append({key: env[key] for key in names if key in env})
        return 0

    monkeypatch.setattr(cli, "_run_managed", record_policy)
    for key in list(os.environ):
        if key.startswith("PALIER_"):
            monkeypatch.delenv(key, raising=False)
    if env_isolate is not None:
        monkeypatch.setenv("PALIER_ISOLATE_SESSIONS", env_isolate)

    argv = ["run", "--no-uv"]
    if cli_timeout is not None:
        argv.extend(["--run-timeout", str(cli_timeout)])
    if cli_isolate:
        argv.append("--isolate-sessions")
    argv.append(str(script))

    with pytest.raises(SystemExit) as result:
        cli.main(argv)

    expect_invalid_env = (env_isolate == "enabled") and (not cli_isolate)
    expect_conflict = (cli_timeout == 5) and (env_isolate == "0") and (not cli_isolate)
    if expect_invalid_env or expect_conflict:
        assert result.value.code == cli.EXIT_USAGE
        assert seen_env == []
        err = capsys.readouterr().err
        assert "PALIER_ISOLATE_SESSIONS" in err
    else:
        assert result.value.code == cli.EXIT_OK
        assert len(seen_env) == 1
        expect_isolated = cli_isolate or (env_isolate == "1") or (cli_timeout == 5)
        from palier.knobs import resolve_isolation

        assert resolve_isolation(seen_env[0]) is expect_isolated


def test_live_cli_timeout_auto_isolates_and_kills_blocked_sync_code(tmp_path: Path) -> None:
    source = (
        "import time\nfrom pathlib import Path\nimport palier as p\n"
        "time.sleep(2.2)\n"
        'Path("completed.txt").write_text("yes", encoding="utf-8")\n'
        'p.text("done")\n'
    )
    with _cli_server(
        tmp_path,
        source,
        cli_args=("--run-timeout", "1", "--cancel-grace-ms", "100"),
    ) as (_proc, url, ready):
        assert ready
        t0 = time.monotonic()
        with connect(url.replace("http://", "ws://") + "/ws") as ws:
            events, run = _recv_run(ws)
            assert run.get("cancelled") is True
            assert run.get("forced") is True
            assert [e.get("kind") for e in events] == ["error"]
        remaining = 2.6 - (time.monotonic() - t0)
        if remaining > 0:
            time.sleep(remaining)
        assert not (tmp_path / "completed.txt").exists()


def test_live_cli_rejects_timeout_with_inherited_isolate_zero_and_allows_cli_override(tmp_path: Path) -> None:
    with _cli_server(
        tmp_path,
        PID_APP,
        cli_args=("--run-timeout", "5"),
        env_overrides={"PALIER_ISOLATE_SESSIONS": "0"},
    ) as (proc, _url, ready):
        rc, _out, err = _stop(proc)
        assert not ready
        assert rc == cli.EXIT_USAGE
        assert "conflicting configuration" in err

    with _cli_server(
        tmp_path,
        PID_APP,
        cli_args=("--run-timeout", "5", "--isolate-sessions"),
        env_overrides={"PALIER_ISOLATE_SESSIONS": "0"},
    ) as (_proc, url, ready):
        assert ready
        ws_url = url.replace("http://", "ws://") + "/ws"
        with connect(ws_url) as a, connect(ws_url) as b:
            ea, _ = _recv_run(a)
            eb, _ = _recv_run(b)
            assert ea[0]["props"]["body"] != eb[0]["props"]["body"]


def test_live_cli_shared_mode_runs_two_sessions_in_one_interpreter(tmp_path: Path) -> None:
    with _cli_server(tmp_path, PID_APP, cli_args=("--run-timeout", "0")) as (_proc, url, ready):
        assert ready
        ws_url = url.replace("http://", "ws://") + "/ws"
        with connect(ws_url) as a, connect(ws_url) as b:
            ea, _ = _recv_run(a)
            eb, _ = _recv_run(b)
            assert ea[0]["props"]["body"] == eb[0]["props"]["body"]


# ---------------------------------------------------------------------------
# EN / FR configuration guide & Rust/Python allowlist parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel_path", ["docs/CONFIGURATION.md", "docs/fr/CONFIGURATION.md"])
def test_configuration_guides_document_every_known_env_var(rel_path: str) -> None:
    text = (ROOT / rel_path).read_text(encoding="utf-8")
    missing = sorted(var for var in KNOWN_ENV_VARS if f"`{var}`" not in text)
    assert missing == [], f"{rel_path} is missing known variables: {missing}"


def test_python_and_rust_known_env_var_lists_stay_in_sync() -> None:
    import re

    main_rs = (ROOT / "server/src/main.rs").read_text(encoding="utf-8")
    match = re.search(r"const KNOWN_PALIER_ENV_VARS:\s*&\[&str\]\s*=\s*&\[(.*?)\];", main_rs, re.DOTALL)
    assert match is not None, "KNOWN_PALIER_ENV_VARS missing in server/src/main.rs"
    rust_vars = frozenset(re.findall(r'"(PALIER_[A-Z0-9_]+)"', match.group(1)))
    assert rust_vars == KNOWN_ENV_VARS


def test_cli_run_rejects_conflict_before_pep723_uv_delegation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "pep.py"
    script.write_text('# /// script\n# dependencies = ["polars"]\n# ///\nimport palier as p\np.text("ok")\n', encoding="utf-8")
    called: list[object] = []
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/" + name)
    monkeypatch.setattr(cli, "_run_managed", lambda cmd, env: called.append(cmd) or 0)
    for key in list(os.environ):
        if key.startswith("PALIER_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PALIER_ISOLATE_SESSIONS", "0")
    with pytest.raises(SystemExit) as result:
        cli.main(["run", "--run-timeout", "5", str(script)])
    assert result.value.code == cli.EXIT_USAGE
    assert called == []
    assert "conflicting configuration" in capsys.readouterr().err
