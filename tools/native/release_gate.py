"""Release qualification gate: bind build manifests to the release SHA and promote exact bytes."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MANIFEST_SCHEMA = "palier-release-manifest/v1"
REQUIRED_RUNNERS = ("Linux", "macOS", "Windows")
RUNNER_EXPECTED_SLOTS = {
    "Linux": ("manylinux", "source"),
    "macOS": ("macosx",),
    "Windows": ("win_amd64",),
}
REQUIRED_WHEEL_CHECKS = ("minimal_install", "chat_restart", "numpy_reload", "studio")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ReleaseGateError(RuntimeError):
    """Raised when a release candidate fails qualification, integrity, or selection rules."""


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def project_version(root: Path = ROOT) -> str:
    python_version = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    rust_version = tomllib.loads((root / "server" / "Cargo.toml").read_text(encoding="utf-8"))["package"]["version"]
    if python_version != rust_version:
        raise ReleaseGateError(
            f"Python version ({python_version}) and Rust version ({rust_version}) do not match."
        )
    return python_version


def assert_tag_matches_version(tag: str, root: Path = ROOT) -> str:
    version = project_version(root)
    expected = f"v{version}"
    if tag != expected:
        raise ReleaseGateError(f"Expected release tag {expected!r}, got {tag!r}.")
    return version


def _validate_commit_sha(sha: str, label: str = "sha") -> str:
    if not isinstance(sha, str) or not _SHA_RE.match(sha):
        raise ReleaseGateError(f"Invalid 40-hex commit {label}: {sha!r}.")
    return sha


def _validate_sha256(digest: str, label: str) -> str:
    if not isinstance(digest, str) or not _SHA256_RE.match(digest):
        raise ReleaseGateError(f"Invalid SHA-256 digest for {label}: {digest!r}.")
    return digest


def classify_distribution(filename: str, version: str) -> tuple[str, str] | None:
    """Classify one of the four publishable distributions; return None for anything else."""
    if "/" in filename or "\\" in filename:
        return None
    if filename == f"palier-{version}.tar.gz":
        return ("sdist", "source")
    escaped = re.escape(version)
    if re.fullmatch(rf"palier-{escaped}-py3-none-manylinux[^/\\]*\.whl", filename):
        return ("wheel", "manylinux")
    if re.fullmatch(rf"palier-{escaped}-py3-none-macosx_[^/\\]*\.whl", filename):
        return ("wheel", "macosx")
    if filename == f"palier-{version}-py3-none-win_amd64.whl":
        return ("wheel", "win_amd64")
    return None


def _validate_wheel_report(
    report: dict,
    *,
    version: str,
    sha: str,
    runner_os: str,
    wheel_sha256: str,
) -> dict:
    if not isinstance(report, dict):
        raise ReleaseGateError(f"Malformed wheel qualification report for {runner_os}.")
    if report.get("version") != version:
        raise ReleaseGateError(
            f"Wheel qualification version mismatch for {runner_os}: "
            f"got {report.get('version')!r}, expected {version!r}."
        )
    for key in REQUIRED_WHEEL_CHECKS:
        if report.get(key) is not True:
            raise ReleaseGateError(f"Wheel qualification check {key!r} did not pass on {runner_os}.")
    if runner_os == "Linux":
        if report.get("browser") is not True:
            raise ReleaseGateError("Linux release wheel qualification requires browser=True.")
        if report.get("plots_overlap") is not False or report.get("css_child_selector") is not True:
            raise ReleaseGateError("Linux browser wheel qualification checks did not pass.")
    build = report.get("build")
    if not isinstance(build, dict):
        raise ReleaseGateError(f"Wheel qualification report missing build provenance on {runner_os}.")
    checked_wheel = build.get("wheel_sha256")
    if checked_wheel != wheel_sha256:
        raise ReleaseGateError(
            f"Wheel qualification checked different bytes on {runner_os}: "
            f"report={checked_wheel!r}, file={wheel_sha256!r}."
        )
    server_sha = _validate_sha256(build.get("server_sha256", ""), f"{runner_os} server_sha256")
    revision = build.get("revision")
    if revision != sha:
        raise ReleaseGateError(
            f"Wheel qualification revision mismatch on {runner_os}: got {revision!r}, expected {sha!r}."
        )
    dirty = build.get("dirty")
    if dirty is not False:
        raise ReleaseGateError(f"Wheel qualification requires a clean, identified checkout on {runner_os}.")
    if report.get("strict_html_charts") != 3:
        raise ReleaseGateError(f"Missing strict HTML chart checks on {runner_os}.")
    if report.get("browser") and (
        report.get("plots_overlap") is not False or report.get("css_child_selector") is not True
        or report.get("line_segments") != 3 or report.get("plotly_heights") != [620, 280]
    ):
        raise ReleaseGateError(f"Browser qualification evidence is incomplete on {runner_os}.")
    result = {
        "strict_html_charts": report["strict_html_charts"],
        "version": version,
        "wheel_sha256": wheel_sha256,
        "server_sha256": server_sha,
        "revision": revision,
        "dirty": dirty,
        "browser": bool(report.get("browser")),
        **{key: True for key in REQUIRED_WHEEL_CHECKS},
    }
    if result["browser"]:
        for key in ("plots_overlap", "css_child_selector", "line_segments", "plotly_heights"):
            result[key] = report[key]
    return result


def record_manifest(
    dist_dir: Path,
    *,
    runner_os: str,
    sha: str,
    tag: str,
    wheel_report_path: Path,
    out_path: Path,
    root: Path = ROOT,
) -> dict:
    """Record exact SHA-256 digests and wheel qualification proof for one build runner."""
    if runner_os not in RUNNER_EXPECTED_SLOTS:
        raise ReleaseGateError(f"Unsupported runner OS: {runner_os!r}.")
    version = assert_tag_matches_version(tag, root)
    _validate_commit_sha(sha)
    if not dist_dir.is_dir():
        raise ReleaseGateError(f"Distribution directory not found: {dist_dir}")
    if not wheel_report_path.is_file():
        raise ReleaseGateError(f"Wheel qualification report not found: {wheel_report_path}")

    expected_slots = RUNNER_EXPECTED_SLOTS[runner_os]
    wheel_slot = expected_slots[0]
    found_by_slot: dict[str, Path] = {}
    for entry in sorted(dist_dir.iterdir()):
        if not entry.is_file() or entry.is_symlink():
            raise ReleaseGateError(f"Unexpected non-regular entry in {dist_dir}: {entry.name}")
        classified = classify_distribution(entry.name, version)
        if classified is None:
            raise ReleaseGateError(f"Unexpected distribution file in {dist_dir}: {entry.name}")
        _, slot = classified
        # Non-Linux runners also produce a local sdist via build_wheel.py, but only Linux publishes source.
        if slot == "source" and "source" not in expected_slots:
            continue
        if slot not in expected_slots:
            raise ReleaseGateError(
                f"Distribution {entry.name!r} (slot {slot!r}) does not belong to runner {runner_os!r}."
            )
        if slot in found_by_slot:
            raise ReleaseGateError(f"Duplicate {slot!r} distribution in {dist_dir}: {entry.name}")
        found_by_slot[slot] = entry

    missing = [slot for slot in expected_slots if slot not in found_by_slot]
    if missing:
        raise ReleaseGateError(f"Missing expected distribution slot(s) on {runner_os}: {missing}")

    files: list[dict] = []
    wheel_sha256 = ""
    for slot in expected_slots:
        path = found_by_slot[slot]
        digest = sha256_file(path)
        kind = "sdist" if slot == "source" else "wheel"
        if slot == wheel_slot:
            wheel_sha256 = digest
        files.append(
            {
                "name": path.name,
                "kind": kind,
                "slot": slot,
                "size": path.stat().st_size,
                "sha256": digest,
            }
        )

    wheel_report = json.loads(wheel_report_path.read_text(encoding="utf-8"))
    wheel_check = _validate_wheel_report(
        wheel_report,
        version=version,
        sha=sha,
        runner_os=runner_os,
        wheel_sha256=wheel_sha256,
    )

    manifest = {
        "schema": MANIFEST_SCHEMA,
        "version": version,
        "tag": tag,
        "sha": sha,
        "runner_os": runner_os,
        "files": files,
        "wheel_check": wheel_check,
        "wheel_report_file": wheel_report_path.name,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def _require_success(name: str, result: str) -> None:
    if result != "success":
        raise ReleaseGateError(
            f"Refusing promotion: required job {name!r} ended with {result!r} (must be 'success')."
        )


def verify_and_promote(
    *,
    staged_dir: Path,
    manifests_dir: Path,
    out_dir: Path | None,
    sha: str,
    tag: str,
    qualify_result: str,
    qualify_sha: str,
    build_result: str,
    dry_run: bool = False,
    root: Path = ROOT,
) -> dict:
    """Verify upstream qualification, manifests, and exact bytes; optionally promote to out_dir."""
    _require_success("qualify", qualify_result)
    _require_success("build", build_result)
    version = assert_tag_matches_version(tag, root)
    _validate_commit_sha(sha, "release sha")
    _validate_commit_sha(qualify_sha, "qualify sha")
    if qualify_sha != sha:
        raise ReleaseGateError(
            f"Refusing promotion: qualified SHA {qualify_sha!r} does not match release SHA {sha!r}."
        )
    if not manifests_dir.is_dir():
        raise ReleaseGateError(f"Manifests directory not found: {manifests_dir}")
    if not staged_dir.is_dir():
        raise ReleaseGateError(f"Staged distributions directory not found: {staged_dir}")

    manifest_paths = sorted(manifests_dir.glob("manifest-*.json"))
    if not manifest_paths:
        raise ReleaseGateError(f"No release manifests found in {manifests_dir}.")

    manifests_by_runner: dict[str, dict] = {}
    expected_by_name: dict[str, dict] = {}
    expected_manifest_files: set[str] = set()
    seen_slots: set[str] = set()

    for path in manifest_paths:
        expected_manifest_files.add(path.name)
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ReleaseGateError(f"Unreadable release manifest {path.name}: {exc}") from exc
        if not isinstance(manifest, dict) or manifest.get("schema") != MANIFEST_SCHEMA:
            raise ReleaseGateError(f"Invalid manifest schema in {path.name}.")
        runner_os = manifest.get("runner_os")
        if runner_os not in RUNNER_EXPECTED_SLOTS:
            raise ReleaseGateError(f"Unexpected runner_os {runner_os!r} in {path.name}.")
        if runner_os in manifests_by_runner:
            raise ReleaseGateError(f"Duplicate manifest for runner {runner_os!r}.")
        if manifest.get("sha") != sha:
            raise ReleaseGateError(
                f"Manifest {path.name} belongs to SHA {manifest.get('sha')!r}, expected {sha!r}."
            )
        if manifest.get("version") != version or manifest.get("tag") != tag:
            raise ReleaseGateError(
                f"Manifest {path.name} version/tag mismatch: "
                f"{manifest.get('version')!r}/{manifest.get('tag')!r} != {version!r}/{tag!r}."
            )

        files = manifest.get("files")
        if not isinstance(files, list):
            raise ReleaseGateError(f"Manifest {path.name} has invalid files list.")
        runner_slots = set()
        wheel_sha_for_runner = None
        for entry in files:
            if not isinstance(entry, dict):
                raise ReleaseGateError(f"Malformed file entry in {path.name}.")
            name = entry.get("name")
            slot = entry.get("slot")
            kind = entry.get("kind")
            size = entry.get("size")
            digest = _validate_sha256(entry.get("sha256", ""), f"{path.name}:{name}")
            if not isinstance(name, str) or not isinstance(size, int) or size <= 0:
                raise ReleaseGateError(f"Invalid file metadata in {path.name}: {entry!r}")
            classified = classify_distribution(name, version)
            if classified is None or classified != (kind, slot):
                raise ReleaseGateError(
                    f"Manifest {path.name} declares invalid distribution {name!r} ({kind}/{slot})."
                )
            if slot not in RUNNER_EXPECTED_SLOTS[runner_os]:
                raise ReleaseGateError(f"Manifest {path.name} declares wrong slot {slot!r} for {runner_os}.")
            if slot in runner_slots or slot in seen_slots or name in expected_by_name:
                raise ReleaseGateError(f"Duplicate distribution slot/name {name!r} ({slot!r}).")
            runner_slots.add(slot)
            seen_slots.add(slot)
            if kind == "wheel":
                wheel_sha_for_runner = digest
            expected_by_name[name] = {
                "name": name,
                "kind": kind,
                "slot": slot,
                "size": size,
                "sha256": digest,
                "runner_os": runner_os,
            }

        if runner_slots != set(RUNNER_EXPECTED_SLOTS[runner_os]):
            raise ReleaseGateError(
                f"Manifest {path.name} missing slots for {runner_os}: "
                f"got {sorted(runner_slots)}, expected {list(RUNNER_EXPECTED_SLOTS[runner_os])}."
            )

        wheel_check = manifest.get("wheel_check")
        if not isinstance(wheel_check, dict):
            raise ReleaseGateError(f"Manifest {path.name} is missing wheel_check proof.")
        if wheel_check.get("wheel_sha256") != wheel_sha_for_runner:
            raise ReleaseGateError(
                f"Manifest {path.name} wheel_check digest {wheel_check.get('wheel_sha256')!r} "
                f"!= recorded wheel digest {wheel_sha_for_runner!r}."
            )
        # Require and cross-check the companion wheel-check report uploaded by the same build runner.
        report_name = manifest.get("wheel_report_file")
        if not isinstance(report_name, str) or not report_name or "/" in report_name or "\\" in report_name:
            raise ReleaseGateError(f"Manifest {path.name} has invalid wheel_report_file: {report_name!r}.")
        report_path = manifests_dir / report_name
        if not report_path.is_file() or report_path.is_symlink():
            raise ReleaseGateError(
                f"Missing companion wheel qualification report {report_name!r} for {runner_os}."
            )
        expected_manifest_files.add(report_name)
        try:
            raw_report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ReleaseGateError(f"Unreadable wheel qualification report {report_name}: {exc}") from exc
        verified = _validate_wheel_report(
            raw_report,
            version=version,
            sha=sha,
            runner_os=runner_os,
            wheel_sha256=wheel_sha_for_runner,
        )

        if verified != wheel_check:
            raise ReleaseGateError(f"Wheel proof does not match the companion report on {runner_os}.")
        manifests_by_runner[runner_os] = manifest

    missing_runners = [r for r in REQUIRED_RUNNERS if r not in manifests_by_runner]
    if missing_runners:
        raise ReleaseGateError(f"Missing release manifest(s) for runner(s): {missing_runners}.")

    manifest_intruders = sorted(
        entry.name
        for entry in manifests_dir.iterdir()
        if entry.is_symlink() or not entry.is_file() or entry.name not in expected_manifest_files
    )
    if manifest_intruders:
        raise ReleaseGateError(
            f"Refusing promotion: unexpected file(s) in manifests directory: {manifest_intruders}."
        )

    expected_slots_all = {"manylinux", "macosx", "win_amd64", "source"}
    if seen_slots != expected_slots_all or len(expected_by_name) != 4:
        raise ReleaseGateError(
            f"Expected exactly 4 release distributions ({sorted(expected_slots_all)}), got {sorted(seen_slots)}."
        )

    # Scan staged_dir strictly: reject subdirectories, symlinks, intruders, or missing distributions.
    staged_files: dict[str, Path] = {}
    intruders: list[str] = []
    for entry in sorted(staged_dir.iterdir()):
        if entry.is_symlink() or not entry.is_file():
            intruders.append(entry.name)
            continue
        if entry.name not in expected_by_name:
            intruders.append(entry.name)
            continue
        staged_files[entry.name] = entry

    if intruders:
        raise ReleaseGateError(f"Refusing promotion: unexpected intruder file(s) in staging: {intruders}.")

    missing_files = sorted(set(expected_by_name) - set(staged_files))
    if missing_files:
        raise ReleaseGateError(f"Refusing promotion: missing expected distribution file(s): {missing_files}.")

    # Verify byte-for-byte size and SHA-256 of every staged distribution before writing out_dir.
    promoted_records: list[dict] = []
    for name in sorted(expected_by_name):
        expected = expected_by_name[name]
        path = staged_files[name]
        actual_size = path.stat().st_size
        if actual_size != expected["size"]:
            raise ReleaseGateError(
                f"Size mismatch for {name}: staged={actual_size}, manifest={expected['size']}."
            )
        actual_sha256 = sha256_file(path)
        if actual_sha256 != expected["sha256"]:
            raise ReleaseGateError(
                f"SHA-256 mismatch for {name}: staged={actual_sha256}, manifest={expected['sha256']}."
            )
        promoted_records.append(dict(expected))

    if not dry_run and out_dir is not None:
        if out_dir.exists():
            existing = list(out_dir.iterdir())
            if existing:
                raise ReleaseGateError(
                    f"Refusing promotion into non-empty output directory {out_dir}: {[p.name for p in existing]}"
                )
        else:
            out_dir.mkdir(parents=True, exist_ok=True)
        for record in promoted_records:
            src = staged_files[record["name"]]
            dst = out_dir / record["name"]
            shutil.copyfile(src, dst)
            if sha256_file(dst) != record["sha256"]:
                raise ReleaseGateError(f"Post-copy SHA-256 mismatch for {record['name']}.")
        final_names = {entry.name for entry in out_dir.iterdir()}
        if final_names != set(expected_by_name):
            raise ReleaseGateError(
                f"Output directory contents mismatch: {sorted(final_names)} != {sorted(expected_by_name)}."
            )

    return {
        "schema": "palier-release-promotion/v1",
        "version": version,
        "tag": tag,
        "sha": sha,
        "qualify_result": qualify_result,
        "qualify_sha": qualify_sha,
        "build_result": build_result,
        "dry_run": dry_run,
        "distributions": promoted_records,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_tag = sub.add_parser("check-tag", help="Verify GITHUB_REF_NAME matches pyproject.toml and Cargo.toml.")
    p_tag.add_argument("--tag", required=True)
    p_tag.add_argument("--root", type=Path, default=ROOT)

    p_rec = sub.add_parser("record", help="Record a runner's release manifest from built files and wheel report.")
    p_rec.add_argument("--dist", type=Path, required=True)
    p_rec.add_argument("--runner-os", required=True, choices=REQUIRED_RUNNERS)
    p_rec.add_argument("--sha", required=True)
    p_rec.add_argument("--tag", required=True)
    p_rec.add_argument("--wheel-report", type=Path, required=True)
    p_rec.add_argument("--out", type=Path, required=True)
    p_rec.add_argument("--root", type=Path, default=ROOT)

    p_pro = sub.add_parser("promote", help="Verify same-SHA qualification and promote exact bytes to dist/.")
    p_pro.add_argument("--staged", type=Path, required=True)
    p_pro.add_argument("--manifests", type=Path, required=True)
    p_pro.add_argument("--out", type=Path)
    p_pro.add_argument("--sha", required=True)
    p_pro.add_argument("--tag", required=True)
    p_pro.add_argument("--qualify-result", required=True)
    p_pro.add_argument("--qualify-sha", required=True)
    p_pro.add_argument("--build-result", required=True)
    p_pro.add_argument("--dry-run", action="store_true")
    p_pro.add_argument("--report", type=Path)
    p_pro.add_argument("--root", type=Path, default=ROOT)

    args = parser.parse_args(argv)
    try:
        if args.command == "check-tag":
            version = assert_tag_matches_version(args.tag, args.root)
            print(f"OK: tag {args.tag} matches version {version}")
        elif args.command == "record":
            manifest = record_manifest(
                args.dist,
                runner_os=args.runner_os,
                sha=args.sha,
                tag=args.tag,
                wheel_report_path=args.wheel_report,
                out_path=args.out,
                root=args.root,
            )
            print(f"OK: recorded {len(manifest['files'])} file(s) for {args.runner_os} at {args.sha[:12]}")
        elif args.command == "promote":
            if not args.dry_run and args.out is None:
                raise ReleaseGateError("--out is required unless --dry-run is set.")
            summary = verify_and_promote(
                staged_dir=args.staged,
                manifests_dir=args.manifests,
                out_dir=args.out,
                sha=args.sha,
                tag=args.tag,
                qualify_result=args.qualify_result,
                qualify_sha=args.qualify_sha,
                build_result=args.build_result,
                dry_run=args.dry_run,
                root=args.root,
            )
            if args.report:
                args.report.parent.mkdir(parents=True, exist_ok=True)
                args.report.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            mode = "dry-run" if args.dry_run else str(args.out)
            print(f"OK: verified 4 distributions for {summary['tag']} ({args.sha[:12]}) -> {mode}")
    except ReleaseGateError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
