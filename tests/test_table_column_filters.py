"""End-to-end verification of repeated per-column filter= specs across local Arrow and remote DuckDB tables."""

from __future__ import annotations

import csv
import io
import json
import urllib.parse
from pathlib import Path

import pytest
from test_server_boundaries import SERVER, _app, _get
from test_server_protocol import _settled
from websockets.sync.client import connect

pytestmark = pytest.mark.skipif(not SERVER.is_file(), reason="build palier-server first")


def _table_page(url: str, sid: str, ref: str, params: list[tuple[str, str]]) -> dict:
    qs = urllib.parse.urlencode(params)
    return json.loads(_get(f"{url}/table/{sid}/{ref}?{qs}"))


def _table_csv(url: str, sid: str, ref: str, params: list[tuple[str, str]]) -> list[list[str]]:
    qs = urllib.parse.urlencode([("format", "csv"), *params])
    body = _get(f"{url}/table/{sid}/{ref}/export?{qs}").decode("utf-8")
    return list(csv.reader(io.StringIO(body)))


def test_local_arrow_table_repeated_column_filters_for_paging_and_csv_export(tmp_path: Path):
    source = """
        import palier as p

        p.table(
            {
                "sku": ["A1", "A2", "B1", "B2"],
                "region": ["North", "North", "South", "West"],
                "revenue": [1200.0, 4800.0, 3100.0, 900.0],
            },
            row_key="sku",
            key="tbl",
        )
    """
    with _app(tmp_path, source) as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid = json.loads(ws.recv(timeout=5))["sid"]
        ref = _settled(ws)["k:tbl"]["props"]["ref"]

        # Matches exact repeated `filter=` query encoding emitted by table.js buildColumnFilterSpecs().
        filters = [
            ("offset", "0"),
            ("limit", "50"),
            ("filter", "1:~nor"),
            ("filter", "2:>=1500"),
            ("filter", "2:<=5000"),
        ]
        page = _table_page(url, sid, ref, filters)
        assert page["total"] == 1
        assert page["unfiltered_total"] == 4
        assert page["rows"] == [["A2", "North", 4800.0]]

        csv_rows = _table_csv(url, sid, ref, [("filter", "1:=North"), ("filter", "2:>=1500")])
        assert csv_rows == [["sku", "region", "revenue"], ["A2", "North", "4800"]]


def test_remote_duckdb_table_repeated_column_filters_for_paging_and_csv_export(tmp_path: Path):
    duckdb = pytest.importorskip("duckdb")
    pytest.importorskip("polars")

    db_path = tmp_path / "sales.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        con.execute("CREATE TABLE orders (id BIGINT, region VARCHAR, revenue DOUBLE)")
        con.execute(
            "INSERT INTO orders VALUES "
            "(1, 'North', 1200.0), (2, 'North', 4800.0), (3, 'South', 3100.0), (4, 'West', 900.0)"
        )
    finally:
        con.close()

    source = f"""
        import palier as p

        orders = p.data(p.sql.duckdb(database={str(db_path)!r}, table="orders"))
        p.table(orders, remote=True, row_key="id", key="tbl")
    """
    with _app(tmp_path, source) as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid = json.loads(ws.recv(timeout=5))["sid"]
        ref = _settled(ws)["k:tbl"]["props"]["ref"]

        filters = [
            ("offset", "0"),
            ("limit", "50"),
            ("filter", "1:~north"),
            ("filter", "2:>=1500"),
            ("filter", "2:<=5000"),
        ]
        page = _table_page(url, sid, ref, filters)
        assert page["total"] == 1
        assert page["unfiltered_total"] == 4
        assert page["rows"] == [["2", "North", 4800.0]]

        csv_rows = _table_csv(url, sid, ref, [("filter", "1:=North"), ("filter", "2:>=1500")])
        assert csv_rows == [["id", "region", "revenue"], ["2", "North", "4800"]]
