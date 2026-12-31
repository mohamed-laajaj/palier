"""Build the Rust runtime only for a distributable wheel, never for editable metadata."""
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


def _elf_arch(binary: Path) -> str:
    """Detect the ELF binary's actual target CPU architecture instead of trusting host machine()."""
    try:
        out = subprocess.check_output(["readelf", "-h", str(binary)], text=True, stderr=subprocess.DEVNULL)
        m = re.search(r"Machine:\s*(.+)", out)
        if m:
            mach = m.group(1).strip().lower()
            if "x86-64" in mach or "amd64" in mach:
                return "x86_64"
            if "aarch64" in mach or "arm64" in mach:
                return "aarch64"
            if "riscv" in mach:
                return "riscv64"
    except (OSError, subprocess.CalledProcessError):
        pass  # ok: fallback to platform.machine()
    return platform.machine().replace("-", "_")


def _macho_arch(binary: Path) -> str:
    """Detect the Mach-O binary's actual architecture via `otool -hv` (supports cross-compile)."""
    try:
        out = subprocess.check_output(["otool", "-hv", str(binary)], text=True, stderr=subprocess.DEVNULL)
        upper = out.upper()
        if "ARM64" in upper and "X86_64" in upper:
            return "universal2"
        if "ARM64" in upper:
            return "arm64"
        if "X86_64" in upper:
            return "x86_64"
    except (OSError, subprocess.CalledProcessError):
        pass  # ok: fallback to platform.machine()
    return platform.machine().replace("-", "_")


def _linux_platform_tag(binary: Path) -> str:
    override = os.environ.get("AUDITWHEEL_PLAT")
    if override:
        return override.replace("-", "_").replace(".", "_")
    arch = _elf_arch(binary)
    # Probe ELF dynamic symbols for the highest required GLIBC version so Linux
    # wheels carry a PyPI-accepted manylinux/musllinux tag instead of raw linux_*.
    for tool in (["readelf", "-Ws", str(binary)], ["objdump", "-T", str(binary)]):
        try:
            out = subprocess.check_output(tool, text=True, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.CalledProcessError):
            continue
        versions = [
            (int(m[1]), int(m[2]))
            for m in re.finditer(r"GLIBC_(\d+)\.(\d+)", out)
        ]
        if versions:
            maj, min_v = max(versions)
            return f"manylinux_{maj}_{min_v}_{arch}"
    libc, ver = platform.libc_ver()
    parts = [p for p in ver.split(".") if p.isdigit()]
    if libc == "glibc" and len(parts) >= 2:
        return f"manylinux_{parts[0]}_{parts[1]}_{arch}"
    if "musl" in libc.lower() and len(parts) >= 2:
        return f"musllinux_{parts[0]}_{parts[1]}_{arch}"
    return sysconfig.get_platform().replace("-", "_").replace(".", "_")


def platform_tag(binary: Path) -> str:
    if sys.platform == "darwin":
        # Tag the binary's deployment target AND actual Mach-O arch, not just the host machine.
        commands = subprocess.check_output(["otool", "-l", str(binary)], text=True)
        version = re.search(r"\bminos\s+(\d+)\.(\d+)", commands)
        arch = _macho_arch(binary)
        if version:
            return f"macosx_{version[1]}_{version[2]}_{arch}"
    if sys.platform.startswith("linux"):
        return _linux_platform_tag(binary)
    return sysconfig.get_platform().replace("-", "_").replace(".", "_")


def _build_env(root: Path, target: Path) -> dict[str, str]:
    # Rust embeds source locations even with release debug symbols stripped.
    # Last matching prefix wins; preserve additional flags supplied by the builder.
    env = os.environ.copy()
    flags = env.get("CARGO_ENCODED_RUSTFLAGS")
    options = flags.split("\x1f") if flags else env.get("RUSTFLAGS", "").split()
    mappings = [
        (Path.home(), "/build"),
        (Path(env.get("CARGO_HOME", Path.home() / ".cargo")), "/cargo"),
        (root, "/src"),
        (target, "/target"),
    ]
    for path, replacement in mappings:
        for variant in dict.fromkeys((str(path.absolute()), str(path.resolve()), path.resolve().as_posix())):
            options.append(f"--remap-path-prefix={variant}={replacement}")
    env["CARGO_ENCODED_RUSTFLAGS"] = "\x1f".join(options)
    return env


def _rust_target_for_tag(tag: str) -> str | None:
    if tag.startswith("macosx_"):
        if tag.endswith("_arm64"):
            return "aarch64-apple-darwin"
        if tag.endswith("_x86_64"):
            return "x86_64-apple-darwin"
    if tag.startswith(("manylinux_", "musllinux_", "linux_")):
        libc = "musl" if tag.startswith("musllinux_") else "gnu"
        for arch in ("x86_64", "aarch64"):
            if tag.endswith("_" + arch):
                return f"{arch}-unknown-linux-{libc}"
    if tag == "win_amd64":
        return "x86_64-pc-windows-msvc"
    return None


def _build_wheel_inventory(root: Path, binary: Path, filename: str, tag: str) -> dict:
    catalog_path = root / "python/palier/notices/lock-inventory.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    cargo_lock = root / "server/Cargo.lock"
    if hashlib.sha256(cargo_lock.read_bytes()).hexdigest() != catalog["cargo_lock_sha256"]:
        raise RuntimeError(
            "python/palier/notices/lock-inventory.json is out of sync with server/Cargo.lock. "
            "Run: python tools/native/third_party_notices.py --write"
        )
    target = _rust_target_for_tag(tag)
    if target not in catalog["targets"]:
        raise RuntimeError(f"Unsupported target triple for third-party wheel inventory: {target!r} (tag={tag!r})")
    by_id = {entry["id"]: entry for entry in catalog["crates"]}
    crates = [
        {k: by_id[cid][k] for k in ("id", "name", "version", "license", "repository", "license_files", "notice_files")}
        for cid in catalog["targets"][target]
    ]
    return {
        "schema": catalog["schema"],
        "target": target,
        "wheel_tag": f"py3-none-{tag}",
        "binary": f"palier/bin/{filename}",
        "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "cargo_lock_sha256": catalog["cargo_lock_sha256"],
        "notice_file": "palier/notices/THIRD_PARTY_NOTICES.txt",
        "bundled_assets": catalog["bundled_assets"],
        "crate_count": len(crates),
        "crates": crates,
    }


class PalierBuildHook(BuildHookInterface):
    def initialize(self, version, build_data):
        if version == "editable":
            return
        root = Path(self.root)
        filename = "palier-server.exe" if os.name == "nt" else "palier-server"
        prebuilt = os.environ.get("PALIER_PREBUILT_SERVER")
        if prebuilt:
            binary = Path(prebuilt).resolve()
        else:
            target = Path(os.environ.get("CARGO_TARGET_DIR", root / "server" / "target")).resolve()
            cargo_target = os.environ.get("CARGO_BUILD_TARGET", "").strip()
            cmd = [
                "cargo", "build", "--release", "--locked",
                "--manifest-path", str(root / "server/Cargo.toml"),
                "--target-dir", str(target),
            ]
            if cargo_target:
                cmd.extend(["--target", cargo_target])
            subprocess.run(cmd, cwd=root, env=_build_env(root, target), check=True)
            binary = (target / cargo_target / "release" / filename) if cargo_target else (target / "release" / filename)
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise RuntimeError(f"Missing executable palier-server: {binary}")
        build_data["pure_python"] = False
        tag = platform_tag(binary)
        build_data["tag"] = f"py3-none-{tag}"
        self._assets = tempfile.TemporaryDirectory(prefix="palier-assets-")
        editor = Path(self._assets.name) / "theme.html"
        subprocess.run(
            [sys.executable, str(root / "assets/studio/build.py"), str(editor)], check=True
        )
        wheel_inventory = Path(self._assets.name) / "third-party-inventory.json"
        wheel_inventory.write_text(
            json.dumps(_build_wheel_inventory(root, binary, filename, tag), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        build_data["force_include"].update({
            str(binary): f"palier/bin/{filename}",
            str(wheel_inventory): "palier/notices/third-party-inventory.json",
            **{str(root / "server/web" / asset): f"palier/web/{asset}"
               for asset in ("dom.js", "layout.js", "chart.js", "chart_tools.js", "analysis.js", "plot_adapter.js")},
            str(root / "server/web/style.css"): "palier/web/style.css",
            str(root / "server/web/fonts"): "palier/web/fonts",
            str(editor): "palier/web/theme.html",
            **{str(root / "assets/studio" / asset): f"palier/web/{asset}"
               for asset in ("strings.js", "identity.js", "logo.js", "studio.html", "studio.css", "studio.js")},
        })

    def finalize(self, version, build_data, artifact_path):
        if version != "editable":
            self._assets.cleanup()
