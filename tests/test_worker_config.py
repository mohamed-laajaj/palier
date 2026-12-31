"""Unit and worker-boundary tests for strict environment configuration (PAL-011, PAL-044)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from palier.isolation import Supervisor
from palier.knobs import (
    DEFAULT_CANCEL_GRACE_MS,
    DEFAULT_RESULT_MAX_BYTES,
    MAX_CANCEL_GRACE_MS,
    env_bool,
    env_int,
    resolve_isolation,
    unknown_palier_env_vars,
    validate_runtime_env,
    validate_worker_env,
)
from palier.ui.spool import Spool
from palier.worker import Pipe
from test_isolation import Client

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("token", ["1", "true", "TRUE", "yes", "on", "  On  "])
def test_env_bool_accepts_standard_truthy_tokens(token: str) -> None:
    assert env_bool("PALIER_WATCH", default=False, environ={"PALIER_WATCH": token}) is True


@pytest.mark.parametrize("token", ["0", "false", "FALSE", "no", "off", "  Off  "])
def test_env_bool_accepts_standard_falsy_tokens(token: str) -> None:
    assert env_bool("PALIER_WATCH", default=True, environ={"PALIER_WATCH": token}) is False


def test_env_bool_uses_default_when_unset_or_blank() -> None:
    assert env_bool("PALIER_WATCH", default=True, environ={}) is True
    assert env_bool("PALIER_WATCH", default=True, environ={"PALIER_WATCH": ""}) is True
    assert env_bool("PALIER_WATCH", default=True, environ={"PALIER_WATCH": "   "}) is True
    assert env_bool("PALIER_INSPECT", default=False, environ={"PALIER_INSPECT": ""}) is False


@pytest.mark.parametrize(
    ("name", "bad"),
    [
        ("PALIER_ISOLATE_SESSIONS", "enabled"),
        ("PALIER_ISOLATE_SESSIONS", "disabled"),
        ("PALIER_ISOLATE_SESSIONS", "beaucoup"),
        ("PALIER_ISOLATE_SESSIONS", "\x1ctrue"),
        ("PALIER_CANCEL_GRACE_MS", "\x1c3"),
        ("PALIER_ISOLATE_SESSIONS", "2"),
        ("PALIER_CANCEL_ON_DISCONNECT", "disabled"),
        ("PALIER_CANCEL_ON_DISCONNECT", "beaucoup"),
        ("PALIER_WORKER_CHECKPOINT", "disabled"),
        ("PALIER_WORKER_CHECKPOINT", "beaucoup"),
        ("PALIER_WATCH", "enabled"),
        ("PALIER_WATCH", "beaucoup"),
        ("PALIER_INSPECT", "enabled"),
        ("PALIER_CANCEL_GRACE_MS", "beaucoup"),
        ("PALIER_CANCEL_GRACE_MS", "-1"),
        ("PALIER_CANCEL_GRACE_MS", "1.5"),
        ("PALIER_CANCEL_GRACE_MS", str(MAX_CANCEL_GRACE_MS + 1)),
        ("PALIER_CANCEL_GRACE_MS", "1_000"),
        ("PALIER_RESULT_MAX_BYTES", "beaucoup"),
        ("PALIER_RESULT_MAX_BYTES", "-1"),
        ("PALIER_RESULT_MAX_BYTES", "0"),
        ("PALIER_RUN_TIMEOUT_S", "beaucoup"),
        ("PALIER_RUN_TIMEOUT_S", "-1"),
        ("PALIER_MAX_SESSIONS", "beaucoup"),
        ("PALIER_MAX_SESSIONS", "0"),
        ("PALIER_MAX_CONNECTIONS", "beaucoup"),
        ("PALIER_SESSION_TTL_S", "0"),
        ("PALIER_WS_PING_S", "beaucoup"),
        ("PALIER_SHUTDOWN_GRACE_S", "0"),
        ("PALIER_EXPORT_IDLE_MS", "0"),
        ("PALIER_WORKERS", "0"),
        ("PALIER_WORKERS", "33"),
        ("PALIER_RATE_LIMIT_RPS", "-1"),
        ("PALIER_RATE_LIMIT_RPS", "NaN"),
        ("PALIER_RATE_LIMIT_RPS", "10_000"),
        ("PALIER_RUN_TIMEOUT_S", str(2**64)),
        ("PALIER_RESULT_MAX_BYTES", str(2**64)),
        ("PALIER_AUTH_MODE", "oauth"),
        ("PALIER_JWT_REQUIRE_EXP", "enabled"),
    ],
)
def test_validate_runtime_env_rejects_every_invalid_setting(name: str, bad: str) -> None:
    with pytest.raises(ValueError, match=name):
        validate_runtime_env({name: bad})


def test_empty_values_use_defaults_in_runtime_and_spool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    isolated, unknown = validate_runtime_env(
        {
            "PALIER_WATCH": "",
            "PALIER_RESULT_MAX_BYTES": "",
            "PALIER_CANCEL_GRACE_MS": "   ",
            "PALIER_ISOLATE_SESSIONS": "",
            "PALIER_RUN_TIMEOUT_S": "",
            "PALIER_JWT_REQUIRE_EXP": "",
        }
    )
    assert isolated is False
    assert unknown == []
    assert env_int("PALIER_CANCEL_GRACE_MS", environ={"PALIER_CANCEL_GRACE_MS": ""}) == DEFAULT_CANCEL_GRACE_MS
    assert env_int("PALIER_CANCEL_GRACE_MS", environ={"PALIER_CANCEL_GRACE_MS": "+" + "0" * 5000 + "1"}) == 1

    monkeypatch.setenv("PALIER_RESULT_DIR", str(tmp_path))
    monkeypatch.setenv("PALIER_RESULT_MAX_BYTES", "")
    pool = Spool()
    with pool.writer(b"k") as sink:
        assert sink.limit == DEFAULT_RESULT_MAX_BYTES
        sink.write(b"ok")

    monkeypatch.setenv("PALIER_RESULT_MAX_BYTES", "beaucoup")
    with pytest.raises(ValueError, match="PALIER_RESULT_MAX_BYTES"), pool.writer(b"bad"):
        pass


def test_unknown_palier_vars_are_reported_by_name_only_without_leaking_values() -> None:
    secret_marker = "SYNTHETIC-SECRET-9941"
    env = {
        "PALIER_MAX_SESSION": "3",
        "PALIER_APP_PRIVATE_DSN": secret_marker,
        "PALIER_JWT_SECRET": secret_marker,
        "PALIER_MAX_SESSIONS": "100",
        "UNRELATED_VAR": secret_marker,
    }
    isolated, unknown = validate_runtime_env(env)
    assert isolated is False
    assert unknown == ["PALIER_APP_PRIVATE_DSN", "PALIER_MAX_SESSION"]
    assert unknown_palier_env_vars(env) == unknown
    assert secret_marker not in ",".join(unknown)


def test_sensitive_var_error_redacts_value() -> None:
    secret_marker = "SYNTHETIC-JWT-SECRET-7712"
    with pytest.raises(ValueError) as exc:
        env_bool("PALIER_JWT_SECRET", environ={"PALIER_JWT_SECRET": secret_marker})
    assert "PALIER_JWT_SECRET" in str(exc.value)
    assert secret_marker not in str(exc.value)


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, False),
        ({"PALIER_RUN_TIMEOUT_S": "0"}, False),
        ({"PALIER_RUN_TIMEOUT_S": "0", "PALIER_ISOLATE_SESSIONS": "0"}, False),
        ({"PALIER_RUN_TIMEOUT_S": "0", "PALIER_ISOLATE_SESSIONS": "1"}, True),
        ({"PALIER_RUN_TIMEOUT_S": "5"}, True),
        ({"PALIER_RUN_TIMEOUT_S": "5", "PALIER_ISOLATE_SESSIONS": ""}, True),
        ({"PALIER_RUN_TIMEOUT_S": "5", "PALIER_ISOLATE_SESSIONS": "1"}, True),
        ({"PALIER_RUN_TIMEOUT_S": "5", "PALIER_ISOLATED_CHILD": "1"}, True),
    ],
)
def test_resolve_isolation_truth_table(env: dict[str, str], expected: bool) -> None:
    assert resolve_isolation(env) is expected


@pytest.mark.parametrize("opt_out", ["0", "false", "no", "off"])
def test_resolve_isolation_rejects_positive_timeout_with_explicit_opt_out(opt_out: str) -> None:
    with pytest.raises(ValueError, match="conflicting configuration"):
        resolve_isolation({"PALIER_RUN_TIMEOUT_S": "5", "PALIER_ISOLATE_SESSIONS": opt_out})


def test_supervisor_rejects_invalid_cancel_grace_ms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PALIER_CANCEL_GRACE_MS", "beaucoup")
    with open(os.devnull, "wb") as sink, pytest.raises(ValueError, match="PALIER_CANCEL_GRACE_MS"):
        Supervisor(tmp_path / "app.py", Pipe(sink))


@pytest.mark.parametrize(
    ("extra_env", "expected_fragment"),
    [
        ({"PALIER_ISOLATE_SESSIONS": "enabled"}, "PALIER_ISOLATE_SESSIONS"),
        ({"PALIER_ISOLATED_CHILD": "1", "PALIER_ISOLATE_SESSIONS": "enabled"}, "PALIER_ISOLATE_SESSIONS"),
        ({"PALIER_ISOLATED_CHILD": "1", "PALIER_RUN_TIMEOUT_S": "1", "PALIER_ISOLATE_SESSIONS": "0"},
         "conflicting configuration"),
        ({"PALIER_WATCH": "enabled"}, "PALIER_WATCH"),
        ({"PALIER_CANCEL_GRACE_MS": "beaucoup"}, "PALIER_CANCEL_GRACE_MS"),
        ({"PALIER_RESULT_MAX_BYTES": "0"}, "PALIER_RESULT_MAX_BYTES"),
        ({"PALIER_RUN_TIMEOUT_S": "5", "PALIER_ISOLATE_SESSIONS": "0"}, "conflicting configuration"),
    ],
)
def test_standalone_worker_process_fails_fast_on_invalid_config(
    tmp_path: Path, extra_env: dict[str, str], expected_fragment: str
) -> None:
    app = tmp_path / "app.py"
    app.write_text('import palier as p\np.text("ok")\n', encoding="utf-8")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("PALIER_")
    }
    env.update(PYTHONPATH=str(ROOT / "python"), PALIER_WORKER_HELLO="1", **extra_env)
    res = subprocess.run(
        [sys.executable, "-B", "-m", "palier.worker", str(app)],
        cwd=tmp_path,
        env=env,
        input=b"",
        capture_output=True,
        timeout=8,
        check=False,
    )
    assert res.returncode == 2
    assert res.stdout == b""
    assert expected_fragment in res.stderr.decode("utf-8", errors="replace")


def test_inherited_child_marker_cannot_prevent_two_isolated_sessions(tmp_path: Path) -> None:
    app = tmp_path / "app.py"
    app.write_text(
        "import os, palier as p\n"
        'p.text(f"pid={os.getpid()}")\n'
        'p.text(f"child={os.environ.get(\'PALIER_ISOLATED_CHILD\')}")\n'
        'p.text(f"isolation={os.environ.get(\'PALIER_ISOLATE_SESSIONS\')}")\n'
        'p.text(f"timeout={os.environ.get(\'PALIER_RUN_TIMEOUT_S\')}")\n',
        encoding="utf-8",
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("PALIER_")
    }
    env.update(
        PYTHONPATH=str(ROOT / "python"),
        PALIER_WORKER_HELLO="0",
        PALIER_RUN_TIMEOUT_S="5",
        PALIER_ISOLATED_CHILD="1",
        PALIER_WATCH="0",
    )
    with subprocess.Popen(
        [sys.executable, "-B", "-m", "palier.worker", str(app)],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as proc:
        try:
            client = Client(proc)
            client.send("open", "s1")
            client.send("open", "s2")
            f1 = client.done("s1")
            f2 = client.done("s2")
            b1 = dict(m["props"]["body"].split("=", 1) for m in f1 if m.get("kind") == "text")
            b2 = dict(m["props"]["body"].split("=", 1) for m in f2 if m.get("kind") == "text")
            assert b1["pid"] != b2["pid"]
            assert b1["child"] == b2["child"] == "1"
            assert b1["timeout"] == b2["timeout"] == "5"
            # A fresh Palier launch must not inherit a fabricated opt-out.
            assert b1["isolation"] == b2["isolation"] == "None"
            assert validate_worker_env({"PALIER_RUN_TIMEOUT_S": "5", "PALIER_ISOLATED_CHILD": "1"}) is True
        finally:
            assert proc.stdin is not None
            proc.stdin.close()
            proc.wait(timeout=5)
    assert proc.returncode == 0
