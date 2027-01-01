# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Build the wheel from the sdist using the same Hatch hook as pip and Docker."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _check_sdist(names: set[str], includes: list[str]) -> None:
    # Only literal tool paths from Hatch's inventory, never a directory or a glob.
    tools = {path.removeprefix("/") for path in includes if path.startswith("/tools/")}
    for required in ("assets/studio/build.py", "docs/REACTIVITY.txt", "docs/fr/REACTIVITY.txt",
                     "docs/SIZING.md", "docs/fr/SIZING.md",
                     "examples/reactive/retail.py", "examples/reactive/retail.csv", "brand/favicon.svg",
                     *sorted(tools)):
        if required not in names:
            raise RuntimeError(f"Source distribution is missing {required}")
    for path in names:
        if ((path.startswith("tools/") and path not in tools)
                or path.startswith(("tests/", "server/target/", "dist/"))
                or path.endswith((".parquet", ".sqlite3", ".pyc"))):
            raise RuntimeError(f"Unexpected development or local data file in source distribution: {path}")


def build(out: Path) -> Path:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = config["project"]["version"]
    if version != tomllib.loads((ROOT / "server/Cargo.toml").read_text(encoding="utf-8"))["package"]["version"]:
        raise RuntimeError("Python and Rust release versions differ.")
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="palier-wheel-") as directory:
        folder = Path(directory)
        # uv's default two-stage build proves the sdist is self-contained.
        env = os.environ.copy()
        env.setdefault("CARGO_TARGET_DIR", str(ROOT / "server/target"))
        subprocess.run(["uv", "build", "--out-dir", directory], cwd=ROOT, env=env, check=True)
        wheel, = folder.glob(f"palier-{version}-*.whl")
        archive = folder / f"palier-{version}.tar.gz"
        with tarfile.open(archive, "r:gz") as source:
            names = {path.partition("/")[2] for path in source.getnames()}
            _check_sdist(names, config["tool"]["hatch"]["build"]["targets"]["sdist"]["include"])
        with zipfile.ZipFile(wheel) as bundle:
            binary = "palier-server.exe" if os.name == "nt" else "palier-server"
            runtime = bundle.read("palier/bin/" + binary)
            if re.search(rb"(?i)(?:/Users/|/home/|[A-Z]:[\\/]users[\\/])[^/\\\x00 ]+[\\/]", runtime):
                raise RuntimeError("The packaged server still contains a user home directory")
            retired = (
                "palier/v2/", "palier/native/", "palier/edit/", "palier/profile.py",
                "palier/analysis.py", "palier/effects.py", "palier/engine.py", "palier/api.py",
            )
            if any(name.startswith(retired) for name in bundle.namelist()):
                raise RuntimeError("Retired engine in release wheel")
            for suffix in (
                "palier/bin/" + binary,
                ".dist-info/entry_points.txt",
                ".dist-info/licenses/server/web/fonts/OFL.txt",
                "palier/web/style.css",
                "palier/web/fonts/geist.woff2",
                "palier/web/theme.html",
                "palier/web/studio.html",
                "palier/web/studio.css",
                "palier/web/studio.js",
                "palier/web/strings.js",
                "palier/web/logo.js",
                "palier/web/identity.js",
                "palier/reference.py",
                "palier/chat_store.py",
                "palier/chat_adapters/providers.py",
            ):
                if not any(path.endswith(suffix) for path in bundle.namelist()):
                    raise RuntimeError(f"Wheel is missing {suffix}")
        shutil.copy2(archive, out)
        return Path(shutil.copy2(wheel, out / wheel.name))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    print(build(parser.parse_args().out))
