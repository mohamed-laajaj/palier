"""Owned temporary-directory lifecycle across clean stop, child SIGKILL, and sibling isolation."""

from __future__ import annotations

import os
import signal
import socket
import stat
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from test_server_boundaries import SERVER

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX permissions, symlinks, and SIGKILL")

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools/operations/instance_tmp.py"
requires_server = pytest.mark.skipif(not SERVER.is_file(), reason="build palier-server first")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_ready(port: int, proc: subprocess.Popen[str], timeout: float = 12.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            err = proc.stderr.read() if proc.stderr else ""
            pytest.fail(f"process exited early rc={proc.returncode}: {err[-400:]}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/ready", timeout=0.5) as resp:
                if resp.status == 200:
                    return
        except OSError:
            time.sleep(0.05)
    pytest.fail(f"server on port {port} did not become ready")


def _stop_clean(proc: subprocess.Popen[str]) -> int:
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=8.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)
    return int(proc.returncode or 0)


def _upload_dirs(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("palier-uploads-*") if p.is_dir())


def _base_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PALIER_")}
    env.update(
        PYTHONPATH=str(ROOT / "python"),
        PALIER_SERVER=str(SERVER),
        PALIER_WORKERS="1",
        PALIER_AUTH_MODE="none",
        PALIER_WATCH="0",
        PYTHONDONTWRITEBYTECODE="1",
    )
    return env


def test_instance_tmp_rejects_missing_symlink_or_unsafe_args(tmp_path):
    real_dir = tmp_path / "real"
    real_dir.mkdir(mode=0o700)
    witness = real_dir / "keep.txt"
    witness.write_text("intact", encoding="utf-8")

    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)
    regular_file = tmp_path / "file.txt"
    regular_file.write_text("not-a-dir", encoding="utf-8")

    for args in (
        ["--parent", str(tmp_path / "missing"), "--", sys.executable, "-c", "pass"],
        ["--parent", str(link_dir), "--", sys.executable, "-c", "pass"],
        ["--parent", str(regular_file), "--", sys.executable, "-c", "pass"],
        ["--parent", str(real_dir), "--prefix", "../escape", "--", sys.executable, "-c", "pass"],
        ["--parent", str(real_dir), "--prefix", "bad/slash", "--", sys.executable, "-c", "pass"],
        ["--parent", str(real_dir)],
    ):
        done = subprocess.run([sys.executable, str(TOOL), *args], check=False, capture_output=True, text=True)
        assert done.returncode == 2, (args, done.stdout, done.stderr)

    assert witness.read_text(encoding="utf-8") == "intact"
    assert [p.name for p in real_dir.iterdir()] == ["keep.txt"]


def test_owned_temp_root_ignores_symlink_swap_and_preserves_siblings(tmp_path):
    sys.path.insert(0, str(TOOL.parent))
    try:
        from instance_tmp import owned_temp_root
    finally:
        sys.path.pop(0)

    parent = tmp_path / "parent"
    parent.mkdir(mode=0o700)
    sibling = parent / "palier-uploads-sibling"
    sibling.mkdir(mode=0o700)
    (sibling / "keep.txt").write_text("sibling", encoding="utf-8")
    decoy = tmp_path / "decoy"
    decoy.mkdir(mode=0o700)
    (decoy / "secret.txt").write_text("do-not-delete", encoding="utf-8")

    # Swap owned path with a symlink to decoy before context exit: cleanup must refuse to follow it.
    with owned_temp_root(parent, prefix="inst-") as owned:
        assert stat.S_IMODE(os.lstat(owned).st_mode) == 0o700
        swapped_path = owned
        owned.rmdir()
        swapped_path.symlink_to(decoy)

    assert swapped_path.is_symlink()
    assert (decoy / "secret.txt").read_text(encoding="utf-8") == "do-not-delete"
    assert (sibling / "keep.txt").read_text(encoding="utf-8") == "sibling"


@requires_server
@pytest.mark.parametrize("shared_parent", [False, True], ids=["separate-parents", "shared-parent"])
def test_two_instances_sigkill_and_clean_stop_only_remove_owned_temp_root(tmp_path, shared_parent):
    app = tmp_path / "app.py"
    app.write_text("import palier as p\np.text('upload-lifecycle')\n", encoding="utf-8")
    parent_a = tmp_path / "parent_a"
    parent_a.mkdir(mode=0o700)
    parent_b = parent_a if shared_parent else (tmp_path / "parent_b")
    parent_b.mkdir(mode=0o700, exist_ok=True)

    witness_a = parent_a / "witness_a.txt"
    witness_a.write_text("keep-a", encoding="utf-8")
    unrelated = parent_a / "palier-uploads-thirdparty"
    unrelated.mkdir(mode=0o700)
    (unrelated / "keep.txt").write_text("third-party", encoding="utf-8")
    witness_b = parent_b / "witness_b.txt"
    witness_b.write_text("keep-b", encoding="utf-8")

    env = _base_env()
    port_a, port_b = _free_port(), _free_port()
    sup_a = subprocess.Popen(
        [
            sys.executable, str(TOOL), "--parent", str(parent_a), "--prefix", "inst-a-", "--",
            str(SERVER), "127.0.0.1", str(port_a), sys.executable, str(app),
        ],
        cwd=str(tmp_path),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    sup_b = subprocess.Popen(
        [
            sys.executable, str(TOOL), "--parent", str(parent_b), "--prefix", "inst-b-", "--",
            str(SERVER), "127.0.0.1", str(port_b), sys.executable, str(app),
        ],
        cwd=str(tmp_path),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_ready(port_a, sup_a)
        _wait_ready(port_b, sup_b)

        owned_a = next(parent_a.glob("inst-a-*"))
        owned_b = next(parent_b.glob("inst-b-*"))
        assert stat.S_IMODE(os.lstat(owned_a).st_mode) == 0o700
        assert stat.S_IMODE(os.lstat(owned_b).st_mode) == 0o700
        up_a = _upload_dirs(owned_a)[0]
        up_b = _upload_dirs(owned_b)[0]
        assert stat.S_IMODE(os.lstat(up_a).st_mode) == 0o700
        assert stat.S_IMODE(os.lstat(up_b).st_mode) == 0o700

        # SIGKILL ONLY our test server child A; supervisor A must clean ONLY owned_a.
        pid_a = int(up_a.name.split("-")[2])
        os.kill(pid_a, signal.SIGKILL)
        rc_a = sup_a.wait(timeout=8.0)
        assert rc_a == 128 + int(signal.SIGKILL)
        assert not owned_a.exists()

        # Instance B keeps serving with its own upload directory untouched.
        with urllib.request.urlopen(f"http://127.0.0.1:{port_b}/ready", timeout=2.0) as resp:
            assert resp.status == 200
        assert owned_b.is_dir() and up_b.is_dir()
        assert witness_a.read_text(encoding="utf-8") == "keep-a"
        assert (unrelated / "keep.txt").read_text(encoding="utf-8") == "third-party"
        assert witness_b.read_text(encoding="utf-8") == "keep-b"

        # Clean SIGTERM on supervisor B removes owned_b cleanly and leaves all witnesses intact.
        assert _stop_clean(sup_b) == 0
        assert not owned_b.exists()
        assert witness_a.read_text(encoding="utf-8") == "keep-a"
        assert (unrelated / "keep.txt").read_text(encoding="utf-8") == "third-party"
        assert witness_b.read_text(encoding="utf-8") == "keep-b"
    finally:
        for proc in (sup_a, sup_b):
            if proc.poll() is None:
                proc.kill()
                proc.wait()


@requires_server
@pytest.mark.skipif(os.name != "posix", reason="SIGKILL requires POSIX")
def test_cli_alone_cleans_only_its_own_uploads_after_server_kill(tmp_path):
    app = tmp_path / "app.py"
    app.write_text("import palier as p\np.text('ready')\n", encoding="utf-8")
    parent = tmp_path / "tmp"
    parent.mkdir()
    sibling = parent / "palier-instance-other"
    sibling.mkdir()
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "palier", "run", "--no-uv", "--port", str(port), str(app)],
        env={**_base_env(), "TMPDIR": str(parent)}, cwd=tmp_path, text=True,
    )
    try:
        _wait_ready(port, proc)
        (uploads,) = _upload_dirs(parent)
        assert uploads.parent.parent == parent
        (uploads / "partial.upload").write_bytes(b"data")
        os.kill(int(uploads.name.split("-")[2]), signal.SIGKILL)
        assert proc.wait(timeout=10) != 0
        assert not uploads.parent.exists() and sibling.exists()
    finally:
        _stop_clean(proc)


@requires_server
def test_palier_run_under_instance_tmp_cleans_up_on_sigterm_and_child_sigkill(tmp_path):
    app = tmp_path / "app.py"
    app.write_text("import palier as p\np.text('cli-compat')\n", encoding="utf-8")
    parent = tmp_path / "parent"
    parent.mkdir(mode=0o700)
    witness = parent / "witness.txt"
    witness.write_text("keep-cli", encoding="utf-8")
    env = _base_env()

    # 1. Normal SIGTERM through instance_tmp -> palier run -> palier-server.
    port1 = _free_port()
    sup1 = subprocess.Popen(
        [
            sys.executable, str(TOOL), "--parent", str(parent), "--prefix", "cli-norm-", "--",
            sys.executable, "-m", "palier", "run", "--no-uv", "--port", str(port1), str(app),
        ],
        cwd=str(tmp_path),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_ready(port1, sup1)
        owned1 = next(parent.glob("cli-norm-*"))
        assert _upload_dirs(owned1)
        assert _stop_clean(sup1) == 0
        assert not owned1.exists()
        assert witness.read_text(encoding="utf-8") == "keep-cli"
    finally:
        if sup1.poll() is None:
            sup1.kill()
            sup1.wait()

    # 2. SIGKILL of palier-server child under palier run -> owned root cleaned cleanly.
    port2 = _free_port()
    sup2 = subprocess.Popen(
        [
            sys.executable, str(TOOL), "--parent", str(parent), "--prefix", "cli-kill-", "--",
            sys.executable, "-m", "palier", "run", "--no-uv", "--port", str(port2), str(app),
        ],
        cwd=str(tmp_path),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_ready(port2, sup2)
        owned2 = next(parent.glob("cli-kill-*"))
        up2 = _upload_dirs(owned2)[0]
        pid2 = int(up2.name.split("-")[2])
        os.kill(pid2, signal.SIGKILL)
        rc2 = sup2.wait(timeout=8.0)
        assert rc2 != 0
        assert not owned2.exists()
        assert witness.read_text(encoding="utf-8") == "keep-cli"
    finally:
        if sup2.poll() is None:
            sup2.kill()
            sup2.wait()
