"""Server Arrow table memory accounting tests (PAL-051): logical vs deduplicated physical buffers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_server_boundaries import SERVER, _app, _get, _run
from websockets.sync.client import connect

pytestmark = pytest.mark.skipif(not SERVER.is_file(), reason="build palier-server first")


def _mount_metrics(tmp_path: Path, source: str) -> tuple[dict[str, Any], dict[str, Any], str]:
    with _app(tmp_path, source, PALIER_INSPECT="1") as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        ws.recv(timeout=5)
        _, run = _run(ws)
        metrics = json.loads(_get(url + "/metrics"))
        prom = _get(url + "/metrics?format=prometheus").decode("utf-8")
        return metrics, run.get("execution") or {}, prom


def test_shared_and_concatenated_batches_report_consistent_buffer_and_logical_bytes(tmp_path: Path) -> None:
    """Single-batch shared IPC buffers must not multiply reported table_cas_bytes by the column count."""
    rows = 50_000
    expected_logical = rows * 8 * 4

    shared_script = f"""
        import pyarrow as pa
        import palier as p
        arr = pa.array(range({rows}), type=pa.int32())
        batch = pa.record_batch([arr] * 8, names=[f"c{{i}}" for i in range(8)])
        p.table(pa.Table.from_batches([batch]), key="t")
    """
    unshared_script = f"""
        import pyarrow as pa
        import palier as p
        half = {rows // 2}
        a1 = pa.array(range(half), type=pa.int32())
        a2 = pa.array(range(half, {rows}), type=pa.int32())
        b1 = pa.record_batch([a1] * 8, names=[f"c{{i}}" for i in range(8)])
        b2 = pa.record_batch([a2] * 8, names=[f"c{{i}}" for i in range(8)])
        p.table(pa.Table.from_batches([b1, b2]), key="t")
    """

    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    unshared_dir = tmp_path / "unshared"
    unshared_dir.mkdir()

    m_shared, exec_shared, prom = _mount_metrics(shared_dir, shared_script)
    m_unshared, exec_unshared, _ = _mount_metrics(unshared_dir, unshared_script)

    for metrics, execution in ((m_shared, exec_shared), (m_unshared, exec_unshared)):
        assert metrics["table_cas_entries"] == 1
        assert metrics["table_cas_logical_bytes"] == expected_logical
        assert expected_logical <= metrics["table_cas_bytes"] < expected_logical * 2
        assert execution["resident_table_bytes"] == metrics["table_cas_bytes"]
        assert execution["logical_table_bytes"] == expected_logical

    assert "palier_table_cas_bytes " in prom
    assert "palier_table_cas_logical_bytes " in prom
    assert "not process RSS" in prom


def test_dictionaries_nulls_cached_views_and_projections_are_accounted(tmp_path: Path) -> None:
    """Memory gauge preserves dictionaries, null bitmaps, cached sort indices and projected parents."""
    rows = 10_000
    script = f"""
        import pyarrow as pa
        import polars as pl
        import palier as p

        vals = [None if i % 5 == 0 else f"cat-{{i % 4}}" for i in range({rows})]
        tbl = pa.table({{
            "id": pa.array(range({rows}), type=pa.int32()),
            "group": pa.array(["even" if i % 2 == 0 else "odd" for i in range({rows})], type=pa.string()),
            "label": pa.array(vals, type=pa.string()).dictionary_encode(),
        }})
        ds = p.data(pl.from_arrow(tbl))
        bars = p.bar(ds, x="group", y="id", select="group", key="areas")
        p.table(ds.where(group=bars.selection), row_key="id", key="t")
    """
    with _app(tmp_path, script, PALIER_INSPECT="1") as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid = json.loads(ws.recv(timeout=5))["sid"]
        elements, run0 = _run(ws)
        by_id = {el["id"]: el for el in elements}
        ref = by_id["k:t"]["props"]["ref"]
        version = by_id["k:areas"]["props"]["data_version"]

        before = json.loads(_get(url + "/metrics"))
        min_logical = rows * 4 + (rows + 7) // 8
        assert before["table_cas_logical_bytes"] >= min_logical
        assert before["table_cas_bytes"] >= before["table_cas_logical_bytes"]
        assert run0["execution"]["resident_table_bytes"] == before["table_cas_bytes"]

        # Triggering a sort caches a UInt32Array index (rows * 4 bytes) without changing logical data bytes.
        page = json.loads(_get(f"{url}/table/{sid}/{ref}?sort=0&desc=true&limit=10"))
        assert page["total"] == rows
        after_sort = json.loads(_get(url + "/metrics"))
        assert after_sort["table_cas_bytes"] >= before["table_cas_bytes"] + rows * 4
        assert after_sort["table_cas_logical_bytes"] == before["table_cas_logical_bytes"]

        # Linked selection triggers a TableSlice projection retaining both parent and slice in session memory.
        _, run1 = _run(ws, {"k:areas": {"data_version": version, "selection": {"rows": [0]}}})
        assert run1["execution"]["last_work"]["table_bytes"] == 0
        assert run1["execution"]["last_work"]["slice_bytes"] == (rows // 2) * 4
        assert run1["execution"]["resident_table_bytes"] > after_sort["table_cas_bytes"]
        assert run1["execution"]["logical_table_bytes"] > before["table_cas_logical_bytes"]
