"""Run one Palier instance with its own fresh, explicitly owned temporary root.

Why this exists:
    When `palier-server` stops cleanly (`SIGTERM`), it deletes its `palier-uploads-*`
    folder. After a `SIGKILL` (or OOM-kill), `Drop` cannot run. Scanning a shared
    `TMPDIR` or probing PIDs at startup is unsafe across concurrent instances or
    containers sharing a volume.

What this tool guarantees:
    - Creates one brand-new `0700` directory directly under `--parent` (`TMPDIR`,
      `TMP`, and `TEMP` for the child process).
    - Never scans `--parent`, never guesses PIDs, never touches sibling instances
      or third-party files, and refuses symlink or missing `--parent`.
    - After the child exits (cleanly or via `SIGKILL`), removes ONLY the exact
      directory it created, verified by `(st_dev, st_ino)` and non-symlink `lstat`.

Limits:
    - If this wrapper itself is killed by `SIGKILL` or host power loss, its exit
      handler cannot run; use a service manager (`PrivateTmp=yes`, container
      ephemeral storage) for kernel-enforced teardown.
    - When wrapping `palier run`, killing `palier run` itself with `SIGKILL`
      leaves `palier-server` detached in its own session (use `SIGTERM` or a
      cgroup-aware supervisor such as systemd `KillMode=control-group`).
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

EXIT_USAGE = 2
_PREFIX_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _validate_parent(parent: Path) -> Path:
    try:
        info = os.lstat(parent)
    except OSError as err:
        raise ValueError(f"--parent is not accessible: {err.strerror or err}") from err
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("--parent must be a real directory, not a symlink.")
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("--parent must be an existing directory.")
    if not os.access(parent, os.W_OK | os.X_OK):
        raise ValueError("--parent must be writable and searchable.")
    return parent.resolve(strict=True)


def _validate_prefix(prefix: str) -> str:
    if not prefix or prefix in (".", "..") or not _PREFIX_RE.fullmatch(prefix):
        raise ValueError("--prefix must contain only letters, digits, '.', '_' or '-'.")
    return prefix


def _safe_rmtree(path: Path, expected_dev: int, expected_ino: int, expected_uid: int | None) -> bool:
    """Remove `path` only if `lstat` still matches the exact directory created by us."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return True
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return False
    if info.st_dev != expected_dev or info.st_ino != expected_ino:
        return False
    if expected_uid is not None and info.st_uid != expected_uid:
        return False

    # Do not chmod arbitrary children on failure: a hard link may also
    # name a file outside this tree. Let the supervisor report the error.
    shutil.rmtree(path)
    return True


@contextmanager
def owned_temp_root(parent: Path, *, prefix: str = "palier-instance-") -> Iterator[Path]:
    """Create and exclusively own one fresh `0700` temporary root under `parent`."""
    parent_dir = _validate_parent(parent)
    clean_prefix = _validate_prefix(prefix)
    created = Path(tempfile.mkdtemp(prefix=clean_prefix, dir=str(parent_dir)))
    if os.name == "posix":
        os.chmod(created, 0o700)
    info = os.lstat(created)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("created temporary root is not a real directory.")
    expected_uid = os.getuid() if hasattr(os, "getuid") else None
    if expected_uid is not None and info.st_uid != expected_uid:
        raise ValueError("created temporary root is not owned by the current user.")
    dev, ino = info.st_dev, info.st_ino
    try:
        yield created
    finally:
        _safe_rmtree(created, dev, ino, expected_uid)


def run_supervised(
    parent: Path,
    command: list[str],
    *,
    prefix: str = "palier-instance-",
    env: dict[str, str] | None = None,
) -> int:
    """Run `command` with its own owned `TMPDIR`, removing only that directory on exit."""
    if not command:
        raise ValueError("a command is required after '--'.")
    with owned_temp_root(parent, prefix=prefix) as owned:
        child_env = dict(os.environ if env is None else env)
        owned_str = str(owned)
        child_env["TMPDIR"] = owned_str
        child_env["TMP"] = owned_str
        child_env["TEMP"] = owned_str

        proc = subprocess.Popen(command, env=child_env)
        in_main = threading.current_thread() is threading.main_thread()
        prev_term = signal.getsignal(signal.SIGTERM) if in_main else None
        prev_int = signal.getsignal(signal.SIGINT) if in_main else None
        terminated = False

        def _forward(signum: int, _frame: object) -> None:
            nonlocal terminated
            if proc.poll() is not None:
                return
            terminated = True
            try:
                proc.send_signal(signum)
            except OSError:
                pass  # child already exited

        try:
            if in_main:
                signal.signal(signal.SIGTERM, _forward)
                signal.signal(signal.SIGINT, _forward)
            while True:
                try:
                    rc = proc.wait()
                    break
                except KeyboardInterrupt:
                    _forward(signal.SIGINT, None)
        finally:
            if in_main and prev_term is not None and prev_int is not None:
                signal.signal(signal.SIGTERM, prev_term)
                signal.signal(signal.SIGINT, prev_int)
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

        if terminated and rc in (0, -signal.SIGINT, -signal.SIGTERM):
            return 0
        if rc < 0:
            return 128 + (-rc)
        return rc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="instance_tmp.py",
        description="Run one Palier instance with a private, explicitly owned temporary root.",
    )
    parser.add_argument(
        "--parent",
        type=Path,
        required=True,
        help="existing, non-symlink directory under which this instance's private temp root is created",
    )
    parser.add_argument(
        "--prefix",
        default="palier-instance-",
        help="safe prefix for the owned temp directory (default: palier-instance-)",
    )
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="command to run (precede with '--')",
    )
    args = parser.parse_args(argv)
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("instance_tmp.py: missing command after '--'.", file=sys.stderr)
        return EXIT_USAGE
    try:
        return run_supervised(args.parent, command, prefix=args.prefix)
    except ValueError as err:
        print(f"instance_tmp.py: {err}", file=sys.stderr)
        return EXIT_USAGE
    except OSError as err:
        print(f"instance_tmp.py: instance or cleanup failed: {err.strerror or err}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
