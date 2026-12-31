"""Distinct column keys that collapse to the same name must fail explicitly before emission."""

from __future__ import annotations

import ast
import csv
import io
import json
import re
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from palier.errors import PalierError
from palier.export import ExportScriptError, export_html
from palier.tables import table_view, to_arrow
from test_server_boundaries import SERVER, _app


class _HtmlTableReader(HTMLParser):
    """Independent HTML reader extracting visible table cells and embedded JSON payload."""

    def __init__(self) -> None:
        super().__init__()
        self._in_cell = False
        self._in_data = False
        self._buf: list[str] = []
        self._row: list[str] = []
        self.rows: list[list[str]] = []
        self.payloads: list[dict[str, Any]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "tr":
            self._row = []
        elif tag in ("th", "td"):
            self._in_cell = True
            self._buf = []
        elif tag == "script" and "pal-table-data" in (attr_map.get("class") or "").split():
            self._in_data = True
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._in_cell or self._in_data:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("th", "td") and self._in_cell:
            self._in_cell = False
            self._row.append("".join(self._buf).strip())
        elif tag == "tr" and self._row:
            self.rows.append(self._row)
        elif tag == "script" and self._in_data:
            self._in_data = False
            self.payloads.append(json.loads("".join(self._buf)))


def _read_html_table(doc: str) -> tuple[list[list[str]], dict[str, Any]]:
    reader = _HtmlTableReader()
    reader.feed(doc)
    assert len(reader.payloads) == 1
    return reader.rows, reader.payloads[0]


COLLIDING_EXPRESSIONS = [
    pytest.param("{1: [101], '1': [202]}", id="dict_int_then_str"),
    pytest.param("{'1': [202], 1: [101]}", id="dict_str_then_int"),
    pytest.param("{None: [101], 'None': [202]}", id="dict_none_then_str"),
    pytest.param("{True: [101], 'True': [202]}", id="dict_bool_then_str"),
    pytest.param("[{1: 101, '1': 202}]", id="records_same_row_int_then_str"),
    pytest.param("[{'1': 202, 1: 101}]", id="records_same_row_str_then_int"),
    pytest.param("[{'1': 101}, {1: 202}]", id="records_across_rows_str_then_int"),
    pytest.param("[{1: 101}, {'1': 202}]", id="records_across_rows_int_then_str"),
    pytest.param("[{1: 101}, {'2': 202}, {'1': 303}]", id="records_non_adjacent_collision"),
    pytest.param("({1: 101}, {'1': 202})", id="tuple_of_records_collision"),
    pytest.param("[{None: 101}, {'None': 202}]", id="records_none_and_str_none"),
]


@pytest.mark.parametrize("expr", COLLIDING_EXPRESSIONS)
def test_to_arrow_and_table_view_reject_colliding_keys(expr: str) -> None:
    value = ast.literal_eval(expr)
    with pytest.raises(PalierError, match="unique column names"):
        to_arrow(value, index=False)
    with pytest.raises(PalierError, match="unique column names"):
        table_view(value)


def test_chart_can_project_unique_columns_from_a_join_with_duplicate_ids(mount):
    _, ops = mount("""
        import palier as p
        import pyarrow as pa
        joined = pa.table([[1, 2], [10, 20], ["Lyon", "Nice"], [120, 80]],
                          names=["id", "id", "city", "amount"])
        p.bar(joined, x="city", y="amount", key="revenue")
    """)
    chart = next(op for op in ops if op.get("id") == "k:revenue" and op["op"] == "set")
    assert chart["props"]["x"] == ["Lyon", "Nice"]
    assert chart["props"]["series"][0]["values"] == [120, 80]


def test_arrow_and_pandas_duplicate_or_colliding_columns_fail_explicitly() -> None:
    dup_arrow = pa.table([[101], [202]], names=["1", "1"])
    # An Arrow table already carries both columns without loss. Only the
    # full table view needs unambiguous names for every field.
    assert to_arrow(dup_arrow, index=False) is dup_arrow
    with pytest.raises(PalierError, match="unique column names"):
        table_view(dup_arrow)

    pd = pytest.importorskip("pandas")
    for frame in (
        pd.DataFrame({1: [101], "1": [202]}),
        pd.DataFrame({"1": [202], 1: [101]}),
        pd.DataFrame([[101, 202]], columns=["a", "a"]),
    ):
        with pytest.raises(PalierError, match="unique column names"):
            to_arrow(frame, index=False)
        with pytest.raises(PalierError, match="unique column names"):
            table_view(frame)

    valid = to_arrow(pd.DataFrame({1: [101], 2: [202]}), index=False)
    assert valid.column_names == ["1", "2"]
    assert valid.to_pydict() == {"1": [101], "2": [202]}


def test_unambiguous_numeric_keys_absence_nulls_and_equal_distinct_names() -> None:
    # Unambiguous integer keys in dict and records (both row orders) stay intact.
    t_dict = table_view({1: [101, None], 2: [None, 202]})
    assert t_dict.column_names == ["1", "2"]
    assert t_dict.to_pydict() == {"1": [101, None], "2": [None, 202]}

    t_fwd = table_view([{1: 101}, {2: 202}])
    assert t_fwd.column_names == ["1", "2"]
    assert t_fwd.to_pydict() == {"1": [101, None], "2": [None, 202]}

    t_rev = table_view([{2: 202}, {1: 101}])
    assert t_rev.column_names == ["2", "1"]
    assert t_rev.to_pydict() == {"2": [202, None], "1": [None, 101]}

    # Absence, explicit None, literal "None"/"null" and empty string remain distinguishable.
    t_nulls = table_view(
        [
            {"a": "first", 1: "v1"},
            {"a": None},
            {},
            {"a": "None", 1: ""},
            {"a": "null", 1: None},
        ]
    )
    assert t_nulls.column_names == ["a", "1"]
    assert t_nulls["a"].to_pylist() == ["first", None, None, "None", "null"]
    assert t_nulls["a"].is_null().to_pylist() == [False, True, True, False, False]
    assert t_nulls["1"].to_pylist() == ["v1", None, None, "", None]
    assert t_nulls["1"].is_null().to_pylist() == [False, True, True, False, True]

    # Python keys equal under == (1 == True, 1 == 1.0) but with distinct str() names
    # must not leak values across rows.
    t_bool = table_view([{1: 101}, {True: 202}])
    assert t_bool.column_names == ["1", "True"]
    assert t_bool.to_pydict() == {"1": [101, None], "True": [None, 202]}

    t_float = table_view([{1: 101}, {1.0: 202}])
    assert t_float.column_names == ["1", "1.0"]
    assert t_float.to_pydict() == {"1": [101, None], "1.0": [None, 202]}


def test_local_dataset_rejects_colliding_keys_and_preserves_valid_int_keys() -> None:
    pytest.importorskip("polars")
    import palier as p
    from palier.reactive import Runtime

    rt = Runtime()
    try:
        with rt.mount():
            for bad in ({1: [101], "1": [202]}, [{1: 101}, {"1": 202}], [{"1": 101}, {1: 202}]):
                with pytest.raises(PalierError, match="unique column names"):
                    p.data(bad)
            ds = p.data([{1: 101}, {2: 202}])
            assert ds.to_arrow().to_pydict() == {"1": [101, None], "2": [None, 202]}
    finally:
        rt.close()


@pytest.mark.parametrize("expr", COLLIDING_EXPRESSIONS)
def test_strict_html_export_rejects_colliding_keys(tmp_path: Path, expr: str) -> None:
    code = f"import palier as p\np.table({expr})\n"
    with pytest.raises(ExportScriptError, match="unique column names"):
        export_html(code, str(tmp_path / "app.py"), strict=True)


def test_strict_html_export_preserves_valid_tables_order_and_nulls(tmp_path: Path) -> None:
    cases = [
        (
            "{'a': [101], 'b': [202]}",
            [["a", "b"], ["101", "202"]],
            ["a", "b"],
            [[101, 202]],
        ),
        (
            "{1: [101], 2: [202]}",
            [["1", "2"], ["101", "202"]],
            ["1", "2"],
            [[101, 202]],
        ),
        (
            "[{1: 101}, {2: 202}]",
            [["1", "2"], ["101", "—"], ["—", "202"]],
            ["1", "2"],
            [[101, None], [None, 202]],
        ),
        (
            "[{2: 202}, {1: 101}]",
            [["2", "1"], ["202", "—"], ["—", "101"]],
            ["2", "1"],
            [[202, None], [None, 101]],
        ),
        (
            "[{'a': 'x', 1: 'v'}, {'a': None}, {}, {'a': 'None', 1: ''}]",
            [["a", "1"], ["x", "v"], ["—", "—"], ["—", "—"], ["None", ""]],
            ["a", "1"],
            [["x", "v"], [None, None], [None, None], ["None", ""]],
        ),
    ]
    for expr, expected_cells, expected_cols, expected_json_rows in cases:
        code = f"import palier as p\np.table({expr})\n"
        doc, stats = export_html(code, str(tmp_path / "app.py"), strict=True)
        assert stats["warnings"] == []
        cells, payload = _read_html_table(doc)
        assert cells == expected_cells
        assert [c["name"] for c in payload["columns"]] == expected_cols
        assert payload["rows"] == expected_json_rows


def test_mount_emits_error_without_table_buffer_on_collision(mount: Any, error_detail: Any) -> None:
    _, ops = mount(
        """
        import palier as p
        p.table({1: [101], "1": [202]}, key="bad_dict")
        p.table([{"1": 101}, {1: 202}], key="bad_rows")
        p.table([{1: 101}, {"1": 202}], key="bad_rev")
        p.table([{1: 101}, {2: 202}], key="good")
        """
    )
    by_id = {op["id"]: op for op in ops if op["op"] == "set"}
    for key in ("k:bad_dict", "k:bad_rows", "k:bad_rev"):
        assert by_id[key]["kind"] == "error"
        assert "unique column names" in error_detail(by_id[key])
        assert "ref" not in by_id[key]["props"]

    assert by_id["k:good"]["kind"] == "dataframe"
    table_ops = [op for op in ops if op["op"] == "table"]
    assert len(table_ops) == 1
    assert table_ops[0]["ref"] == by_id["k:good"]["props"]["ref"]


@pytest.mark.skipif(not SERVER.is_file(), reason="build the release binary first")
def test_http_page_and_csv_reject_collisions_and_preserve_valid_tables(tmp_path: Path) -> None:
    websockets = pytest.importorskip("websockets.sync.client")
    script = """
        import palier as p
        p.table({'a': [101], 'b': [202]}, key='ok_control')
        p.table({1: [101], 2: [202]}, key='ok_int_dict')
        p.table([{1: 101}, {2: 202}], key='ok_int_rows')
        p.table([{2: 202}, {1: 101}], key='ok_int_rows_rev')
        p.table([{1: 101}, {True: 202}], key='ok_equal_distinct_names')
        p.table([{'a': 'x'}, {'a': None}, {}, {'a': 'None'}], key='ok_nulls')
        p.table({1: [101], '1': [202]}, key='bad_dict')
        p.table({'1': [202], 1: [101]}, key='bad_dict_rev')
        p.table([{1: 101, '1': 202}], key='bad_same_row')
        p.table([{'1': 202, 1: 101}], key='bad_same_row_rev')
        p.table([{'1': 101}, {1: 202}], key='bad_cross_str_int')
        p.table([{1: 101}, {'1': 202}], key='bad_cross_int_str')
    """
    with _app(tmp_path, script, PALIER_WATCH="0") as url, websockets.connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid = json.loads(ws.recv(timeout=10))["sid"]
        elements: dict[str, dict[str, Any]] = {}
        while True:
            msg = json.loads(ws.recv(timeout=10))
            if msg["op"] == "set":
                elements[msg["id"]] = msg
            if msg["op"] == "run" and not msg["run"]["busy"]:
                break

        for bad_key in (
            "k:bad_dict",
            "k:bad_dict_rev",
            "k:bad_same_row",
            "k:bad_same_row_rev",
            "k:bad_cross_str_int",
            "k:bad_cross_int_str",
        ):
            assert elements[bad_key]["kind"] == "error", (bad_key, elements[bad_key])
            assert re.fullmatch(r"This content could not be loaded\. Reference: E-[0-9A-F]{8}", elements[bad_key]["props"]["body"])
            assert "ref" not in elements[bad_key]["props"]

        expected: dict[str, tuple[list[str], list[list[str | None]], list[list[str]]]] = {
            "k:ok_control": (
                ["a", "b"],
                [["101", "202"]],
                [["a", "b"], ["101", "202"]],
            ),
            "k:ok_int_dict": (
                ["1", "2"],
                [["101", "202"]],
                [["1", "2"], ["101", "202"]],
            ),
            "k:ok_int_rows": (
                ["1", "2"],
                [["101", None], [None, "202"]],
                [["1", "2"], ["101", ""], ["", "202"]],
            ),
            "k:ok_int_rows_rev": (
                ["2", "1"],
                [["202", None], [None, "101"]],
                [["2", "1"], ["202", ""], ["", "101"]],
            ),
            "k:ok_equal_distinct_names": (
                ["1", "True"],
                [["101", None], [None, "202"]],
                [["1", "True"], ["101", ""], ["", "202"]],
            ),
            "k:ok_nulls": (
                ["a"],
                [["x"], [None], [None], ["None"]],
                [["a"], ["x"], [""], [""], ["None"]],
            ),
        }
        for ok_key, (expected_cols, expected_page_rows, expected_csv) in expected.items():
            elem = elements[ok_key]
            assert elem["kind"] == "dataframe", elem
            assert [c["name"] for c in elem["props"]["columns"]] == expected_cols
            ref = elem["props"]["ref"]

            with urllib.request.urlopen(f"{url}/table/{sid}/{ref}?offset=0&limit=10", timeout=8) as resp:
                page = json.loads(resp.read().decode("utf-8"))
            assert page["total"] == len(expected_page_rows)
            assert page["rows"] == expected_page_rows

            with urllib.request.urlopen(f"{url}/table/{sid}/{ref}/export?format=csv", timeout=8) as resp:
                csv_rows = list(csv.reader(io.StringIO(resp.read().decode("utf-8-sig"))))
            assert csv_rows == expected_csv
