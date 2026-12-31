"""Content fingerprints for tables, selections and offline scripts."""

from __future__ import annotations

import hashlib
import struct
from pathlib import Path

CACHE_FORMAT = 7
DIGEST_SIZE = 32  # 256-bit, never truncated

DOMAIN_GRAPH = "palier.graph.v7"
DOMAIN_TABLE = "palier.table.v7"


class Hasher:
    """Structured, type-tagged, length-prefixed 256-bit BLAKE2b hasher."""

    __slots__ = ("_h",)

    def __init__(self, domain: str):
        self._h = hashlib.blake2b(digest_size=DIGEST_SIZE)
        self.bytes_field(b"DOM", f"{domain}:fmt={CACHE_FORMAT}".encode())

    def bytes_field(self, tag: bytes, data: bytes | memoryview) -> Hasher:
        # Frame BOTH the tag (1 byte length + tag) and the payload (8 byte length + data)
        # so no two distinct sequences of fields can ever collide at a byte boundary.
        self._h.update(struct.pack("!B", len(tag)))
        self._h.update(tag)
        size = data.nbytes if isinstance(data, memoryview) else len(data)
        self._h.update(struct.pack("!Q", size))
        self._h.update(data)
        return self

    def str_field(self, text: str) -> Hasher:
        return self.bytes_field(b"S", text.encode("utf-8", "surrogatepass"))

    def digest(self) -> bytes:
        return self._h.digest()

    def hexdigest(self) -> str:
        return self._h.hexdigest()


def hash_source(source: str) -> bytes:
    return Hasher(DOMAIN_GRAPH).str_field(source).digest()


def engine_build_stamp() -> str:
    """Fresh manifest of Python sources, only on the diagnostic path."""
    pkg_dir = Path(__file__).resolve().parent

    candidates = [(path.relative_to(pkg_dir).as_posix(), path) for path in pkg_dir.rglob("*.py")]
    h = hashlib.sha256()
    for rel_name, path in sorted(candidates):
        h.update(rel_name.encode("utf-8") + b"\x00")
        h.update(hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()


def csp_sha256_b64(script_body: str) -> str:
    """Base64-encoded SHA-256 digest for Content-Security-Policy `'sha256-...'` script hashes."""
    import base64

    return base64.b64encode(hashlib.sha256(script_body.encode("utf-8")).digest()).decode("ascii")
