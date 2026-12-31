"""Atomic HTML export tests (PAL-041): preserve previous reports, links, permissions and B1."""

from __future__ import annotations

import errno
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Self

import palier.export as export_mod
import pytest
from palier.cli import EXIT_OK, EXIT_USAGE
from palier.export import ExportScriptError, export_script_to_html
from test_export_paths import _run_cli, _write_probe

_PREVIOUS = "PREVIOUS VALID REPORT"

_PURE_SCRIPT = """\
import palier as p

n = p.slider("N", 1, 100, 4, key="n")
p.metric("Price", p.derived(lambda: n() * 25))
"""


def _write_pure_script(script: Path) -> None:
    script.write_text(_PURE_SCRIPT, encoding="utf-8")


def _subprocess_env() -> dict[str, str]:
    src = str(Path(__file__).resolve().parents[1] / "python")
    existing = os.environ.get("PYTHONPATH")
    return {**os.environ, "PYTHONPATH": f"{src}{os.pathsep}{existing}" if existing else src}


def _run_with_fsize_limit(script: Path, target: Path, limit: int) -> subprocess.CompletedProcess[str]:
    resource = pytest.importorskip("resource")
    if not hasattr(resource, "RLIMIT_FSIZE"):
        pytest.skip("RLIMIT_FSIZE unavailable on this platform")

    def _apply_limit() -> None:
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))

    return subprocess.run(
        [sys.executable, "-m", "palier", "export", "html", str(script), "-o", str(target), "--strict"],
        cwd=script.parent,
        env=_subprocess_env(),
        preexec_fn=_apply_limit,
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )


@pytest.mark.parametrize("stage", ["write_after_16", "close", "interrupt", "replace"])
def test_injected_write_close_interrupt_and_replace_failures_preserve_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    """Cross-platform fault injection across write, close, interruption and atomic replace."""
    script = tmp_path / "app.py"
    _write_pure_script(script)
    report = tmp_path / "report.html"
    report.write_text(_PREVIOUS, encoding="utf-8")

    triggered = False
    real_fdopen = os.fdopen

    class _FaultyHandle:
        def __init__(self, raw: Any) -> None:
            self._raw = raw

        def __enter__(self) -> Self:
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            self.close()

        def write(self, data: str) -> int:
            nonlocal triggered
            if stage in ("write_after_16", "interrupt"):
                self._raw.write(data[:16])
                self._raw.flush()
                triggered = True
                if stage == "write_after_16":
                    raise OSError(errno.ENOSPC, "simulated full disk")
                raise KeyboardInterrupt("simulated interrupt")
            return int(self._raw.write(data))

        def flush(self) -> None:
            self._raw.flush()

        def close(self) -> None:
            nonlocal triggered
            try:
                self._raw.close()
            finally:
                if stage == "close":
                    triggered = True
                    raise OSError(errno.EIO, "simulated close failure")

    if stage in ("write_after_16", "close", "interrupt"):
        monkeypatch.setattr(export_mod.os, "fdopen", lambda *args, **kwargs: _FaultyHandle(real_fdopen(*args, **kwargs)))
    else:

        def _failing_replace(src: Any, dst: Any) -> None:
            nonlocal triggered
            triggered = True
            raise PermissionError(errno.EACCES, "simulated destination lock")

        monkeypatch.setattr(export_mod.os, "replace", _failing_replace)

    expected_exc: type[BaseException] = KeyboardInterrupt if stage == "interrupt" else OSError
    with pytest.raises(expected_exc):
        export_script_to_html(script, report, strict=True)

    assert triggered
    assert report.read_text(encoding="utf-8") == _PREVIOUS
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["app.py", "report.html"]


@pytest.mark.parametrize("limit", [4096, 0])
def test_write_size_limit_preserves_previous_report_without_temp_leak(tmp_path: Path, limit: int) -> None:
    script = tmp_path / "app.py"
    _write_pure_script(script)
    report = tmp_path / "report.html"
    report.write_text(_PREVIOUS, encoding="utf-8")

    result = _run_with_fsize_limit(script, report, limit)

    assert result.returncode != EXIT_OK
    assert report.read_text(encoding="utf-8") == _PREVIOUS
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["app.py", "report.html"]


@pytest.mark.parametrize("target_kind", ["symlink", "hardlink"])
def test_write_failure_through_link_preserves_existing_report(tmp_path: Path, target_kind: str) -> None:
    script = tmp_path / "app.py"
    _write_pure_script(script)

    if target_kind == "symlink":
        target_dir = tmp_path / "published"
        target_dir.mkdir()
        real_report = target_dir / "report.html"
        real_report.write_text(_PREVIOUS, encoding="utf-8")
        link_report = tmp_path / "latest.html"
        try:
            link_report.symlink_to(real_report)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")

        res = _run_with_fsize_limit(script, link_report, 4096)
        assert res.returncode != EXIT_OK
        assert link_report.is_symlink()
        assert real_report.read_text(encoding="utf-8") == _PREVIOUS
        assert [entry.name for entry in target_dir.iterdir()] == ["report.html"]
        return

    hard_a = tmp_path / "hard_a.html"
    hard_b = tmp_path / "hard_b.html"
    hard_a.write_text(_PREVIOUS, encoding="utf-8")
    try:
        os.link(hard_a, hard_b)
    except OSError as exc:
        pytest.skip(f"hard links unavailable: {exc}")

    res = _run_with_fsize_limit(script, hard_a, 4096)
    assert res.returncode != EXIT_OK
    assert hard_a.read_text(encoding="utf-8") == _PREVIOUS
    assert hard_b.read_text(encoding="utf-8") == _PREVIOUS
    assert [entry.name for entry in tmp_path.iterdir() if entry.name.startswith(".")] == []


def test_generation_error_and_b1_collision_preserve_existing_files_and_leave_no_temp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    report = tmp_path / "report.html"
    report.write_text(_PREVIOUS, encoding="utf-8")

    # Opposing control: script error before writing leaves previous report intact.
    broken = tmp_path / "broken.py"
    broken.write_text("import palier as p\nraise RuntimeError('render boom')\n", encoding="utf-8")
    with pytest.raises(ExportScriptError, match="render boom"):
        export_script_to_html(broken, report, strict=True)
    assert report.read_text(encoding="utf-8") == _PREVIOUS
    assert [entry.name for entry in tmp_path.iterdir() if entry.name.startswith(".")] == []

    # B1 rule preserved: colliding output fails before mount without touching source.
    script = tmp_path / "app.py"
    marker = tmp_path / "mounted.txt"
    original = _write_probe(script, marker)
    code, _, err = _run_cli(["export", "html", "app.py", "-o", "./app.py", "--strict"], capsys)
    assert code == EXIT_USAGE
    assert "input script" in err
    assert script.read_text(encoding="utf-8") == original
    assert not marker.exists()
    assert [entry.name for entry in tmp_path.iterdir() if entry.name.startswith(".")] == []


def test_permissions_links_relative_paths_and_incremental_export(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "app.py"
    _write_probe(script, tmp_path / "mounted.txt")

    # Existing regular file permissions (0o640) survive replacement (never 0o600).
    report = tmp_path / "report.html"
    report.write_text(_PREVIOUS, encoding="utf-8")
    if os.name == "posix":
        group = report.stat().st_gid
        other = next((gid for gid in os.getgroups() if gid != group), None)
        if other is not None:
            try:
                os.chown(report, -1, other)
            except PermissionError:
                pass  # Some filesystems disallow even a supplementary group.
        original = report.stat()
        report.chmod(0o640)
    export_script_to_html(script, report, query={"n": ["4"]}, strict=True)
    assert 'class="metric-value">100</div>' in report.read_text(encoding="utf-8")
    if os.name == "posix":
        assert stat.S_IMODE(report.stat().st_mode) == 0o640
        assert (report.stat().st_uid, report.stat().st_gid) == (original.st_uid, original.st_gid)

    # Incremental second export refreshes cleanly with no leftover temp files.
    export_script_to_html(script, report, query={"n": ["7"]}, strict=True)
    assert 'class="metric-value">175</div>' in report.read_text(encoding="utf-8")
    assert [entry.name for entry in tmp_path.iterdir() if entry.name.startswith(".")] == []

    # Relative output path stays anchored even if the script calls os.chdir().
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    chdir_script = tmp_path / "chdir_app.py"
    chdir_script.write_text(
        f"import os\nimport palier as p\nos.chdir({str(other_dir)!r})\np.metric('V', 42)\n",
        encoding="utf-8",
    )
    try:
        export_script_to_html(Path("chdir_app.py"), Path("rel_out.html"), strict=True)
    finally:
        os.chdir(tmp_path)
    assert 'class="metric-value">42</div>' in (tmp_path / "rel_out.html").read_text(encoding="utf-8")
    assert not (other_dir / "rel_out.html").exists()

    if os.name == "posix":
        # Newly created file obeys process umask (not restricted to 0o600).
        fresh = tmp_path / "fresh.html"
        probe = tmp_path / "umask_probe"
        probe.write_text("", encoding="utf-8")
        expected_mode = stat.S_IMODE(probe.stat().st_mode)
        probe.unlink()
        export_script_to_html(script, fresh, strict=True)
        assert stat.S_IMODE(fresh.stat().st_mode) == expected_mode

        if os.geteuid() != 0:
            # Read-only target in a writable directory is refused without overwriting.
            readonly = tmp_path / "readonly.html"
            readonly.write_text(_PREVIOUS, encoding="utf-8")
            readonly.chmod(0o444)
            try:
                with pytest.raises(PermissionError):
                    export_script_to_html(script, readonly, strict=True)
                assert readonly.read_text(encoding="utf-8") == _PREVIOUS
            finally:
                readonly.chmod(0o644)

            # Writable file inside read-only directory refuses rather than falling back non-atomically.
            ro_dir = tmp_path / "ro_dir"
            ro_dir.mkdir()
            locked_report = ro_dir / "report.html"
            locked_report.write_text(_PREVIOUS, encoding="utf-8")
            ro_dir.chmod(0o555)
            try:
                with pytest.raises(PermissionError):
                    export_script_to_html(script, locked_report, strict=True)
                assert locked_report.read_text(encoding="utf-8") == _PREVIOUS
            finally:
                ro_dir.chmod(0o755)

        # Non-regular destination (/dev/null) remains writable.
        export_script_to_html(script, Path("/dev/null"), strict=True)

    dir_target = tmp_path / "existing_dir"
    dir_target.mkdir()
    with pytest.raises(IsADirectoryError):
        export_script_to_html(script, dir_target, strict=True)

    # Relative symlink to a distinct HTML file across directories stays a symlink and updates its target.
    sub = tmp_path / "out"
    sub.mkdir()
    real_target = sub / "target.html"
    real_target.write_text(_PREVIOUS, encoding="utf-8")
    sym = tmp_path / "latest.html"
    try:
        sym.symlink_to(Path("out") / "target.html")
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    code, _, err = _run_cli(["export", "html", "app.py", "-o", str(sym), "--param", "n=5", "--strict"], capsys)
    assert code == EXIT_OK, err
    assert sym.is_symlink()
    assert 'class="metric-value">125</div>' in real_target.read_text(encoding="utf-8")
    assert [entry.name for entry in sub.iterdir()] == ["target.html"]


def test_concurrent_exports_produce_complete_html_without_temp_leaks(tmp_path: Path) -> None:
    script = tmp_path / "app.py"
    _write_probe(script, tmp_path / "mounted.txt")
    report = tmp_path / "shared.html"
    report.write_text(_PREVIOUS, encoding="utf-8")

    def run_export(n_val: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "palier",
                "export",
                "html",
                str(script),
                "-o",
                str(report),
                "--param",
                f"n={n_val}",
                "--strict",
            ],
            cwd=tmp_path,
            env=_subprocess_env(),
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run_export, ["3", "9"]))

    for res in results:
        assert res.returncode == EXIT_OK, res.stderr
    final = report.read_text(encoding="utf-8")
    assert final.startswith("<!doctype html>")
    assert final.rstrip().endswith("</html>")
    assert ('class="metric-value">75</div>' in final) ^ ('class="metric-value">225</div>' in final)
    assert [entry.name for entry in tmp_path.iterdir() if entry.name.startswith(".")] == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
@pytest.mark.parametrize(("mode", "other_owner", "allowed"), [
    (0o600, False, True), (0o644, False, True),
    (0o660, False, False), (0o604, False, False), (0o600, True, False),
])
def test_export_when_ownership_cannot_be_restored(tmp_path, monkeypatch, capsys, mode, other_owner, allowed):
    script, report = tmp_path / "app.py", tmp_path / "report.html"
    _write_pure_script(script)
    report.write_text(_PREVIOUS)
    report.chmod(mode)
    real_stat = os.stat
    descriptors = []

    def foreign(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if path == report:
            values = list(result)
            values[stat.ST_GID] += 1
            values[stat.ST_UID] += int(other_owner)
            return os.stat_result(values)
        return result

    def denied(fd, uid, gid):
        descriptors.append(fd)
        raise PermissionError(errno.EPERM, "ownership denied")

    monkeypatch.setattr(os, "stat", foreign)
    monkeypatch.setattr(os, "fchown", denied)
    code, _, error = _run_cli(["export", "html", str(script), "-o", str(report), "--strict"], capsys)
    if allowed:
        assert code == EXIT_OK and "metric-value" in report.read_text()
    else:
        assert code == 3 and report.read_text() == _PREVIOUS
        assert report.name in error and "owner or group" in error and "chgrp" in error
    assert stat.S_IMODE(real_stat(report).st_mode) == mode
    assert not list(tmp_path.glob(".palier-export-*"))
    [fd] = descriptors
    with pytest.raises(OSError) as closed:
        os.fstat(fd)
    assert closed.value.errno == errno.EBADF
