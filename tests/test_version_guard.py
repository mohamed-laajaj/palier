"""Verify the version-bump guard rejects accidental bumps outside release branches."""

from __future__ import annotations

import subprocess
from pathlib import Path

from tools.check_version_bump import check_version_bump, main

ROOT = Path(__file__).resolve().parents[1]


def _write_version_files(repo: Path, version: str, *, cargo: str | None = None, module: str | None = None) -> None:
    (repo / "pyproject.toml").write_text(f'[project]\nname = "palier"\nversion = "{version}"\n', encoding="utf-8")
    (repo / "server").mkdir(parents=True, exist_ok=True)
    (repo / "server/Cargo.toml").write_text(
        f'[package]\nname = "palier-server"\nversion = "{cargo or version}"\n',
        encoding="utf-8",
    )
    (repo / "python/palier").mkdir(parents=True, exist_ok=True)
    (repo / "python/palier/_version.py").write_text(
        f'__version__ = "{module or version}"\n',
        encoding="utf-8",
    )


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _init_repo(tmp_path: Path, version: str = "1.3.0") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    _write_version_files(repo, version)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def test_current_repo_versions_aligned():
    ok, message = check_version_bump(ROOT)
    assert ok, message
    assert "Version aligned:" in message


def test_mismatch_across_version_files_fails(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _write_version_files(repo, "1.3.0", cargo="1.3.1")
    ok, message = check_version_bump(repo, base="main", head_ref="release/1.3.1")
    assert not ok
    assert "Version mismatch" in message


def test_feature_branch_without_version_change_passes(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-b", "feat/csv-docs")
    (repo / "README.md").write_text("# Palier\n", encoding="utf-8")
    ok, message = check_version_bump(repo, base="main")
    assert ok, message
    assert "Version unchanged" in message


def test_accidental_bump_on_feature_branch_fails(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-b", "feat/csv-docs")
    _write_version_files(repo, "1.3.1")
    ok, message = check_version_bump(repo, base="main")
    assert not ok
    assert "Unexpected version change (1.3.0 -> 1.3.1)" in message
    assert "feat/csv-docs" in message


def test_release_branch_allows_matching_version_bump(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-b", "release/1.3.1")
    _write_version_files(repo, "1.3.1")
    ok, message = check_version_bump(repo, base="main")
    assert ok, message
    assert "release/1.3.1" in message


def test_release_branch_rejects_mismatched_target_version(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-b", "release/1.3.1")
    _write_version_files(repo, "1.4.0")
    ok, message = check_version_bump(repo, base="main")
    assert not ok
    assert "targets version 1.3.1" in message and "1.4.0" in message


def test_cli_allow_flag_permits_aligned_bump(tmp_path: Path, capsys):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-b", "chore/prep")
    _write_version_files(repo, "1.3.1")
    assert main(["--repo", str(repo), "--base", "main"]) == 1
    assert "Unexpected version change" in capsys.readouterr().err
    assert main(["--repo", str(repo), "--base", "main", "--allow-version-bump"]) == 0
    assert "allowed explicitly" in capsys.readouterr().out


def test_ci_workflow_runs_version_guard():
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "python tools/check_version_bump.py" in ci
    assert "--base FETCH_HEAD --head-ref" in ci
