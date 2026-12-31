"""Docker healthcheck contract: follows PALIER_BASE_PATH and configured port on real palier-server."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from palier.cli import SERVER as SERVER_NAME

from tools.native import docker_healthcheck as hc

ROOT = Path(__file__).resolve().parents[1]


def _server_binary() -> Path | None:
    env_bin = os.environ.get("PALIER_SERVER")
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    built = ROOT / "server" / "target" / "release" / SERVER_NAME
    if built.is_file() and os.access(built, os.X_OK):
        return built
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ""),
        ("/", ""),
        ("/reports", "/reports"),
        ("/reports/", "/reports"),
        ("/org/reports_1/", "/org/reports_1"),
    ],
)
def test_normalize_base_path_matches_server_rules(raw: str, expected: str):
    assert hc.normalize_base_path(raw) == expected


@pytest.mark.parametrize("bad", ["reports", "/a//b", "/bad space", "/a?x=1", "/a#frag"])
def test_normalize_base_path_rejects_invalid_prefixes(bad: str):
    with pytest.raises(ValueError, match="PALIER_BASE_PATH"):
        hc.normalize_base_path(bad)


def test_build_ready_url_prefers_cmdline_then_env_then_defaults():
    assert hc.build_ready_url(env={"PORT": "9010"}, cmdline=["palier", "run", "app.py"]) == "http://127.0.0.1:8600/ready"
    assert hc.build_ready_url(env={}) == "http://127.0.0.1:8600/ready"
    assert hc.build_ready_url(env={"PORT": "9010", "PALIER_BASE_PATH": "/reports/"}) == "http://127.0.0.1:9010/reports/ready"
    assert (
        hc.build_ready_url(
            env={"PORT": "9010", "PALIER_BASE_PATH": "/reports/"},
            cmdline=["palier", "run", "--host", "0.0.0.0", "--port", "9020", "app.py"],
        )
        == "http://127.0.0.1:9020/reports/ready"
    )
    assert (
        hc.build_ready_url(
            env={"PALIER_BASE_PATH": "/bi"},
            cmdline=["/usr/local/bin/palier-server", "::", "9030", "python", "app.py"],
        )
        == "http://[::1]:9030/bi/ready"
    )


def test_dockerfile_uses_dynamic_healthcheck_and_entrypoint():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "http://127.0.0.1:8600/ready" not in text
    assert "COPY tools/native/docker_healthcheck.py /usr/local/bin/palier-healthcheck" in text
    assert 'CMD ["python", "/usr/local/bin/palier-healthcheck"]' in text
    assert "palier-entrypoint" in text
    assert "server/Cargo.lock" in text


@pytest.mark.parametrize("base_path", ["", "/reports/"])
def test_healthcheck_probe_on_real_server_with_and_without_prefix(tmp_path: Path, base_path: str):
    binary = _server_binary()
    if binary is None:
        pytest.skip("palier-server binary unavailable")

    app_file = tmp_path / "app.py"
    app_file.write_text(
        'import palier as p\np.title("Probe")\np.metric("Broken", p.derived(lambda: 1 / 0))\n',
        encoding="utf-8",
    )
    port = _free_port()
    srv_env = os.environ.copy()
    srv_env["PYTHONPATH"] = str(ROOT / "python")
    if base_path:
        srv_env["PALIER_BASE_PATH"] = base_path
    else:
        srv_env.pop("PALIER_BASE_PATH", None)

    proc = subprocess.Popen(
        [str(binary), "127.0.0.1", str(port), sys.executable, str(app_file)],
        env=srv_env,
        cwd=tmp_path,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        expected_url = hc.build_ready_url(env={"PORT": str(port), "PALIER_BASE_PATH": base_path})
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            ok, status, _ = hc.check_ready(expected_url, timeout=1.0)
            if ok and status == 200:
                break
            time.sleep(0.1)
        else:
            pytest.fail(f"Server did not become ready at {expected_url}")

        # Verify CLI probe via simulated PID 1 /proc/1/cmdline (without relying on PORT env).
        fake_cmdline = tmp_path / "cmdline"
        fake_cmdline.write_bytes(b"\x00".join([b"palier", b"run", b"--host", b"0.0.0.0", b"--port", str(port).encode(), b"app.py"]))
        probe_env = {k: v for k, v in os.environ.items() if k not in ("PORT", "HOST", "PALIER_BASE_PATH")}
        if base_path:
            probe_env["PALIER_BASE_PATH"] = base_path
        res = subprocess.run(
            [sys.executable, str(ROOT / "tools/native/docker_healthcheck.py"), "--proc-cmdline", str(fake_cmdline)],
            env=probe_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr

        # With a prefix configured, unprefixed /ready must return 404 and fail the probe.
        if base_path:
            ok_root, status_root, _ = hc.check_ready(f"http://127.0.0.1:{port}/ready", timeout=1.0)
            assert not ok_root and status_root == 404
            wrong = subprocess.run(
                [sys.executable, str(ROOT / "tools/native/docker_healthcheck.py"), "--port", str(port), "--base-path", ""],
                env=probe_env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert wrong.returncode == 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
