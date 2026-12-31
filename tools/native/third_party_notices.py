"""Generate and verify target-aware third-party notices and inventory from locked Cargo inputs."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
NOTICES_DIR = ROOT / "python" / "palier" / "notices"
LOCK_INVENTORY = NOTICES_DIR / "lock-inventory.json"
NOTICES_TXT = NOTICES_DIR / "THIRD_PARTY_NOTICES.txt"
CARGO_TOML = ROOT / "server" / "Cargo.toml"
CARGO_LOCK = ROOT / "server" / "Cargo.lock"
OFL_PATH = ROOT / "server" / "web" / "fonts" / "OFL.txt"

TARGETS: tuple[str, ...] = (
    "aarch64-apple-darwin",
    "x86_64-apple-darwin",
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
    "x86_64-unknown-linux-musl",
    "aarch64-unknown-linux-musl",
    "x86_64-pc-windows-msvc",
)

MIT_STANDARD_TEXT = """Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE."""


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _cargo_metadata(root: Path) -> dict[str, Any]:
    out = subprocess.check_output(
        [
            "cargo",
            "metadata",
            "--manifest-path",
            str(root / "server" / "Cargo.toml"),
            "--locked",
            "--offline",
            "--format-version",
            "1",
        ],
        text=True,
    )
    return json.loads(out)


def _linked_crates_for_target(root: Path, target: str) -> list[tuple[str, str]]:
    """Return the resolved runtime dependencies of palier-server for one target (excluding build/dev/proc-macro)."""
    out = subprocess.check_output(
        [
            "cargo",
            "tree",
            "--manifest-path",
            str(root / "server" / "Cargo.toml"),
            "--locked",
            "--offline",
            "--edges",
            "no-build,no-dev,no-proc-macro",
            "--target",
            target,
            "--prefix",
            "none",
            "--format",
            "{p}",
        ],
        text=True,
    )
    found: set[tuple[str, str]] = set()
    for line in out.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0] != "palier-server":
            found.add((parts[0], parts[1].lstrip("v")))
    return sorted(found)


def _find_crate_files(crate_dir: Path) -> tuple[list[str], list[str]]:
    if not crate_dir.is_dir():
        return [], []
    license_files: list[str] = []
    notice_files: list[str] = []
    for entry in sorted(crate_dir.iterdir(), key=lambda p: p.name):
        if not entry.is_file():
            continue
        upper = entry.name.upper()
        if "NOTICE" in upper:
            notice_files.append(entry.name)
        elif any(tok in upper for tok in ("LICENSE", "LICENCE", "COPYING", "COPYRIGHT", "UNLICENSE")):
            license_files.append(entry.name)
    return license_files, notice_files


def _extract_copyright_lines(crate_dir: Path, license_files: list[str]) -> list[str]:
    lines: list[str] = []
    for fname in license_files:
        text = (crate_dir / fname).read_text(encoding="utf-8", errors="replace")
        for raw in text.splitlines():
            stripped = raw.strip().lstrip("/").strip()
            if stripped.lower().startswith("copyright") and stripped not in lines:
                lines.append(stripped)
    return lines


def build_inventory_and_notices(root: Path = ROOT) -> tuple[dict[str, Any], str]:
    meta = _cargo_metadata(root)
    pkgs_by_nv = {(p["name"], p["version"]): p for p in meta["packages"] if p["name"] != "palier-server"}

    target_map: dict[str, list[str]] = {}
    crate_targets: dict[tuple[str, str], list[str]] = {}
    for target in TARGETS:
        linked = _linked_crates_for_target(root, target)
        target_map[target] = [f"{n}@{v}" for n, v in linked]
        for key in linked:
            crate_targets.setdefault(key, []).append(target)

    linked_union = sorted(crate_targets)
    excluded = sorted(set(pkgs_by_nv) - set(linked_union))

    crates_entries: list[dict[str, Any]] = []
    upstream_notices: dict[str, list[str]] = {}
    special_texts: dict[tuple[str, str], list[tuple[str, str]]] = {}
    mit_copyrights: list[tuple[str, str, list[str]]] = []

    for name, version in linked_union:
        pkg = pkgs_by_nv[(name, version)]
        lic_expr = pkg.get("license") or pkg.get("license_file") or "UNKNOWN"
        repo = pkg.get("repository") or ""
        crate_dir = Path(pkg["manifest_path"]).parent
        lfiles, nfiles = _find_crate_files(crate_dir)
        targets_for_crate = crate_targets[(name, version)]
        crates_entries.append(
            {
                "id": f"{name}@{version}",
                "name": name,
                "version": version,
                "license": lic_expr,
                "repository": repo,
                "targets": targets_for_crate,
                "license_files": lfiles,
                "notice_files": nfiles,
            }
        )
        for nf in nfiles:
            txt = (crate_dir / nf).read_text(encoding="utf-8", errors="replace").strip()
            upstream_notices.setdefault(txt, []).append(f"{name} {version}")
        if name in ("ring", "untrusted", "matchit"):
            collected: list[tuple[str, str]] = []
            for lf in lfiles:
                if lf == "LICENSE-BoringSSL":
                    continue  # Apache-2.0 text covered by LICENSE; summary in ring/LICENSE
                collected.append((lf, (crate_dir / lf).read_text(encoding="utf-8", errors="replace").strip()))
            special_texts[(name, version)] = collected
        if "MIT" in lic_expr and name not in ("ring", "untrusted", "matchit"):
            mit_copyrights.append((name, version, _extract_copyright_lines(crate_dir, lfiles)))

    fonts_dir = root / "server" / "web" / "fonts"
    bundled_assets = [
        {
            "name": "Geist (sans-serif font)",
            "path": "palier/web/fonts/geist.woff2",
            "license": "OFL-1.1",
            "notice_file": "palier/web/fonts/OFL.txt",
            "sha256": sha256_file(fonts_dir / "geist.woff2"),
        },
        {
            "name": "Geist Mono (monospace font)",
            "path": "palier/web/fonts/geist-mono.woff2",
            "license": "OFL-1.1",
            "notice_file": "palier/web/fonts/OFL.txt",
            "sha256": sha256_file(fonts_dir / "geist-mono.woff2"),
        },
    ]

    inventory: dict[str, Any] = {
        "schema": "palier-third-party-inventory/v1",
        "cargo_toml_sha256": sha256_file(root / "server" / "Cargo.toml"),
        "cargo_lock_sha256": sha256_file(root / "server" / "Cargo.lock"),
        "ofl_sha256": sha256_file(fonts_dir / "OFL.txt"),
        "bundled_assets": bundled_assets,
        "targets": target_map,
        "excluded_non_distributed_count": len(excluded),
        "excluded_non_distributed": [f"{n}@{v}" for n, v in excluded],
        "crates": crates_entries,
    }

    # Build human-readable factual THIRD_PARTY_NOTICES.txt
    out: list[str] = [
        "PALIER — THIRD-PARTY COMPONENTS AND NOTICES",
        "===========================================",
        "",
        "This file records factual attribution and upstream license/notice texts for",
        "third-party components distributed inside Palier native wheels (the compiled",
        "`palier-server` binary and bundled font assets). Build-only scripts,",
        "compile-time procedural macros, dev dependencies, and crates linked only on",
        "other targets are excluded from per-target wheel inventories.",
        "",
        f"Locked source reference: server/Cargo.lock (SHA-256: {inventory['cargo_lock_sha256']})",
        "Per-target machine inventory inside wheels: palier/notices/third-party-inventory.json",
        "Project license: Apache-2.0 (see LICENSE).",
        "Note: This inventory is a factual technical provenance record, not legal advice.",
        "",
        "---------------------------------------------------------------------------",
        "1. BUNDLED FONT ASSETS",
        "---------------------------------------------------------------------------",
        "- Geist (`palier/web/fonts/geist.woff2`) and Geist Mono (`palier/web/fonts/geist-mono.woff2`)",
        "  License: SIL Open Font License 1.1 (OFL-1.1)",
        "  Full license text distributed in `palier/web/fonts/OFL.txt` and `.dist-info/licenses/server/web/fonts/OFL.txt`.",
        "",
        "---------------------------------------------------------------------------",
        "2. UPSTREAM APACHE-2.0 NOTICE FILES (PROPAGATED VERBATIM)",
        "---------------------------------------------------------------------------",
    ]
    for notice_text, owners in sorted(upstream_notices.items(), key=lambda kv: kv[1][0]):
        out.append(f"Components ({len(owners)}): {', '.join(owners)}")
        out.append("")
        out.append(notice_text)
        out.append("")

    out.extend(
        [
            "---------------------------------------------------------------------------",
            "3. ADDITIONAL VERBATIM LICENSES (ISC / BSD-3-CLAUSE / MULTI-LICENSE)",
            "---------------------------------------------------------------------------",
        ]
    )
    for (name, version), files in sorted(special_texts.items()):
        out.append(f"### {name} {version}")
        for fname, text in files:
            out.append(f"[{fname}]")
            out.append(text)
            out.append("")

    out.extend(
        [
            "---------------------------------------------------------------------------",
            "4. MIT-LICENSED RUST DEPENDENCIES (STANDARD MIT TEXT + COPYRIGHTS)",
            "---------------------------------------------------------------------------",
            MIT_STANDARD_TEXT,
            "",
            "Copyright lines recorded from locked crate license files:",
        ]
    )
    for name, version, copyrights in mit_copyrights:
        if copyrights:
            out.append(f"- {name} {version}: {' ; '.join(copyrights)}")
        else:
            out.append(f"- {name} {version}: (no explicit copyright line in crate license file)")
    out.append("")

    out.extend(
        [
            "---------------------------------------------------------------------------",
            "5. RUNTIME DEPENDENCIES BY CARGO TARGET (EXCLUDING BUILD / PROC-MACRO TOOLS)",
            "---------------------------------------------------------------------------",
        ]
    )
    all_target_set = set(TARGETS)
    for entry in crates_entries:
        tset = set(entry["targets"])
        if tset == all_target_set:
            scope = "all"
        else:
            tags = []
            if any("apple-darwin" in t for t in tset):
                tags.append("macos")
            if any("linux" in t for t in tset):
                tags.append("linux")
            if any("windows" in t for t in tset):
                tags.append("windows")
            scope = ",".join(tags)
        out.append(f"- {entry['name']} {entry['version']} | {entry['license']} | targets={scope}")
    out.append("")
    return inventory, "\n".join(out)


def verify_wheel(wheel: Path, root: Path = ROOT) -> dict[str, Any]:
    """Check that a built wheel ships binary, expected licenses, notices, and target-matched inventory."""
    lock_inv = json.loads((root / "python" / "palier" / "notices" / "lock-inventory.json").read_text(encoding="utf-8"))
    expected_lock_sha = sha256_file(root / "server" / "Cargo.lock")
    if lock_inv["cargo_lock_sha256"] != expected_lock_sha:
        raise RuntimeError("lock-inventory.json does not match server/Cargo.lock SHA-256.")

    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
        if "palier/notices/lock-inventory.json" in names:
            raise RuntimeError("Wheel must not ship unfiltered multi-target lock-inventory.json.")
        for suffix in (
            ".dist-info/licenses/LICENSE",
            ".dist-info/licenses/server/web/fonts/OFL.txt",
            ".dist-info/licenses/python/palier/notices/THIRD_PARTY_NOTICES.txt",
        ):
            if not any(n.endswith(suffix) for n in names):
                raise RuntimeError(f"Wheel is missing license file ending with {suffix}")
        for required in (
            "palier/web/fonts/OFL.txt",
            "palier/web/fonts/geist.woff2",
            "palier/web/fonts/geist-mono.woff2",
            "palier/notices/THIRD_PARTY_NOTICES.txt",
            "palier/notices/third-party-inventory.json",
        ):
            if required not in names:
                raise RuntimeError(f"Wheel is missing {required}")

        wheel_inv = json.loads(zf.read("palier/notices/third-party-inventory.json").decode("utf-8"))
        binary_path = wheel_inv["binary"]
        if binary_path not in names:
            raise RuntimeError(f"Inventory binary {binary_path!r} not found in wheel.")
        actual_bin_sha = hashlib.sha256(zf.read(binary_path)).hexdigest()
        if actual_bin_sha != wheel_inv["binary_sha256"]:
            raise RuntimeError("Wheel binary SHA-256 disagrees with third-party-inventory.json.")
        if wheel_inv["cargo_lock_sha256"] != expected_lock_sha:
            raise RuntimeError("Wheel inventory Cargo.lock SHA-256 disagrees with server/Cargo.lock.")

        target = wheel_inv["target"]
        if target not in lock_inv["targets"]:
            raise RuntimeError(f"Unexpected inventory target: {target!r}")
        expected_ids = lock_inv["targets"][target]
        actual_ids = [c["id"] for c in wheel_inv["crates"]]
        if actual_ids != expected_ids:
            raise RuntimeError(f"Wheel inventory crates disagree with locked target {target}.")
        excluded = set(lock_inv["excluded_non_distributed"])
        if excluded.intersection(actual_ids):
            raise RuntimeError("Wheel inventory contains excluded build/proc-macro crates.")
        notices_text = zf.read("palier/notices/THIRD_PARTY_NOTICES.txt").decode("utf-8")
        for needle in ("Apache Arrow", "compact-thrift", "tokio 1.55.1", "ring 0.17.14", "OFL-1.1"):
            if needle not in notices_text:
                raise RuntimeError(f"THIRD_PARTY_NOTICES.txt is missing expected entry {needle!r}")
    return {
        "wheel": wheel.name,
        "target": target,
        "crate_count": len(actual_ids),
        "binary_sha256": actual_bin_sha,
        "cargo_lock_sha256": expected_lock_sha,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Regenerate committed inventory and notices")
    parser.add_argument("--check", action="store_true", help="Verify committed inventory and notices match Cargo.lock")
    parser.add_argument("--no-cargo", action="store_true", help="Only verify SHA-256 digests without invoking cargo")
    parser.add_argument("--check-wheel", type=Path, default=None, help="Verify a built wheel archive")
    args = parser.parse_args(argv)

    if args.check_wheel is not None:
        summary = verify_wheel(args.check_wheel.resolve(strict=True))
        print(json.dumps(summary, indent=2))
        return 0

    if args.write:
        inventory, notices = build_inventory_and_notices(ROOT)
        NOTICES_DIR.mkdir(parents=True, exist_ok=True)
        LOCK_INVENTORY.write_text(json.dumps(inventory, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        NOTICES_TXT.write_text(notices, encoding="utf-8")
        print(f"Wrote {LOCK_INVENTORY.relative_to(ROOT)} ({len(inventory['crates'])} union crates) and {NOTICES_TXT.relative_to(ROOT)}")
        return 0

    if args.check:
        if not LOCK_INVENTORY.is_file() or not NOTICES_TXT.is_file():
            print("Missing committed notice/inventory files.", file=sys.stderr)
            return 1
        committed = json.loads(LOCK_INVENTORY.read_text(encoding="utf-8"))
        if committed.get("cargo_lock_sha256") != sha256_file(CARGO_LOCK):
            print("lock-inventory.json cargo_lock_sha256 drift detected.", file=sys.stderr)
            return 1
        if committed.get("cargo_toml_sha256") != sha256_file(CARGO_TOML):
            print("lock-inventory.json cargo_toml_sha256 drift detected.", file=sys.stderr)
            return 1
        if committed.get("ofl_sha256") != sha256_file(OFL_PATH):
            print("lock-inventory.json ofl_sha256 drift detected.", file=sys.stderr)
            return 1
        if not args.no_cargo:
            expected_inv, expected_txt = build_inventory_and_notices(ROOT)
            if committed != expected_inv:
                print("lock-inventory.json disagrees with locked cargo tree/metadata.", file=sys.stderr)
                return 1
            if NOTICES_TXT.read_text(encoding="utf-8") != expected_txt:
                print("THIRD_PARTY_NOTICES.txt disagrees with regenerated notices.", file=sys.stderr)
                return 1
        print("OK: third-party inventory and notices match locked Cargo build.")
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
