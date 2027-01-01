"""Guard against accidental version bumps outside dedicated release branches."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION_FILES = (
    "pyproject.toml",
    "server/Cargo.toml",
    "python/palier/_version.py",
)
_PY_VERSION_RE = re.compile(r'^__version__\s*=\s*["\']([^"\']+)["\']\s*$', re.MULTILINE)
_RELEASE_VERSION_RE = re.compile(r"^v?(\d+\.\d+\.\d+(?:[A-Za-z0-9._+-]*)?)$")


def _extract_version(relpath: str, content: str) -> str:
    if relpath == "pyproject.toml":
        return str(tomllib.loads(content)["project"]["version"])
    if relpath == "server/Cargo.toml":
        return str(tomllib.loads(content)["package"]["version"])
    if relpath == "python/palier/_version.py":
        match = _PY_VERSION_RE.search(content)
        if match is None:
            raise ValueError(f"Could not find __version__ assignment in {relpath}")
        return match.group(1)
    raise ValueError(f"Unsupported version file: {relpath}")


def read_tree_versions(repo: Path) -> dict[str, str]:
    return {
        relpath: _extract_version(relpath, (repo / relpath).read_text(encoding="utf-8"))
        for relpath in VERSION_FILES
    }


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def read_git_versions(repo: Path, rev: str) -> dict[str, str]:
    return {
        relpath: _extract_version(relpath, _git(repo, "show", f"{rev}:{relpath}"))
        for relpath in VERSION_FILES
    }


def _normalize_branch(branch: str | None) -> str:
    if not branch:
        return ""
    return branch.strip().removeprefix("refs/heads/")


def is_release_branch(branch: str | None) -> bool:
    normalized = _normalize_branch(branch)
    return normalized.startswith("release/") and len(normalized) > len("release/")


def release_branch_version(branch: str | None) -> str | None:
    normalized = _normalize_branch(branch)
    if not is_release_branch(normalized):
        return None
    suffix = normalized.removeprefix("release/")
    match = _RELEASE_VERSION_RE.match(suffix)
    return match.group(1) if match else None


def _current_branch(repo: Path) -> str:
    try:
        return _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    except subprocess.CalledProcessError:
        return ""


def _unique_version(versions: dict[str, str]) -> str | None:
    values = set(versions.values())
    return next(iter(values)) if len(values) == 1 else None


def check_version_bump(
    repo: Path,
    *,
    base: str | None = None,
    head: str | None = None,
    head_ref: str | None = None,
    allow_version_bump: bool = False,
) -> tuple[bool, str]:
    head_versions = read_git_versions(repo, head) if head else read_tree_versions(repo)
    current = _unique_version(head_versions)
    if current is None:
        details = ", ".join(f"{path}={ver}" for path, ver in head_versions.items())
        return False, f"Version mismatch across release files: {details}"

    if base is None:
        return True, f"Version aligned: {current}"

    base_versions = read_git_versions(repo, base)
    if head_versions == base_versions:
        return True, f"Version unchanged ({current}) compared to {base}."

    base_label = _unique_version(base_versions) or ", ".join(f"{p}={v}" for p, v in base_versions.items())
    if allow_version_bump:
        return True, f"Version change allowed explicitly: {base_label} -> {current}"

    branch = _normalize_branch(head_ref) if head_ref is not None else _current_branch(repo)
    if is_release_branch(branch):
        expected = release_branch_version(branch)
        if expected is not None and current != expected:
            return (
                False,
                f"Release branch '{branch}' targets version {expected}, but version files declare {current}.",
            )
        return True, f"Version change allowed on release branch '{branch}': {base_label} -> {current}"

    branch_desc = branch or "<detached>"
    message = (
        f"Unexpected version change ({base_label} -> {current}) on branch '{branch_desc}'. "
        "Feature, fix, and documentation PRs must not bump versions; keep notes under Unreleased "
        "and perform version bumps in a dedicated release/<version> PR (or pass --allow-version-bump)."
    )
    return False, message


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=ROOT, help="repository root")
    parser.add_argument("--base", help="base git revision to compare versions against (e.g. origin/main)")
    parser.add_argument("--head", help="head git revision (default: current working tree)")
    parser.add_argument("--head-ref", help="branch name to evaluate (default: git current branch)")
    parser.add_argument(
        "--allow-version-bump",
        action="store_true",
        help="explicitly permit an aligned version change outside a release/* branch",
    )
    args = parser.parse_args(argv)
    ok, message = check_version_bump(
        args.repo.resolve(),
        base=args.base,
        head=args.head,
        head_ref=args.head_ref,
        allow_version_bump=args.allow_version_bump,
    )
    stream = sys.stdout if ok else sys.stderr
    print(message, file=stream)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
