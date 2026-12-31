"""Build the Rust runtime only for a distributable wheel, never for editable metadata."""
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
        build_data["tag"] = f"py3-none-{platform_tag(binary)}"
        self._assets = tempfile.TemporaryDirectory(prefix="palier-assets-")
        editor = Path(self._assets.name) / "theme.html"
        subprocess.run(
            [sys.executable, str(root / "assets/studio/build.py"), str(editor)], check=True
        )
        build_data["force_include"].update({
            str(binary): f"palier/bin/{filename}",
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
