"""Decode the actual HTTP body with independent ZIP, XML and workbook readers."""

import io
import json
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

import pytest
from test_server_boundaries import SERVER, _app, _run
from websockets.sync.client import connect

pytestmark = pytest.mark.skipif(not SERVER.is_file(), reason="build palier-server first")
SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def test_streamed_xlsx_is_a_valid_workbook_and_matches_filtered_order(tmp_path):
    source = """
        import palier as p
        import pyarrow as pa
        n = 6000
        p.table(pa.table({
            "row": range(n),
            "signed": [-(2**63) + i for i in range(n)],
            "unsigned": pa.array([2**64 - 1 - i for i in range(n)], type=pa.uint64()),
            "text": ["  A & B <item> " + str(i) for i in range(n)],
            "even": [i % 2 == 0 for i in range(n)],
        }))
    """
    with _app(tmp_path, source) as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid = json.loads(ws.recv(timeout=5))["sid"]
        elements, _ = _run(ws)
        ref = next(e["props"]["ref"] for e in elements if e["kind"] == "dataframe")
        table = f"{url}/table/{sid}/{ref}"
        query = urllib.parse.urlencode({"format": "xlsx", "filter": "0:<4000", "sort": 0, "desc": "true"})
        with urllib.request.urlopen(f"{table}/export?{query}", timeout=10) as response:
            assert response.headers["Transfer-Encoding"] == "chunked"
            assert response.headers["Content-Type"].endswith("spreadsheetml.sheet")
            data = response.read()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.testzip() is None  # validate all central-directory sizes and CRCs
        assert len(archive.namelist()) == 6
        for name in archive.namelist():
            ET.fromstring(archive.read(name))
        sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        assert sheet.find(SHEET_NS + "dimension").get("ref") == "A1:E4001"
        assert sheet.find(".//" + SHEET_NS + "pane").get("state") == "frozen"
        rows = sheet.find(SHEET_NS + "sheetData")
        assert len(rows) == 4001
        for i, row in zip(range(3999, -1, -1), rows[1:], strict=True):
            assert [cell.get("t") for cell in row] == [None, "inlineStr", "inlineStr", "inlineStr", "b"]
            assert ["".join(cell.itertext()) for cell in row] == [
                str(i), str(-(2**63) + i), str(2**64 - 1 - i), f"  A & B <item> {i}", str(int(i % 2 == 0)),
            ]
    try:
        import openpyxl
    except ImportError:
        return  # the ZIP and XML checks above do not require optional dependencies
    workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        sheet = workbook.active
        assert sheet.max_row == 4001
        assert sheet.max_column == 5
        assert next(sheet.iter_rows(min_row=4001, values_only=True)) == (
            0, str(-(2**63)), str(2**64 - 1), "  A & B <item> 0", True,
        )
    finally:
        workbook.close()


def test_oversized_sheet_and_late_invalid_cell_fail_before_http_headers(tmp_path):
    source = """
        import palier as p
        import pyarrow as pa
        p.table(pa.table({"rows": pa.nulls(1048576)}))
        p.table(pa.table({"text": ["ok"] * 5000 + ["x" * 32768]}))
    """
    with _app(tmp_path, source) as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid = json.loads(ws.recv(timeout=5))["sid"]
        elements, _ = _run(ws)
        refs = [e["props"]["ref"] for e in elements if e["kind"] == "dataframe"]
        for ref, reason in zip(refs, (b"1048575", b"A5002"), strict=True):
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(f"{url}/table/{sid}/{ref}/export?format=xlsx", timeout=10)
            assert error.value.code == 400
            assert reason in error.value.read()
