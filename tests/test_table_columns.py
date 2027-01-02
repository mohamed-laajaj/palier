"""Verify provisional p.table(columns=...) validation, local/remote wire props, and HTML export."""

from __future__ import annotations

from pathlib import Path

import palier as p
import pytest
from palier.export import export_html


def test_table_columns_local_emits_formatted_schema_and_ignores_absent_columns(mount):
    _app, ops = mount(
        """
        import palier as p

        rows = {
            "id": [1, 2],
            "revenue": [1200.5, 850.0],
            "margin": [0.24, 0.18],
            "completion": [75, 40],
            "invoice_url": ["https://example.com/1", "javascript:alert(1)"],
        }
        p.table(
            rows,
            row_key="id",
            columns={
                "revenue": {"label": "Revenue", "format": "euro", "help": "Net invoiced revenue"},
                "margin": {"label": "Margin", "format": "percent"},
                "completion": {"label": "Progress", "type": "progress", "min": 0, "max": 100},
                "invoice_url": {"label": "Invoice", "type": "link", "display_text": "Open"},
                "missing_col": {"label": "Ignored"},
            },
        )
        """
    )
    table_op = next(op for op in reversed(ops) if op.get("kind") == "dataframe")
    by_name = {col["name"]: col for col in table_op["props"]["columns"]}

    assert set(by_name) == {"id", "revenue", "margin", "completion", "invoice_url"}
    assert by_name["id"]["name"] == "id"
    assert "label" not in by_name["id"]

    assert by_name["revenue"]["label"] == "Revenue"
    assert by_name["revenue"]["format"] == "euro"
    assert by_name["revenue"]["help"] == "Net invoiced revenue"
    assert by_name["revenue"]["type"] == "double"

    assert by_name["margin"]["format"] == "percent"
    assert by_name["completion"]["col_type"] == "progress"
    assert by_name["completion"]["min_value"] == 0.0
    assert by_name["completion"]["max_value"] == 100.0
    assert by_name["invoice_url"]["col_type"] == "link"
    assert by_name["invoice_url"]["display_text"] == "Open"


@pytest.mark.parametrize(
    ("columns_expr", "exc_type", "match"),
    [
        ("['revenue']", TypeError, "mapping"),
        ("{'': {'label': 'X'}}", ValueError, "non-empty"),
        ("{'revenue': 'euro'}", TypeError, "mapping"),
        ("{'revenue': {'unknown_opt': 1}}", ValueError, "Unknown table column option"),
        ("{'revenue': {'label': '   '}}", ValueError, "non-empty"),
        ("{'revenue': {'format': 123}}", TypeError, "must be a string"),
        ("{'revenue': {'type': 'html'}}", ValueError, "Invalid column type"),
        ("{'score': {'min': True}}", ValueError, "finite number"),
        ("{'score': {'max': float('nan')}}", ValueError, "finite number"),
        ("{'score': {'min': 100, 'max': 100}}", ValueError, "less than 'max'"),
        ("{'trend': {'y_min': 10, 'y_max': 5}}", ValueError, "less than 'y_max'"),
    ],
)
def test_table_columns_rejects_invalid_configuration(mount, causes, columns_expr, exc_type, match):
    _app, ops = mount(
        f"""
        import palier as p

        p.table({{"id": [1], "revenue": [10.0], "score": [50], "trend": ["[1,2]"]}}, columns={columns_expr})
        """
    )
    assert any(op.get("kind") == "error" for op in ops)
    assert causes, "expected mount error cause"
    _, exc = causes[-1]
    assert isinstance(exc, exc_type), f"expected {exc_type.__name__}, got {type(exc).__name__}: {exc}"
    assert match in str(exc)


def test_table_columns_remote_duckdb_merges_config_without_leaking_internal_prop(tmp_path: Path, mount):
    duckdb = pytest.importorskip("duckdb")
    pytest.importorskip("polars")

    db_path = tmp_path / "sales.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        con.execute("CREATE TABLE orders (id BIGINT, revenue DOUBLE, share DOUBLE)")
        con.execute("INSERT INTO orders VALUES (1, 2500.0, 0.35), (2, 1200.0, 0.15)")
    finally:
        con.close()

    app, ops = mount(
        f"""
        import palier as p

        orders = p.data(p.sql.duckdb(database={str(db_path)!r}, table="orders"))
        p.table(
            orders,
            remote=True,
            row_key="id",
            columns={{
                "revenue": {{"label": "Net Revenue", "format": "euro"}},
                "share": {{"format": "percent", "help": "Share of total"}},
            }},
        )
        """
    )
    app.settle()
    assert not [op for op in ops if op.get("kind") == "error"], ops
    table_op = next(
        op
        for op in reversed(ops)
        if op.get("kind") == "dataframe" and isinstance(op.get("props", {}).get("columns"), list)
    )
    props = table_op["props"]
    assert "_column_config" not in props
    by_name = {col["name"]: col for col in props["columns"]}
    assert by_name["revenue"]["label"] == "Net Revenue"
    assert by_name["revenue"]["format"] == "euro"
    assert by_name["share"]["format"] == "percent"
    assert by_name["share"]["help"] == "Share of total"


def test_table_columns_custom_labels_appear_in_strict_html_export(tmp_path: Path):
    script = tmp_path / "report.py"
    source = """
import palier as p

p.table(
    {"sku": ["A1", "B2"], "net_rev": [420.0, 910.0]},
    columns={"sku": {"label": "Product SKU"}, "net_rev": {"label": "Net Revenue", "format": "euro"}},
)
"""
    script.write_text(source, encoding="utf-8")
    html, stats = export_html(source, str(script), strict=True)
    assert stats["version"] == p.__version__
    assert "Product SKU" in html
    assert "Net Revenue" in html
