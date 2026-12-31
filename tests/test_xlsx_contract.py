"""Explicit default XLSX cell-type contract verified via XML and openpyxl."""

from __future__ import annotations

import csv
import io
import json
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

import pytest
from test_server_boundaries import SERVER, _app
from test_server_protocol import _settled
from websockets.sync.client import connect

pytestmark = pytest.mark.skipif(not SERVER.is_file(), reason="build palier-server first")
SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _download_table_exports(url: str, key: str) -> tuple[bytes, list[list[str]]]:
    with connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid = json.loads(ws.recv(timeout=10))["sid"]
        ref = _settled(ws)[f"k:{key}"]["props"]["ref"]
        with urllib.request.urlopen(f"{url}/table/{sid}/{ref}/export?format=xlsx", timeout=10) as resp:
            xlsx = resp.read()
        with urllib.request.urlopen(f"{url}/table/{sid}/{ref}/export?format=csv", timeout=10) as resp:
            csv_rows = list(csv.reader(io.StringIO(resp.read().decode("utf-8-sig"))))
    return xlsx, csv_rows


def _xml_cells_by_ref(xlsx_bytes: bytes) -> dict[str, tuple[str | None, str | None, str]]:
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as archive:
        assert archive.testzip() is None
        sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    cells: dict[str, tuple[str | None, str | None, str]] = {}
    for row in sheet.findall(f".//{SHEET_NS}sheetData/{SHEET_NS}row")[1:]:
        for cell in row:
            ref = cell.get("r")
            assert ref is not None
            cells[ref] = (cell.get("t"), cell.get("s"), "".join(cell.itertext()))
    return cells


def test_xlsx_default_type_matrix_preserves_precision_dates_timezones_and_wide_ids(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    source = """
        import datetime as dt
        from decimal import Decimal
        import palier as p
        import pyarrow as pa

        p.table(pa.table({
            "int32": pa.array([42, -7], type=pa.int32()),
            "int64_safe": pa.array([999_999_999_999_999, -999_999_999_999_999], type=pa.int64()),
            "int64_wide": pa.array([1_000_000_000_000_000, -1_000_000_000_000_000], type=pa.int64()),
            "int64_extreme": pa.array([9_007_199_254_740_993, -(2**63)], type=pa.int64()),
            "uint64": pa.array([999_999_999_999_999, 2**64 - 1], type=pa.uint64()),
            "float64": pa.array([12.5, float("nan")], type=pa.float64()),
            "float64_inf": pa.array([float("inf"), float("-inf")], type=pa.float64()),
            "paid": pa.array([True, False], type=pa.bool_()),
            "formula_text": pa.array(["=SUM(A1:A2)", "  padded  "], type=pa.string()),
            "dec128_small": pa.array([Decimal("12.50"), Decimal("-0.003400")], type=pa.decimal128(10, 6)),
            "dec128_large": pa.array(
                [Decimal("9007199254740993.07"), Decimal("12345678901234567890.123456789")],
                type=pa.decimal128(38, 9),
            ),
            "dec256_wide": pa.array(
                [Decimal("10203040506070809000123456789.01234567890123456789"), None],
                type=pa.decimal256(76, 20),
            ),
            "date32": pa.array([dt.date(2026, 12, 31), dt.date(1850, 6, 15)], type=pa.date32()),
            "date32_1900": pa.array([dt.date(1900, 2, 28), None], type=pa.date32()),
            "ts_naive": pa.array(
                [dt.datetime(2026, 12, 31, 12, 30, 0), dt.datetime(2026, 12, 31, 12, 30, 0, 123456)],
                type=pa.timestamp("us"),
            ),
            "ts_utc": pa.array(
                [dt.datetime(2026, 12, 31, 12, 30, 0, tzinfo=dt.timezone.utc), None],
                type=pa.timestamp("us", tz="UTC"),
            ),
            "ts_paris": pa.array(
                [
                    dt.datetime(2026, 1, 15, 12, 30, 0, tzinfo=dt.timezone.utc),
                    dt.datetime(2026, 7, 15, 12, 30, 0, tzinfo=dt.timezone.utc),
                ],
                type=pa.timestamp("us", tz="Europe/Paris"),
            ),
            "time64": pa.array([dt.time(9, 15, 30), dt.time(23, 59, 59, 500000)], type=pa.time64("us")),
            "dict_int": pa.array([10, 20], type=pa.int32()).dictionary_encode(),
            "dict_str": pa.array(["00123", "abc"]).dictionary_encode(),
            "dict_wide": pa.array([10**15, 2**53 + 1], type=pa.int64()).dictionary_encode(),
            "historic": pa.array(
                [dt.datetime(1899, 12, 31, 23, 50, 39, tzinfo=dt.timezone.utc), None],
                type=pa.timestamp("us", tz="Europe/Paris"),
            ),
        }), key="typed")
    """
    with _app(tmp_path, source, PALIER_WATCH="0") as url:
        xlsx_bytes, csv_rows = _download_table_exports(url, "typed")

    xml_cells = _xml_cells_by_ref(xlsx_bytes)
    expected = [
        # (col_idx, row_idx, xml_t, openpyxl_data_type, py_type, value, csv_text)
        (1, 2, None, "n", int, 42, "42"),
        (1, 3, None, "n", int, -7, "-7"),
        (2, 2, None, "n", int, 999_999_999_999_999, "999999999999999"),
        (2, 3, None, "n", int, -999_999_999_999_999, "-999999999999999"),
        (3, 2, "inlineStr", "s", str, "1000000000000000", "1000000000000000"),
        (3, 3, "inlineStr", "s", str, "-1000000000000000", "-1000000000000000"),
        (4, 2, "inlineStr", "s", str, "9007199254740993", "9007199254740993"),
        (4, 3, "inlineStr", "s", str, "-9223372036854775808", "-9223372036854775808"),
        (5, 2, None, "n", int, 999_999_999_999_999, "999999999999999"),
        (5, 3, "inlineStr", "s", str, "18446744073709551615", "18446744073709551615"),
        (6, 2, None, "n", float, 12.5, "12.5"),
        (6, 3, "inlineStr", "s", str, "NaN", "NaN"),
        (7, 2, "inlineStr", "s", str, "inf", "inf"),
        (7, 3, "inlineStr", "s", str, "-inf", "-inf"),
        (8, 2, "b", "b", bool, True, "true"),
        (8, 3, "b", "b", bool, False, "false"),
        (9, 2, "inlineStr", "s", str, "=SUM(A1:A2)", "=SUM(A1:A2)"),
        (9, 3, "inlineStr", "s", str, "  padded  ", "  padded  "),
        (10, 2, "inlineStr", "s", str, "12.500000", "12.500000"),
        (10, 3, "inlineStr", "s", str, "-0.003400", "-0.003400"),
        (11, 2, "inlineStr", "s", str, "9007199254740993.070000000", "9007199254740993.070000000"),
        (11, 3, "inlineStr", "s", str, "12345678901234567890.123456789", "12345678901234567890.123456789"),
        (
            12,
            2,
            "inlineStr",
            "s",
            str,
            "10203040506070809000123456789.01234567890123456789",
            "10203040506070809000123456789.01234567890123456789",
        ),
        (12, 3, "<omitted>", "n", type(None), None, ""),
        (13, 2, "inlineStr", "s", str, "2026-12-31", "2026-12-31"),
        (13, 3, "inlineStr", "s", str, "1850-06-15", "1850-06-15"),
        (14, 2, "inlineStr", "s", str, "1900-02-28", "1900-02-28"),
        (14, 3, "<omitted>", "n", type(None), None, ""),
        (15, 2, "inlineStr", "s", str, "2026-12-31T12:30:00", "2026-12-31T12:30:00"),
        (15, 3, "inlineStr", "s", str, "2026-12-31T12:30:00.123456", "2026-12-31T12:30:00.123456"),
        (16, 2, "inlineStr", "s", str, "2026-12-31T12:30:00Z", "2026-12-31T12:30:00Z"),
        (16, 3, "<omitted>", "n", type(None), None, ""),
        (17, 2, "inlineStr", "s", str, "2026-01-15T13:30:00+01:00", "2026-01-15T13:30:00+01:00"),
        (17, 3, "inlineStr", "s", str, "2026-07-15T14:30:00+02:00", "2026-07-15T14:30:00+02:00"),
        (18, 2, "inlineStr", "s", str, "09:15:30", "09:15:30"),
        (18, 3, "inlineStr", "s", str, "23:59:59.500", "23:59:59.500"),
        (19, 2, None, "n", int, 10, "10"),
        (19, 3, None, "n", int, 20, "20"),
        (20, 2, "inlineStr", "s", str, "00123", "00123"),
        (20, 3, "inlineStr", "s", str, "abc", "abc"),
        (21, 2, "inlineStr", "s", str, "1000000000000000", "1000000000000000"),
        (21, 3, "inlineStr", "s", str, "9007199254740993", "9007199254740993"),
        # Historical local midnight with a sub-minute offset is rendered in UTC.
        (22, 2, "inlineStr", "s", str, "1899-12-31T23:50:39Z", "1899-12-31T23:50:39Z"),
    ]

    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), read_only=False, data_only=True)
    try:
        ws = wb.active
        assert ws.max_row == 3 and ws.max_column == 22
        for col_idx, row_idx, exp_xml_t, exp_dt, exp_py_type, exp_val, exp_csv in expected:
            cell = ws.cell(row=row_idx, column=col_idx)
            coord = cell.coordinate
            if exp_xml_t == "<omitted>":
                assert coord not in xml_cells, coord
            else:
                xml_t, xml_s, _ = xml_cells[coord]
                assert xml_t == exp_xml_t, (coord, xml_t)
                assert xml_s is None, (coord, xml_s)
            assert cell.data_type == exp_dt, (coord, cell.data_type)
            assert cell.number_format == "General", (coord, cell.number_format)
            assert type(cell.value) is exp_py_type, (coord, type(cell.value), cell.value)
            assert cell.value == exp_val, (coord, cell.value)
            assert csv_rows[row_idx - 1][col_idx - 1] == exp_csv, coord
    finally:
        wb.close()

    # Streaming read_only reader agrees with the full DOM reader.
    ro = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), read_only=True, data_only=True)
    try:
        ro_rows = list(ro.active.iter_rows(min_row=2, values_only=True))
        assert ro_rows[0][0] == 42
        assert ro_rows[0][9] == "12.500000"
        assert ro_rows[0][10] == "9007199254740993.070000000"
        assert ro_rows[0][12] == "2026-12-31"
        assert ro_rows[1][12] == "1850-06-15"
        assert ro_rows[0][16] == "2026-01-15T13:30:00+01:00"
        assert ro_rows[1][16] == "2026-07-15T14:30:00+02:00"
    finally:
        ro.close()


def test_xlsx_duckdb_sql_export_matches_default_cell_type_contract(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    pytest.importorskip("duckdb")
    source = """
        import palier as p
        conn = p.sql.duckdb(database=":memory:")
        sql = \"\"\"
            SELECT
                249249::BIGINT AS id,
                DATE '2026-10-01' AS day,
                'North' AS region,
                996.25::DECIMAL(18, 2) AS amount,
                TIMESTAMP '2026-06-23 02:09:00' AS created_at,
                12.5::DOUBLE AS ratio,
                FALSE AS paid
        \"\"\"
        p.table(p.data(p.sql.query(conn, sql)), key="orders")
    """
    with _app(tmp_path, source, PALIER_WATCH="0") as url:
        xlsx_bytes, csv_rows = _download_table_exports(url, "orders")

    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), read_only=False, data_only=True)
    try:
        ws = wb.active
        headers = [ws.cell(row=1, column=i).value for i in range(1, 8)]
        cells = [ws.cell(row=2, column=i) for i in range(1, 8)]
        assert headers == ["id", "day", "region", "amount", "created_at", "ratio", "paid"]
        assert [c.data_type for c in cells] == ["n", "s", "s", "s", "s", "n", "b"]
        assert [c.value for c in cells] == [
            249249,
            "2026-10-01",
            "North",
            "996.25",
            "2026-06-23T02:09:00",
            12.5,
            False,
        ]
        assert csv_rows == [
            ["id", "day", "region", "amount", "created_at", "ratio", "paid"],
            ["249249", "2026-10-01", "North", "996.25", "2026-06-23T02:09:00", "12.5", "false"],
        ]
    finally:
        wb.close()
