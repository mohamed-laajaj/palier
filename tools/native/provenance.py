"""Identify exactly what was tested, without recording machine paths or source contents."""

import hashlib
import json
import subprocess
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

ROOT = Path(__file__).resolve().parents[2]


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def installed_wheel(binary: Path) -> str | None:
    """Only attribute a wheel to runs using its bundled server, never a source build."""
    try:
        package = distribution("palier")
        if Path(package.locate_file("palier/bin/" + binary.name)).resolve() != binary.resolve():
            return None
        origin = json.loads(package.read_text("direct_url.json") or "{}")
        url = urlsplit(origin.get("url", ""))
        if url.path.endswith(".whl"):
            digest = origin.get("archive_info", {}).get("hashes", {}).get("sha256")
            if digest:
                return digest
            if url.scheme == "file" and not url.netloc:
                return sha256(Path(url2pathname(url.path)))
    except (OSError, ValueError, PackageNotFoundError):
        pass
    return None


def provenance(binary: Path, wheel: Path | None = None) -> dict:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True, stderr=subprocess.DEVNULL).strip()

    try:
        revision = git("rev-parse", "HEAD")
        dirty = bool(git("status", "--porcelain", "--untracked-files=normal"))
    except (OSError, subprocess.CalledProcessError):
        revision = dirty = None
    return {"revision": revision, "dirty": dirty, "server_sha256": sha256(binary),
            "wheel_sha256": sha256(wheel) if wheel else installed_wheel(binary)}
