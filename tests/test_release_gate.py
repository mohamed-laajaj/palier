"""Dry-run release gate and workflow contract checks (no network, no remote publish)."""

from __future__ import annotations

import gzip
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from tools.native import release_gate

ROOT = Path(__file__).resolve().parents[1]
COMMIT_SHA = "61711197511c035cbdc9274a66cc654790a3535a"
OTHER_SHA = "3fbd5260f9dd58ca092e4514178463edf058c2bb"


def _make_valid_sdist_pair(version: str) -> tuple[bytes, bytes]:
    """Return two valid gzip tar.gz archives differing by 1 byte (gzip mtime), identical size & tar payload."""
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w") as tf:
        payload = f"Metadata-Version: 2.1\nName: palier\nVersion: {version}\n".encode()
        info = tarfile.TarInfo(name=f"palier-{version}/PKG-INFO")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    gz_buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=gz_buf, mtime=1700000000) as gf:
        gf.write(tar_buf.getvalue())
    archive_a = gz_buf.getvalue()
    archive_b = archive_a[:4] + bytes([archive_a[4] ^ 1]) + archive_a[5:]
    assert len(archive_a) == len(archive_b)
    assert gzip.decompress(archive_a) == gzip.decompress(archive_b)
    return archive_a, archive_b


def _build_synthetic_release(
    tmp_path: Path,
    *,
    sha: str = COMMIT_SHA,
    version: str | None = None,
    linux_browser: bool = True,
    sdist_bytes: bytes | None = None,
) -> tuple[Path, Path, dict[str, Path]]:
    """Build synthetic release wheels, sdist, pre-check snapshots, wheel reports, and manifests offline."""
    ver = version or release_gate.project_version(ROOT)
    tag = f"v{ver}"
    staged = tmp_path / "staged"
    manifests = tmp_path / "manifests"
    staged.mkdir()
    manifests.mkdir()

    default_sdist = sdist_bytes if sdist_bytes is not None else b"synthetic-source-archive-bytes-v1"
    runner_payloads = {
        "Linux": {
            f"palier-{ver}-py3-none-manylinux_2_28_x86_64.whl": b"synthetic-manylinux-wheel-bytes-v1",
            f"palier-{ver}.tar.gz": default_sdist,
        },
        "Linux-arm64": {
            f"palier-{ver}-py3-none-manylinux_2_28_aarch64.whl": b"synthetic-manylinux-arm64-wheel-bytes-v1",
            f"palier-{ver}.tar.gz": b"local-non-published-linux-arm64-sdist",
        },
        "macOS": {
            f"palier-{ver}-py3-none-macosx_11_0_arm64.whl": b"synthetic-macos-wheel-bytes-v1",
            # Non-Linux build_wheel.py also creates a local sdist; only Linux publishes source.
            f"palier-{ver}.tar.gz": b"local-non-published-macos-sdist",
        },
        "Windows": {
            f"palier-{ver}-py3-none-win_amd64.whl": b"synthetic-windows-wheel-bytes-v1",
            f"palier-{ver}.tar.gz": b"local-non-published-windows-sdist",
        },
    }

    expected_paths: dict[str, Path] = {}
    for runner_os, files in runner_payloads.items():
        runner_dist = tmp_path / f"build-{runner_os}"
        runner_dist.mkdir()
        wheel_path = None
        for name, content in files.items():
            target = runner_dist / name
            target.write_bytes(content)
            if name.endswith(".whl"):
                wheel_path = target
        assert wheel_path is not None

        precheck_path = manifests / f"precheck-{runner_os}.json"
        release_gate.snapshot_distributions(
            runner_dist,
            runner_os=runner_os,
            sha=sha,
            tag=tag,
            out_path=precheck_path,
            root=ROOT,
        )

        wheel_report_path = manifests / f"wheel-check-{runner_os}.json"
        wheel_report = {
            "version": ver,
            "build": {
                "revision": sha,
                "dirty": False,
                "server_sha256": "a" * 64,
                "wheel_sha256": release_gate.sha256_file(wheel_path),
            },
            "browser": linux_browser if runner_os == "Linux" else False,
            "minimal_install": True,
            "chat_restart": True,
            "numpy_reload": True,
            "studio": True,
            "strict_html_charts": 3,
        }
        if wheel_report["browser"]:
            wheel_report.update(
                line_segments=3,
                plotly_heights=[620, 280],
                plots_overlap=False,
                css_child_selector=True,
            )
        wheel_report_path.write_text(json.dumps(wheel_report, indent=2), encoding="utf-8")

        manifest = release_gate.record_manifest(
            runner_dist,
            runner_os=runner_os,
            sha=sha,
            tag=tag,
            precheck_path=precheck_path,
            wheel_report_path=wheel_report_path,
            out_path=manifests / f"manifest-{runner_os}.json",
            root=ROOT,
        )
        for item in manifest["files"]:
            dst = staged / item["name"]
            shutil.copyfile(runner_dist / item["name"], dst)
            expected_paths[item["name"]] = dst

    return staged, manifests, expected_paths


def test_release_gate_promotes_exact_four_qualified_bytes_and_supports_dry_run(tmp_path):
    version = release_gate.project_version(ROOT)
    tag = f"v{version}"
    staged, manifests, expected_paths = _build_synthetic_release(tmp_path)
    out_dir = tmp_path / "dist"

    # Dry-run verifies everything and computes the approved seal without creating dist/.
    dry = release_gate.verify_and_promote(
        staged_dir=staged,
        manifests_dir=manifests,
        out_dir=out_dir,
        sha=COMMIT_SHA,
        tag=tag,
        qualify_result="success",
        qualify_sha=COMMIT_SHA,
        build_result="success",
        dry_run=True,
        root=ROOT,
    )
    assert dry["dry_run"] is True and not out_dir.exists()
    assert len(dry["distributions"]) == 5
    assert re.fullmatch(r"[0-9a-f]{64}", dry["bundle_digest"])

    # Real local promotion copies the exact verified bytes and nothing else.
    summary = release_gate.verify_and_promote(
        staged_dir=staged,
        manifests_dir=manifests,
        out_dir=out_dir,
        sha=COMMIT_SHA,
        tag=tag,
        qualify_result="success",
        qualify_sha=COMMIT_SHA,
        build_result="success",
        dry_run=False,
        root=ROOT,
    )
    assert summary["bundle_digest"] == dry["bundle_digest"]
    promoted_names = sorted(p.name for p in out_dir.iterdir())
    assert promoted_names == sorted(expected_paths)
    assert len([n for n in promoted_names if n.endswith(".whl")]) == 4
    assert len([n for n in promoted_names if n.endswith(".tar.gz")]) == 1
    for item in summary["distributions"]:
        promoted = out_dir / item["name"]
        assert release_gate.sha256_file(promoted) == item["sha256"]
        assert promoted.read_bytes() == expected_paths[item["name"]].read_bytes()

    # CLI entry point exercises check-tag, snapshot, promote --dry-run, and --seal-out end to end.
    tag_proc = subprocess.run(
        [sys.executable, str(ROOT / "tools/native/release_gate.py"), "check-tag", "--tag", tag],
        capture_output=True,
        text=True,
        check=False,
    )
    assert tag_proc.returncode == 0, tag_proc.stderr
    report_path = tmp_path / "promotion-report.json"
    seal_path = tmp_path / "release-seal.sha256"
    cli_proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools/native/release_gate.py"),
            "promote",
            "--staged",
            str(staged),
            "--manifests",
            str(manifests),
            "--sha",
            COMMIT_SHA,
            "--tag",
            tag,
            "--qualify-result",
            "success",
            "--qualify-sha",
            COMMIT_SHA,
            "--build-result",
            "success",
            "--dry-run",
            "--report",
            str(report_path),
            "--seal-out",
            str(seal_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_proc.returncode == 0, cli_proc.stderr
    report_data = json.loads(report_path.read_text(encoding="utf-8"))
    assert report_data["sha"] == COMMIT_SHA
    assert seal_path.read_text(encoding="utf-8").strip() == report_data["bundle_digest"] == summary["bundle_digest"]


@pytest.mark.parametrize(
    ("qualify_result", "build_result", "qualify_sha", "expected_msg"),
    [
        ("failure", "success", COMMIT_SHA, "qualify"),
        ("cancelled", "success", COMMIT_SHA, "qualify"),
        ("skipped", "success", COMMIT_SHA, "qualify"),
        ("", "success", COMMIT_SHA, "qualify"),
        ("success", "failure", COMMIT_SHA, "build"),
        ("success", "cancelled", COMMIT_SHA, "build"),
        ("success", "skipped", COMMIT_SHA, "build"),
        ("success", "success", OTHER_SHA, "does not match release SHA"),
        ("success", "success", "", "Invalid 40-hex commit qualify sha"),
    ],
)
def test_release_gate_rejects_failed_cancelled_skipped_or_other_sha_qualification(
    tmp_path, qualify_result, build_result, qualify_sha, expected_msg
):
    version = release_gate.project_version(ROOT)
    staged, manifests, _ = _build_synthetic_release(tmp_path)
    out_dir = tmp_path / "dist"

    with pytest.raises(release_gate.ReleaseGateError, match=expected_msg):
        release_gate.verify_and_promote(
            staged_dir=staged,
            manifests_dir=manifests,
            out_dir=out_dir,
            sha=COMMIT_SHA,
            tag=f"v{version}",
            qualify_result=qualify_result,
            qualify_sha=qualify_sha,
            build_result=build_result,
            root=ROOT,
        )
    assert not out_dir.exists()


def test_release_gate_rejects_missing_distribution_or_missing_manifest(tmp_path):
    version = release_gate.project_version(ROOT)
    tag = f"v{version}"

    # Removing any of the four distributions blocks promotion.
    for remove_suffix in (
        "manylinux_2_28_x86_64.whl",
        "manylinux_2_28_aarch64.whl",
        "macosx_11_0_arm64.whl",
        "win_amd64.whl",
        ".tar.gz",
    ):
        case_dir = tmp_path / remove_suffix.replace(".", "_")
        case_dir.mkdir()
        staged, manifests, expected = _build_synthetic_release(case_dir)
        victim = next(name for name in expected if name.endswith(remove_suffix))
        (staged / victim).unlink()
        out_dir = case_dir / "dist"
        with pytest.raises(release_gate.ReleaseGateError, match="missing expected distribution"):
            release_gate.verify_and_promote(
                staged_dir=staged,
                manifests_dir=manifests,
                out_dir=out_dir,
                sha=COMMIT_SHA,
                tag=tag,
                qualify_result="success",
                qualify_sha=COMMIT_SHA,
                build_result="success",
                root=ROOT,
            )
        assert not out_dir.exists()

    # Removing one runner's manifest blocks promotion.
    m_dir = tmp_path / "missing_manifest"
    m_dir.mkdir()
    staged, manifests, _ = _build_synthetic_release(m_dir)
    (manifests / "manifest-Windows.json").unlink()
    with pytest.raises(release_gate.ReleaseGateError, match="Missing release manifest"):
        release_gate.verify_and_promote(
            staged_dir=staged,
            manifests_dir=manifests,
            out_dir=m_dir / "dist",
            sha=COMMIT_SHA,
            tag=tag,
            qualify_result="success",
            qualify_sha=COMMIT_SHA,
            build_result="success",
            root=ROOT,
        )


@pytest.mark.parametrize(
    "intruder_name",
    [
        "python.xml",
        "browser.json",
        "load.json",
        "wheel.json",
        "manifest-Linux.json",
        "palier-1.0.1-py3-none-linux_x86_64.whl",
        "extra-ci-wheel.whl",
    ],
)
def test_release_gate_rejects_ci_artifacts_and_intruders(tmp_path, intruder_name):
    version = release_gate.project_version(ROOT)
    staged, manifests, _ = _build_synthetic_release(tmp_path)
    (staged / intruder_name).write_bytes(b"intruder-artifact")
    out_dir = tmp_path / "dist"

    with pytest.raises(release_gate.ReleaseGateError, match="intruder"):
        release_gate.verify_and_promote(
            staged_dir=staged,
            manifests_dir=manifests,
            out_dir=out_dir,
            sha=COMMIT_SHA,
            tag=f"v{version}",
            qualify_result="success",
            qualify_sha=COMMIT_SHA,
            build_result="success",
            root=ROOT,
        )
    assert not out_dir.exists()


def test_release_gate_rejects_single_byte_mutation_between_precheck_and_record(tmp_path):
    """Interval 1: mutating 1 byte in sdist or wheel after pre-check snapshot and before record must fail."""
    version = release_gate.project_version(ROOT)
    tag = f"v{version}"
    sdist_a, sdist_b = _make_valid_sdist_pair(version)

    # 1a. Source archive mutated by 1 byte (same size, valid gzip) between snapshot and record.
    c_sdist = tmp_path / "sdist_mutated_before_record"
    dist_dir = c_sdist / "dist"
    dist_dir.mkdir(parents=True)
    wheel = dist_dir / f"palier-{version}-py3-none-manylinux_2_28_x86_64.whl"
    sdist = dist_dir / f"palier-{version}.tar.gz"
    wheel.write_bytes(b"linux-wheel-A")
    sdist.write_bytes(sdist_a)
    precheck = c_sdist / "precheck-Linux.json"
    release_gate.snapshot_distributions(
        dist_dir, runner_os="Linux", sha=COMMIT_SHA, tag=tag, out_path=precheck, root=ROOT
    )
    # Simulate twine check on A, then 1-byte mutation A -> B before record.
    sdist.write_bytes(sdist_b)
    report = c_sdist / "wheel-check-Linux.json"
    report.write_text(
        json.dumps(
            {
                "version": version,
                "build": {
                    "revision": COMMIT_SHA,
                    "dirty": False,
                    "server_sha256": "a" * 64,
                    "wheel_sha256": release_gate.sha256_file(wheel),
                },
                "browser": True,
                "minimal_install": True,
                "chat_restart": True,
                "numpy_reload": True,
                "studio": True,
                "strict_html_charts": 3,
                "line_segments": 3,
                "plotly_heights": [620, 280],
                "plots_overlap": False,
                "css_child_selector": True,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(release_gate.ReleaseGateError, match="Pre-check SHA-256 mismatch"):
        release_gate.record_manifest(
            dist_dir,
            runner_os="Linux",
            sha=COMMIT_SHA,
            tag=tag,
            precheck_path=precheck,
            wheel_report_path=report,
            out_path=c_sdist / "manifest-Linux.json",
            root=ROOT,
        )

    # 1b. Wheel mutated by 1 byte after snapshot and even before check_wheel provenance hashes it.
    c_wheel = tmp_path / "wheel_mutated_before_record"
    w_dist = c_wheel / "dist"
    w_dist.mkdir(parents=True)
    w_file = w_dist / f"palier-{version}-py3-none-win_amd64.whl"
    w_file.write_bytes(b"windows-wheel-A")
    w_precheck = c_wheel / "precheck-Windows.json"
    release_gate.snapshot_distributions(
        w_dist, runner_os="Windows", sha=COMMIT_SHA, tag=tag, out_path=w_precheck, root=ROOT
    )
    w_file.write_bytes(b"windows-wheel-B")
    w_report = c_wheel / "wheel-check-Windows.json"
    w_report.write_text(
        json.dumps(
            {
                "version": version,
                "build": {
                    "revision": COMMIT_SHA,
                    "dirty": False,
                    "server_sha256": "a" * 64,
                    # Even if provenance saw the mutated wheel B, pre-check locks A.
                    "wheel_sha256": release_gate.sha256_file(w_file),
                },
                "browser": False,
                "minimal_install": True,
                "chat_restart": True,
                "numpy_reload": True,
                "studio": True,
                "strict_html_charts": 3,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(release_gate.ReleaseGateError, match="Pre-check SHA-256 mismatch"):
        release_gate.record_manifest(
            w_dist,
            runner_os="Windows",
            sha=COMMIT_SHA,
            tag=tag,
            precheck_path=w_precheck,
            wheel_report_path=w_report,
            out_path=c_wheel / "manifest-Windows.json",
            root=ROOT,
        )


def test_release_gate_rejects_divergent_checksum_wrong_sha_manifest_and_unchecked_wheel(tmp_path):
    version = release_gate.project_version(ROOT)
    tag = f"v{version}"

    # 1. Flip one byte in a wheel (same length, different SHA-256).
    c1 = tmp_path / "tampered_bytes"
    c1.mkdir()
    staged, manifests, expected = _build_synthetic_release(c1)
    win_wheel = next(p for name, p in expected.items() if name.endswith("win_amd64.whl"))
    raw = bytearray(win_wheel.read_bytes())
    raw[-1] ^= 0x01
    win_wheel.write_bytes(bytes(raw))
    with pytest.raises(release_gate.ReleaseGateError, match="SHA-256 mismatch"):
        release_gate.verify_and_promote(
            staged_dir=staged,
            manifests_dir=manifests,
            out_dir=c1 / "dist",
            sha=COMMIT_SHA,
            tag=tag,
            qualify_result="success",
            qualify_sha=COMMIT_SHA,
            build_result="success",
            root=ROOT,
        )
    assert not (c1 / "dist").exists()

    # 2. Manifest from a different commit SHA is rejected.
    c2 = tmp_path / "other_sha_manifest"
    c2.mkdir()
    staged, manifests, _ = _build_synthetic_release(c2)
    m_path = manifests / "manifest-macOS.json"
    m_data = json.loads(m_path.read_text(encoding="utf-8"))
    m_data["sha"] = OTHER_SHA
    m_path.write_text(json.dumps(m_data), encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="belongs to SHA"):
        release_gate.verify_and_promote(
            staged_dir=staged,
            manifests_dir=manifests,
            out_dir=c2 / "dist",
            sha=COMMIT_SHA,
            tag=tag,
            qualify_result="success",
            qualify_sha=COMMIT_SHA,
            build_result="success",
            root=ROOT,
        )

    # 3. Linux build without browser qualification is rejected at record time.
    c3 = tmp_path / "no_linux_browser"
    c3.mkdir()
    with pytest.raises(release_gate.ReleaseGateError, match="browser=True"):
        _build_synthetic_release(c3, linux_browser=False)

    # 4. Recording fails if check_wheel.py tested different bytes than dist/*.whl.
    c4 = tmp_path / "rebuilt_after_check"
    c4.mkdir()
    dist_dir = c4 / "dist"
    dist_dir.mkdir()
    wheel = dist_dir / f"palier-{version}-py3-none-win_amd64.whl"
    wheel.write_bytes(b"wheel-bytes-after-rebuild")
    precheck = c4 / "precheck-Windows.json"
    release_gate.snapshot_distributions(
        dist_dir, runner_os="Windows", sha=COMMIT_SHA, tag=tag, out_path=precheck, root=ROOT
    )
    report = c4 / "wheel-check-Windows.json"
    report.write_text(
        json.dumps(
            {
                "version": version,
                "build": {
                    "revision": COMMIT_SHA,
                    "dirty": False,
                    "server_sha256": "b" * 64,
                    "wheel_sha256": "c" * 64,
                },
                "browser": False,
                "minimal_install": True,
                "chat_restart": True,
                "numpy_reload": True,
                "studio": True,
                "strict_html_charts": 3,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(release_gate.ReleaseGateError, match="checked different bytes"):
        release_gate.record_manifest(
            dist_dir,
            runner_os="Windows",
            sha=COMMIT_SHA,
            tag=tag,
            precheck_path=precheck,
            wheel_report_path=report,
            out_path=c4 / "manifest-Windows.json",
            root=ROOT,
        )

    # 5. Missing or tampered companion wheel-check or pre-check artifact in manifests_dir is rejected.
    c5 = tmp_path / "missing_wheel_report"
    c5.mkdir()
    staged, manifests, _ = _build_synthetic_release(c5)
    (manifests / "wheel-check-Linux.json").unlink()
    with pytest.raises(release_gate.ReleaseGateError, match="Missing companion wheel qualification report"):
        release_gate.verify_and_promote(
            staged_dir=staged,
            manifests_dir=manifests,
            out_dir=c5 / "dist",
            sha=COMMIT_SHA,
            tag=tag,
            qualify_result="success",
            qualify_sha=COMMIT_SHA,
            build_result="success",
            root=ROOT,
        )

    c5b = tmp_path / "missing_precheck"
    c5b.mkdir()
    staged, manifests, _ = _build_synthetic_release(c5b)
    (manifests / "precheck-Linux.json").unlink()
    with pytest.raises(release_gate.ReleaseGateError, match="Missing companion pre-check snapshot"):
        release_gate.verify_and_promote(
            staged_dir=staged,
            manifests_dir=manifests,
            out_dir=c5b / "dist",
            sha=COMMIT_SHA,
            tag=tag,
            qualify_result="success",
            qualify_sha=COMMIT_SHA,
            build_result="success",
            root=ROOT,
        )

    c5c = tmp_path / "tampered_precheck"
    c5c.mkdir()
    staged, manifests, _ = _build_synthetic_release(c5c)
    p_path = manifests / "precheck-Linux.json"
    p_data = json.loads(p_path.read_text(encoding="utf-8"))
    p_data["files"][0]["sha256"] = "0" * 64
    p_path.write_text(json.dumps(p_data), encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="pre-check snapshot .* digest mismatch"):
        release_gate.verify_and_promote(
            staged_dir=staged,
            manifests_dir=manifests,
            out_dir=c5c / "dist",
            sha=COMMIT_SHA,
            tag=tag,
            qualify_result="success",
            qualify_sha=COMMIT_SHA,
            build_result="success",
            root=ROOT,
        )

    c6 = tmp_path / "manifest_intruder"
    c6.mkdir()
    staged, manifests, _ = _build_synthetic_release(c6)
    (manifests / "python.xml").write_text("<testsuite/>", encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="unexpected file\\(s\\) in manifests"):
        release_gate.verify_and_promote(
            staged_dir=staged,
            manifests_dir=manifests,
            out_dir=c6 / "dist",
            sha=COMMIT_SHA,
            tag=tag,
            qualify_result="success",
            qualify_sha=COMMIT_SHA,
            build_result="success",
            root=ROOT,
        )


def test_bundle_seal_and_snapshot_require_non_empty_names_and_complete_set(tmp_path):
    version = release_gate.project_version(ROOT)
    tag = f"v{version}"

    # Snapshot rejects zero-byte distribution files.
    empty_dist = tmp_path / "empty_file"
    empty_dist.mkdir()
    (empty_dist / f"palier-{version}-py3-none-win_amd64.whl").write_bytes(b"")
    with pytest.raises(release_gate.ReleaseGateError, match="Invalid file size"):
        release_gate.snapshot_distributions(
            empty_dist, runner_os="Windows", sha=COMMIT_SHA, tag=tag, out_path=tmp_path / "p.json", root=ROOT
        )

    valid_records = [
        {"name": f"palier-{version}-py3-none-manylinux_2_28_x86_64.whl", "slot": "manylinux_x86_64", "size": 10, "sha256": "1" * 64},
        {"name": f"palier-{version}-py3-none-manylinux_2_28_aarch64.whl", "slot": "manylinux_aarch64", "size": 10, "sha256": "5" * 64},
        {"name": f"palier-{version}-py3-none-macosx_11_0_arm64.whl", "slot": "macosx", "size": 10, "sha256": "2" * 64},
        {"name": f"palier-{version}-py3-none-win_amd64.whl", "slot": "win_amd64", "size": 10, "sha256": "3" * 64},
        {"name": f"palier-{version}.tar.gz", "slot": "source", "size": 10, "sha256": "4" * 64},
    ]
    assert re.fullmatch(r"[0-9a-f]{64}", release_gate.compute_bundle_seal(valid_records))

    # Empty filename, hidden filename, slash in filename, bool/zero size, or incomplete slots are rejected.
    for bad in (
        [{**valid_records[0], "name": ""}, *valid_records[1:]],
        [{**valid_records[0], "name": ".hidden.whl"}, *valid_records[1:]],
        [{**valid_records[0], "name": "sub/file.whl"}, *valid_records[1:]],
        [{**valid_records[0], "size": True}, *valid_records[1:]],
        [{**valid_records[0], "size": 0}, *valid_records[1:]],
        valid_records[:3],
        [*valid_records[:3], {**valid_records[2], "name": f"palier-{version}-py3-none-win_amd64-dup.whl"}],
    ):
        with pytest.raises(release_gate.ReleaseGateError):
            release_gate.compute_bundle_seal(bad)


def _extract_job_block(workflow_text: str, job_name: str) -> str:
    """Extract a top-level job block from a GitHub Actions YAML file without third-party parsers."""
    lines = workflow_text.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if line == f"  {job_name}:":
            start = idx
            break
    assert start is not None, f"Job {job_name!r} not found"
    end = len(lines)
    for idx in range(start + 1, len(lines)):
        if re.match(r"^  [A-Za-z0-9_-]+:\s*$", lines[idx]):
            end = idx
            break
    return "\n".join(lines[start:end])


def _extract_step_run(job_block: str, step_name: str) -> str:
    """Extract the multiline `run: |` script body for a named step inside a job block."""
    lines = job_block.splitlines()
    found = None
    for idx, line in enumerate(lines):
        if line.strip() == f"- name: {step_name}":
            found = idx
            break
    assert found is not None, f"Step {step_name!r} not found"
    run_idx = None
    for idx in range(found + 1, len(lines)):
        if lines[idx].startswith("      - "):
            break
        if lines[idx].strip() == "run: |":
            run_idx = idx
            break
    assert run_idx is not None, f"Multiline run block for {step_name!r} not found"
    body: list[str] = []
    for line in lines[run_idx + 1 :]:
        if line and not line.startswith("          "):
            break
        body.append(line[10:] if line.startswith("          ") else "")
    return "\n".join(body).strip() + "\n"


@pytest.mark.skipif(not shutil.which("bash") or sys.platform == "win32", reason="requires POSIX bash")
@pytest.mark.parametrize(("workflow", "job", "step"), [
    ("ci", "wheels", "Build and verify an isolated installation"),
    ("release", "build", "Check final distributions and record same-SHA manifest"),
])
def test_wheel_check_arguments_under_nounset(tmp_path, workflow, job, step):
    source = (ROOT / f".github/workflows/{workflow}.yml").read_text(encoding="utf-8")
    script = _extract_step_run(_extract_job_block(source, job), step)
    # A non-Linux runner must also work in Bash 3.2, where an empty array
    # trips nounset. Stub all external work, including installs and uploads.
    stubs = """
        set -eu
        uv() { :; }
        python() {
          if [[ "$1" == tools/native/check_wheel.py ]]; then printf '%s\n' "$@"; fi
        }
    """
    for runner, arch, browser in (
        ("macOS", "ARM64", False),
        ("Windows", "X64", False),
        ("Linux", "X64", True),
        ("Linux-arm64", "ARM64", False),
    ):
        env = {
            "PATH": os.environ["PATH"],
            "RUNNER_TEMP": str(tmp_path),
            "RUNNER_OS": "Linux" if runner.startswith("Linux") else runner,
            "RUNNER_ARCH": arch,
            "RUNNER_KEY": runner,
            "RUN_BROWSER": "true" if browser else "false",
            "GITHUB_SHA": COMMIT_SHA,
            "GITHUB_REF_NAME": "v1.0.1",
        }
        args = subprocess.check_output(["bash", "-c", stubs + script], cwd=tmp_path, env=env, text=True).splitlines()
        assert args[:3] == ["tools/native/check_wheel.py", "dist/*.whl", "--report"]
        assert args[3].endswith(f"wheel-check-{runner}.json" if workflow == "release" else "dist/wheel.json")
        assert args[4:] == (["--browser"] if browser else [])


def test_workflow_shell_seal_checks_reject_mutations_after_promote_and_before_publish(tmp_path):
    """Interval 2 & publish: replay exact bash verification steps from release.yml on real 1-byte mutations."""
    if sys.platform == "win32" or not shutil.which("bash") or not shutil.which("sha256sum"):
        pytest.skip("stage and publish jobs run on Ubuntu Linux with bash and sha256sum")

    version = release_gate.project_version(ROOT)
    tag = f"v{version}"
    sdist_a, sdist_b = _make_valid_sdist_pair(version)
    sdist_name = f"palier-{version}.tar.gz"
    win_name = f"palier-{version}-py3-none-win_amd64.whl"

    rel_text = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    stage_verify_cmd = _extract_step_run(
        _extract_job_block(rel_text, "stage"),
        "Verify dist/ against the approved promotion seal before upload",
    )
    publish_verify_cmd = _extract_step_run(
        _extract_job_block(rel_text, "publish"),
        "Require the exact files and bytes approved by stage",
    )

    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    staged, manifests, _ = _build_synthetic_release(seed_dir, sdist_bytes=sdist_a)
    stage_dir = tmp_path / "stage-run"
    stage_dir.mkdir()
    seal_file = tmp_path / "release-seal.sha256"
    promote_proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools/native/release_gate.py"),
            "promote",
            "--staged",
            str(staged),
            "--manifests",
            str(manifests),
            "--out",
            str(stage_dir / "dist"),
            "--sha",
            COMMIT_SHA,
            "--tag",
            tag,
            "--qualify-result",
            "success",
            "--qualify-sha",
            COMMIT_SHA,
            "--build-result",
            "success",
            "--seal-out",
            str(seal_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert promote_proc.returncode == 0, promote_proc.stderr
    approved_digest = seal_file.read_text(encoding="utf-8").strip()

    def run_shell_check(cmd: str, workdir: Path, expected: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", cmd],
            cwd=workdir,
            env={**os.environ, "EXPECTED": expected},
            capture_output=True,
            text=True,
            check=False,
        )

    # Nominal untouched dist/ passes BOTH pre-upload (stage) and publish verification against promote's seal.
    assert run_shell_check(stage_verify_cmd, stage_dir, approved_digest).returncode == 0
    assert run_shell_check(publish_verify_cmd, stage_dir, approved_digest).returncode == 0

    # Interval 2: 1-byte gzip mutation AFTER promote and BEFORE upload is rejected by stage AND publish.
    mut_sdist = tmp_path / "mut-sdist-after-promote"
    shutil.copytree(stage_dir / "dist", mut_sdist / "dist")
    (mut_sdist / "dist" / sdist_name).write_bytes(sdist_b)
    assert run_shell_check(stage_verify_cmd, mut_sdist, approved_digest).returncode != 0
    assert run_shell_check(publish_verify_cmd, mut_sdist, approved_digest).returncode != 0

    # 1-byte wheel mutation AFTER promote and BEFORE upload is rejected by stage AND publish.
    mut_wheel = tmp_path / "mut-wheel-after-promote"
    shutil.copytree(stage_dir / "dist", mut_wheel / "dist")
    raw = bytearray((mut_wheel / "dist" / win_name).read_bytes())
    raw[-1] ^= 0x01
    (mut_wheel / "dist" / win_name).write_bytes(bytes(raw))
    assert run_shell_check(stage_verify_cmd, mut_wheel, approved_digest).returncode != 0
    assert run_shell_check(publish_verify_cmd, mut_wheel, approved_digest).returncode != 0

    # Negative bundle integrity cases: empty/bad digest, missing file, hidden intruder, rename,
    # symlink, directory, zero-byte file, and incomplete 4-slot set (even with matching digest!).
    assert run_shell_check(publish_verify_cmd, stage_dir, "").returncode != 0
    assert run_shell_check(publish_verify_cmd, stage_dir, "not-a-sha256").returncode != 0
    assert run_shell_check(publish_verify_cmd, stage_dir, "0" * 64).returncode != 0

    for case_name in ("missing", "hidden", "rename", "symlink", "subdir", "zero_byte", "incomplete_slots"):
        cdir = tmp_path / f"pub-{case_name}"
        shutil.copytree(stage_dir / "dist", cdir / "dist")
        expected = approved_digest
        if case_name == "missing":
            (cdir / "dist" / win_name).unlink()
        elif case_name == "hidden":
            (cdir / "dist" / ".hidden").write_bytes(b"x")
        elif case_name == "rename":
            (cdir / "dist" / win_name).rename(cdir / "dist" / "renamed.whl")
        elif case_name == "symlink":
            target = cdir / "dist" / win_name
            target.unlink()
            target.symlink_to(stage_dir / "dist" / win_name)
        elif case_name == "subdir":
            (cdir / "dist" / win_name).unlink()
            (cdir / "dist" / win_name).mkdir()
        elif case_name == "zero_byte":
            (cdir / "dist" / win_name).write_bytes(b"")
        elif case_name == "incomplete_slots":
            # Replace macOS wheel with a second manylinux wheel AND even supply its matching sha256sum digest.
            mac = cdir / "dist" / f"palier-{version}-py3-none-macosx_11_0_arm64.whl"
            mac.rename(cdir / "dist" / f"palier-{version}-py3-none-manylinux_2_31_x86_64.whl")
            expected = subprocess.check_output(
                ["bash", "-c", "export LC_ALL=C; sha256sum dist/* | sha256sum | cut -d' ' -f1"],
                cwd=cdir,
                text=True,
            ).strip()
        assert run_shell_check(stage_verify_cmd, cdir, expected).returncode != 0, case_name
        assert run_shell_check(publish_verify_cmd, cdir, expected).returncode != 0, case_name


def test_workflows_enforce_same_sha_qualification_and_explicit_artifact_selection():
    """Verify ci.yml and release.yml wire precheck, gate, approved seal, OIDC isolation, and artifact scoping."""
    ci_text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    rel_text = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")

    # ci.yml: reusable workflow_call with release_check switch, tested_sha output, no global PYTHONUTF8=1.
    assert "workflow_call:" in ci_text
    assert "release_check:" in ci_text
    assert "tested_sha:" in ci_text
    assert "PYTHONUTF8" not in ci_text
    wheels_job = _extract_job_block(ci_text, "wheels")
    assert "!inputs.release_check" in wheels_job
    verdict_job = _extract_job_block(ci_text, "qualify_verdict")
    assert "github.event_name" not in verdict_job + wheels_job
    assert "inputs.release_check &&" in verdict_job
    assert "needs: [test, compatibility]" in verdict_job
    for job in ("test", "compatibility"):
        assert f"needs.{job}.result == 'success'" in verdict_job

    # release.yml: tag-only trigger, non-cancelling concurrency, minimal top-level permissions.
    assert "tags: ['v[0-9]*']" in rel_text
    assert "workflow_dispatch:" not in rel_text
    assert "cancel-in-progress: false" in rel_text
    header = rel_text.split("\njobs:", 1)[0]
    assert "id-token: write" not in header

    # qualify job reuses ci.yml on the same SHA without building duplicate CI wheels.
    qualify_job = _extract_job_block(rel_text, "qualify")
    assert "uses: ./.github/workflows/ci.yml" in qualify_job
    assert "release_check: true" in qualify_job
    assert "id-token: write" not in qualify_job

    # build job captures pre-check snapshot AFTER auditwheel and BEFORE twine/notices/check_wheel, then binds record.
    build_job = _extract_job_block(rel_text, "build")
    assert "id-token: write" not in build_job
    assert "--default-toolchain 1.95.0" in build_job
    snap_pos = build_job.index("tools/native/release_gate.py snapshot")
    audit_pos = build_job.index("auditwheel repair")
    twine_pos = build_job.index("twine check --strict")
    notices_pos = build_job.index("tools/native/third_party_notices.py --check-wheel dist/*.whl")
    check_pos = build_job.index("tools/native/check_wheel.py dist/*.whl")
    record_pos = build_job.index("tools/native/release_gate.py record")
    assert audit_pos < snap_pos < twine_pos < notices_pos < check_pos < record_pos
    assert "--precheck " in build_job
    assert "precheck-${{ matrix.key }}.json" in build_job
    assert "name: release-wheel-${{ matrix.key }}" in build_job
    assert "name: release-source" in build_job
    assert "name: release-manifest-${{ matrix.key }}" in build_job
    assert "manylinux_2_28_aarch64" in build_job

    # stage job depends on both qualify & build, verifies same-SHA result, selects only release-* artifacts,
    # derives the seal exclusively from promote's approved records, verifies dist/ before upload, never rebuilds.
    stage_job = _extract_job_block(rel_text, "stage")
    assert "needs: [qualify, build]" in stage_job
    assert "needs.qualify.result == 'success'" in stage_job
    assert "needs.build.result == 'success'" in stage_job
    assert "needs.qualify.outputs.tested_sha == github.sha" in stage_job
    assert "id-token: write" not in stage_job
    assert "build_wheel.py" not in stage_job and "uv build" not in stage_job
    assert "digest: ${{ steps.promote.outputs.digest }}" in stage_job
    assert "bundle: ${{ steps.promote.outputs.bundle }}" in stage_job
    assert "id: seal" not in stage_job

    # Every download-artifact step in stage must explicitly scope name: or pattern: (never download-all).
    dl_blocks = re.split(r"(?=\n      - )", stage_job)
    dl_steps = [block for block in dl_blocks if "actions/download-artifact@" in block]
    assert len(dl_steps) == 3, f"Expected 3 scoped download steps, found {len(dl_steps)}"
    for step in dl_steps:
        assert ("pattern: release-wheel-*" in step) or ("name: release-source" in step) or (
            "pattern: release-manifest-*" in step
        ), f"Unscoped or non-release download step: {step}"
    assert "tests-" not in stage_job

    promote_pos = stage_job.index("release_gate.py promote")
    seal_out_pos = stage_job.index("--seal-out")
    preupload_pos = stage_job.index("EXPECTED: ${{ steps.promote.outputs.digest }}")
    upload_pos = stage_job.index("actions/upload-artifact@")
    assert promote_pos < seal_out_pos < preupload_pos < upload_pos
    assert "name: ${{ steps.promote.outputs.bundle }}" in stage_job

    # publish job runs without checkout or project code, holds the sole id-token: write, and re-verifies the seal.
    publish_job = _extract_job_block(rel_text, "publish")
    assert "needs: stage" in publish_job and "needs.stage.result == 'success'" in publish_job
    assert "needs.stage.outputs.digest != ''" in publish_job
    assert "needs.stage.outputs.bundle != ''" in publish_job
    assert "id-token: write" in publish_job and rel_text.count("id-token: write") == 1
    assert "actions/checkout" not in publish_job and "python " not in publish_job
    assert "uv build" not in publish_job and "build_wheel.py" not in publish_job
    assert publish_job.count("actions/download-artifact@") == 1
    assert "name: ${{ needs.stage.outputs.bundle }}" in publish_job
    assert "EXPECTED: ${{ needs.stage.outputs.digest }}" in publish_job
    assert 'test "$digest" = "$EXPECTED"' in publish_job
    gate_pos = publish_job.index('sha256sum "${files[@]}"')
    pypi_pos = publish_job.index("pypa/gh-action-pypi-publish@release/v1")
    assert gate_pos < pypi_pos


def test_workflow_artifact_patterns_select_only_release_files_from_mixed_pool(tmp_path):
    """Simulate a run containing both CI test/wheel artifacts and release-* artifacts."""
    import fnmatch

    version = release_gate.project_version(ROOT)
    tag = f"v{version}"
    rel_text = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    stage_job = _extract_job_block(rel_text, "stage")

    # Build a valid synthetic release and wrap each runner output into simulated GitHub Actions artifacts.
    src_root = tmp_path / "source"
    src_root.mkdir()
    staged_src, manifests_src, _ = _build_synthetic_release(src_root)
    artifact_pool: dict[str, dict[str, bytes]] = {
        "tests-ubuntu-latest": {"python.xml": b"<xml/>", "browser.json": b"{}", "load.json": b"{}"},
        "tests-macos-latest": {"python.xml": b"<xml/>", "load.json": b"{}"},
        "tests-windows-latest": {"python.xml": b"<xml/>", "load.json": b"{}"},
        "wheel-ubuntu-latest": {f"palier-{version}-py3-none-linux_x86_64.whl": b"ci-wheel", "wheel.json": b"{}"},
        "release-wheel-Linux": {
            f"palier-{version}-py3-none-manylinux_2_28_x86_64.whl": (
                staged_src / f"palier-{version}-py3-none-manylinux_2_28_x86_64.whl"
            ).read_bytes()
        },
        "release-wheel-Linux-arm64": {
            f"palier-{version}-py3-none-manylinux_2_28_aarch64.whl": (
                staged_src / f"palier-{version}-py3-none-manylinux_2_28_aarch64.whl"
            ).read_bytes()
        },
        "release-wheel-macOS": {
            f"palier-{version}-py3-none-macosx_11_0_arm64.whl": (
                staged_src / f"palier-{version}-py3-none-macosx_11_0_arm64.whl"
            ).read_bytes()
        },
        "release-wheel-Windows": {
            f"palier-{version}-py3-none-win_amd64.whl": (
                staged_src / f"palier-{version}-py3-none-win_amd64.whl"
            ).read_bytes()
        },
        "release-source": {
            f"palier-{version}.tar.gz": (staged_src / f"palier-{version}.tar.gz").read_bytes()
        },
    }
    for runner_os in release_gate.REQUIRED_RUNNERS:
        artifact_pool[f"release-manifest-{runner_os}"] = {
            f"precheck-{runner_os}.json": (manifests_src / f"precheck-{runner_os}.json").read_bytes(),
            f"manifest-{runner_os}.json": (manifests_src / f"manifest-{runner_os}.json").read_bytes(),
            f"wheel-check-{runner_os}.json": (manifests_src / f"wheel-check-{runner_os}.json").read_bytes(),
        }

    # Replay the exact pattern/name selectors declared in stage.
    dist_staging = tmp_path / "sim-staged"
    manifest_staging = tmp_path / "sim-manifests"
    dist_staging.mkdir()
    manifest_staging.mkdir()
    dl_blocks = [b for b in re.split(r"(?=\n      - )", stage_job) if "actions/download-artifact@" in b]
    for block in dl_blocks:
        with_block = block.split("with:", 1)[1]
        pat_match = re.search(r"(?m)^\s+pattern:\s*(\S+)", with_block)
        name_match = re.search(r"(?m)^\s+name:\s*(\S+)", with_block)
        target_dir = manifest_staging if "release-staged/manifests" in with_block else dist_staging
        for art_name, files in artifact_pool.items():
            matched = (pat_match and fnmatch.fnmatch(art_name, pat_match.group(1))) or (
                name_match and art_name == name_match.group(1)
            )
            if matched:
                for fname, payload in files.items():
                    (target_dir / fname).write_bytes(payload)

    # Promote from simulated download directories: only the 4 release files reach dist/.
    out_dir = tmp_path / "dist"
    summary = release_gate.verify_and_promote(
        staged_dir=dist_staging,
        manifests_dir=manifest_staging,
        out_dir=out_dir,
        sha=COMMIT_SHA,
        tag=tag,
        qualify_result="success",
        qualify_sha=COMMIT_SHA,
        build_result="success",
        root=ROOT,
    )
    assert len(summary["distributions"]) == 5
    assert sorted(p.name for p in out_dir.iterdir()) == sorted(
        [
            f"palier-{version}-py3-none-manylinux_2_28_x86_64.whl",
            f"palier-{version}-py3-none-manylinux_2_28_aarch64.whl",
            f"palier-{version}-py3-none-macosx_11_0_arm64.whl",
            f"palier-{version}-py3-none-win_amd64.whl",
            f"palier-{version}.tar.gz",
        ]
    )

    # Refuses promotion if dist/ already contains stale files (e.g. a previous local build).
    stale_out = tmp_path / "stale-dist"
    stale_out.mkdir()
    (stale_out / "palier-1.0.0.tar.gz").write_bytes(b"stale")
    with pytest.raises(release_gate.ReleaseGateError, match="non-empty output directory"):
        release_gate.verify_and_promote(
            staged_dir=dist_staging,
            manifests_dir=manifest_staging,
            out_dir=stale_out,
            sha=COMMIT_SHA,
            tag=tag,
            qualify_result="success",
            qualify_sha=COMMIT_SHA,
            build_result="success",
            root=ROOT,
        )

    # Refuses promotion if a companion wheel-check report is tampered after record.
    tampered_report = manifest_staging / "wheel-check-macOS.json"
    bad_data = json.loads(tampered_report.read_text(encoding="utf-8"))
    bad_data["build"]["wheel_sha256"] = "0" * 64
    tampered_report.write_text(json.dumps(bad_data), encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="checked different bytes"):
        release_gate.verify_and_promote(
            staged_dir=dist_staging,
            manifests_dir=manifest_staging,
            out_dir=tmp_path / "dist-after-tamper",
            sha=COMMIT_SHA,
            tag=tag,
            qualify_result="success",
            qualify_sha=COMMIT_SHA,
            build_result="success",
            root=ROOT,
        )
    assert not (tmp_path / "dist-after-tamper").exists()


@pytest.mark.parametrize(
    "field,bad",
    [("revision", None), ("dirty", None), ("dirty", True), ("server_sha256", "d" * 64)],
)
def test_missing_or_changed_build_provenance_is_not_a_qualification(tmp_path, field, bad):
    staged, manifests, _ = _build_synthetic_release(tmp_path)
    path = manifests / "wheel-check-macOS.json"
    report = json.loads(path.read_text(encoding="utf-8"))
    report["build"][field] = bad
    path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError):
        release_gate.verify_and_promote(
            staged_dir=staged,
            manifests_dir=manifests,
            out_dir=None,
            sha=COMMIT_SHA,
            tag=f"v{release_gate.project_version(ROOT)}",
            qualify_result="success",
            qualify_sha=COMMIT_SHA,
            build_result="success",
            dry_run=True,
        )
