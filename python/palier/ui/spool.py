"""Worker-local immutable Parquet bytes. No SQL, credentials or selection state."""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO
from weakref import WeakValueDictionary, finalize

from ..knobs import DEFAULT_RESULT_MAX_BYTES, env_int


class Snapshot:
    """The last handle or reader releases both the file and its reservation."""

    def __init__(self, path: Path, size: int):
        self.path, self.size = path, size


class Spool:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.used = 0
        self._live: WeakValueDictionary[bytes, Snapshot] = WeakValueDictionary()
        self._recent: WeakValueDictionary[bytes, Snapshot] = WeakValueDictionary()

    def _release(self, directory: tempfile.TemporaryDirectory[str], size: int) -> None:
        try:
            directory.cleanup()
        finally:
            with self.lock:
                self.used = max(0, self.used - size)

    @contextmanager
    def writer(self, hint: bytes) -> Iterator[_Writer]:
        # A hint only picks a candidate for prefix comparison, never a cache hit.
        with self.lock:
            candidate = self._recent.get(hint)
        sink = _Writer(self, candidate)
        try:
            yield sink
            file = sink.finish()
            with self.lock:
                # Concurrent producers may have started before publication.
                sink.snapshot = self._live.setdefault(sink.digest.digest(), file)
                self._recent[hint] = sink.snapshot
        finally:
            sink.close()


class _Writer:
    """Sequential Arrow sink. An identical result needs no second disk allocation."""

    closed = False
    snapshot: Snapshot

    def __init__(self, pool: Spool, candidate: Snapshot | None) -> None:
        self.pool = pool
        self.limit = env_int("PALIER_RESULT_MAX_BYTES", default=DEFAULT_RESULT_MAX_BYTES, minimum=1)
        self.digest = hashlib.sha256()
        self.offset = self.reserved = 0
        self.directory: tempfile.TemporaryDirectory[str] | None = None
        self.output: BinaryIO | None = None
        self.candidate = candidate
        self.compare = candidate.path.open("rb") if candidate else None

    def tell(self) -> int:
        return self.offset

    def write(self, data: bytes) -> int:
        size = len(data)
        self.digest.update(data)
        if (
            self.output is not None
            or self.compare is None
            or self.compare.read(size) != data
        ):
            self._materialize()
            self._append(data)
        self.offset += size
        return size

    def _materialize(self) -> BinaryIO:
        if self.output is None:
            self.directory = tempfile.TemporaryDirectory(
                prefix="palier-result-", dir=os.environ.get("PALIER_RESULT_DIR")
            )
            self.path = Path(self.directory.name) / "rows.parquet"
            self.output = self.path.open("wb")
            if self.compare is not None:
                # Divergence after a matching prefix: copy only that prefix.
                self.compare.seek(0)
                remaining = self.offset
                while remaining:
                    part = self.compare.read(min(remaining, 1 << 20))
                    if not part:
                        raise OSError("Truncated result snapshot.")
                    self._append(part)
                    remaining -= len(part)
        return self.output

    def _append(self, data: bytes) -> None:
        assert self.output is not None
        with self.pool.lock:
            if self.pool.used + len(data) > self.limit:
                raise ValueError(
                    "Remote result disk budget exceeded (PALIER_RESULT_MAX_BYTES)."
                )
            self.pool.used += len(data)
            self.reserved += len(data)
        self.output.write(data)

    def finish(self) -> Snapshot:
        if (
            self.output is None
            and self.candidate
            and self.candidate.size == self.offset
        ):
            return self.candidate
        self._materialize().close()
        file = Snapshot(self.path, self.reserved)
        assert self.directory is not None
        finalize(file, self.pool._release, self.directory, self.reserved)
        self.directory = None  # reservation transferred to the immutable snapshot
        return file

    def close(self) -> None:
        self.closed = True
        if self.compare is not None:
            self.compare.close()
        self.candidate = None
        try:
            if self.output is not None:
                self.output.close()
        finally:
            if self.directory is not None:
                self.pool._release(self.directory, self.reserved)
