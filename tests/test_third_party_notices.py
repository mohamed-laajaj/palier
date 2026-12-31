"""Third-party notices and target-filtered wheel inventory concordance with Cargo.lock."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from palier.cli import SERVER as SERVER_NAME

import hatch_build
from tools.native import third_party_notices as tpn

ROOT = Path(__file__).resolve().parents[1]


def _server_binary() -> Path | None:
    env_bin = os.environ.get("PALIER_SERVER") or os.environ.get("PALIER_PREBUILT_SERVER")
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    built = ROOT / "server" / "target" / "release" / SERVER_NAME
    if built.is_file() and os.access(built, os.X_OK):
        return built
    return None


def test_committed_notices_match_locked_digests_and_exclude_build_tools():
    assert tpn.main(["--check", "--no-cargo"]) == 0
    inv = json.loads(tpn.LOCK_INVENTORY.read_text(encoding="utf-8"))
    notices = tpn.NOTICES_TXT.read_text(encoding="utf-8")

    # Required notices: Apache Arrow NOTICE.txt, ring/untrusted/matchit, Tokio MIT, Geist OFL.
    for required in ("Apache Arrow", "compact-thrift", "tokio 1.55.1", "axum 0.8.9", "ring 0.17.14", "matchit 0.8.4", "OFL-1.1"):
        assert required in notices

    # Build tools & proc-macros must never appear in distributed target crate lists.
    forbidden = {"cc", "autocfg", "syn", "quote", "proc-macro2", "tokio-macros", "serde_derive", "wasm-bindgen"}
    for target, ids in inv["targets"].items():
        names = {cid.split("@", 1)[0] for cid in ids}
        assert not (forbidden & names), f"{target} included build-only crates: {forbidden & names}"
        assert {"tokio", "axum", "hyper", "arrow-array", "ring", "untrusted", "matchit"} <= names

    # Target isolation: OS-specific crates stay strictly on their own platforms.
    mac_names = {cid.split("@", 1)[0] for cid in inv["targets"]["aarch64-apple-darwin"]}
    lin_names = {cid.split("@", 1)[0] for cid in inv["targets"]["x86_64-unknown-linux-gnu"]}
    win_names = {cid.split("@", 1)[0] for cid in inv["targets"]["x86_64-pc-windows-msvc"]}
    assert "core-foundation-sys" in mac_names and "core-foundation-sys" not in lin_names and "core-foundation-sys" not in win_names
    assert "windows-sys" in win_names and "windows-sys" not in mac_names and "windows-sys" not in lin_names
    assert "libc" in mac_names and "libc" in lin_names and "libc" not in win_names


def test_cargo_offline_concordance_across_all_targets():
    if shutil.which("cargo") is None:
        pytest.skip("cargo not installed")
    probe = subprocess.run(
        ["cargo", "metadata", "--manifest-path", str(ROOT / "server/Cargo.toml"), "--locked", "--offline", "--format-version", "1"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        pytest.skip("offline cargo metadata unavailable")
    assert tpn.main(["--check"]) == 0


def test_hatch_build_slices_inventory_per_target_and_detects_lock_drift(tmp_path: Path):
    fake_bin = tmp_path / "palier-server"
    fake_bin.write_bytes(b"synthetic-binary")
    for tag, expected_target, must_have, must_not_have in (
        ("macosx_11_0_arm64", "aarch64-apple-darwin", "core-foundation-sys", "windows-sys"),
        ("manylinux_2_28_x86_64", "x86_64-unknown-linux-gnu", "libc", "core-foundation-sys"),
        ("musllinux_1_2_aarch64", "aarch64-unknown-linux-musl", "libc", "windows-sys"),
        ("win_amd64", "x86_64-pc-windows-msvc", "windows-sys", "libc"),
    ):
        sliced = hatch_build._build_wheel_inventory(ROOT, fake_bin, "palier-server", tag)
        names = {c["name"] for c in sliced["crates"]}
        assert sliced["target"] == expected_target
        assert sliced["crate_count"] == len(sliced["crates"])
        assert must_have in names and must_not_have not in names
        assert "cc" not in names and "tokio-macros" not in names

    # Mutated Cargo.lock must be rejected loudly rather than shipping a stale inventory.
    stale_root = tmp_path / "stale"
    (stale_root / "python/palier/notices").mkdir(parents=True)
    (stale_root / "server").mkdir(parents=True)
    shutil.copyfile(tpn.LOCK_INVENTORY, stale_root / "python/palier/notices/lock-inventory.json")
    (stale_root / "server/Cargo.lock").write_text("# drifted\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="out of sync"):
        hatch_build._build_wheel_inventory(stale_root, fake_bin, "palier-server", "manylinux_2_28_x86_64")


def test_built_wheel_ships_binary_licenses_notices_and_target_inventory(tmp_path: Path):
    binary = _server_binary()
    hatchling = shutil.which("hatchling")
    if binary is None or hatchling is None:
        pytest.skip("requires palier-server binary and hatchling")
    env = {**os.environ, "PALIER_PREBUILT_SERVER": str(binary)}
    res = subprocess.run(
        [hatchling, "build", "-t", "wheel", "-d", str(tmp_path)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    (wheel,) = tmp_path.glob("*.whl")
    summary = tpn.verify_wheel(wheel, root=ROOT)
    assert summary["crate_count"] >= 100
    assert summary["cargo_lock_sha256"] == tpn.sha256_file(ROOT / "server/Cargo.lock")
