"""Count distinct live numeric buffers, not the sum of per-session size estimates."""

from __future__ import annotations

import argparse
import json
import tempfile
from contextlib import ExitStack
from pathlib import Path

import polars as pl
from palier import __version__
from palier.ui.session import Program, ReactiveSession


def measure(rows: int, sessions: int) -> dict[str, int | str]:
    """Keep all graphs live, but discard wire frames as soon as they are emitted."""
    if min(rows, sessions) < 1:
        raise ValueError("Expected positive rows and sessions.")
    with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
        path = Path(folder) / "app.py"
        pl.DataFrame({name: range(rows) for name in ("id", "a", "b", "c")}).write_parquet(
            path.with_name("rows.parquet")
        )
        path.write_text('import palier as p\np.table(p.data("rows.parquet"), row_key="id")\n')
        program = Program.load(path)
        buffers: dict[int, int] = {}
        scans = ipc = hits = 0

        def emit(op: dict) -> None:
            if op.get("kind") == "error":
                raise RuntimeError(op["props"]["body"])

        for _ in range(sessions):
            app = ReactiveSession(program, emit, inspect=True)
            stack.callback(app.close)
            app.run()
            work = app.stats()["execution"]["work"]
            scans += work["scans"]
            hits += work.get("parquet_hits", 0)
            ipc += work["table_bytes"]
            (node,) = (n for n in app.screen.runtime._nodes.values() if n.kind == "dataset")
            table = node.peek().to_arrow()
            if table.shape != (rows, 4):
                raise ValueError(f"Unexpected table: {table.shape}")
            for column in table.columns:
                for chunk in column.chunks:
                    buf = chunk.buffers()[1]
                    buffers[buf.address] = buf.size
        return {
            "version": __version__, "sessions": sessions, "rows": rows, "scans": scans,
            "parquet_hits": hits, "unique_numeric_bytes": sum(buffers.values()), "table_bytes_sent": ipc,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=500_000)
    parser.add_argument("--sessions", type=int, default=20)
    args = parser.parse_args()
    print(json.dumps(measure(args.rows, args.sessions), indent=2))
