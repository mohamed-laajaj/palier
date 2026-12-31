"""First-day author diagnostics: CSV typing guidance and dataset plans outside @p.derived."""

from __future__ import annotations

import pytest

pytest.importorskip("polars")


def test_csv_date_filter_and_semicolon_csv_give_actionable_remedy_and_typed_csv_works(
    tmp_path, mount, error_detail
):
    (tmp_path / "iso.csv").write_text(
        "date,region,amount\n2026-01-10,North,100\n2026-06-15,South,250\n",
        encoding="utf-8",
    )
    (tmp_path / "eu.csv").write_text(
        "date;region;amount\n2026-01-10;North;12,50\n2026-06-15;South;37,50\n",
        encoding="utf-8",
    )
    (tmp_path / "ambiguous.csv").write_text(
        "code,amount\n01/02/2026,10\n03/04/2026,20\n",
        encoding="utf-8",
    )

    # 1. Filtering an untyped ISO-date CSV column with p.date explains how to parse dates,
    #    without dumping an absolute path or exposing internal details to the visitor.
    app, ops = mount("""
        from datetime import date
        import palier as p
        sales = p.data("iso.csv")
        period = p.date("Period", (date(2026, 1, 1), date(2026, 12, 31)), key="period")
        visible = sales.where(date=p.between(period))
        p.metric("Total", visible.sum("amount"), key="total")
    """)
    app.settle()
    err = next(op for op in ops if op.get("id") == "k:total" and op["kind"] == "error")
    detail = error_detail(err)
    assert "Column 'date' is text (String)" in detail
    assert "try_parse_dates=True" in detail and "Parquet" in detail
    assert str(tmp_path) not in detail
    assert "try_parse_dates" not in err["props"]["body"]

    # 2. Semicolon-delimited CSV with comma decimals gives localized parsing guidance
    #    both on column access (aggregate) and on full table collect (ComputeError).
    app_eu, ops_eu = mount("""
        import palier as p
        sales = p.data("eu.csv")
        p.metric("Total", sales.sum("amount"), key="total")
        p.table(sales, key="tbl")
    """)
    app_eu.settle()
    agg_detail = error_detail(next(op for op in ops_eu if op.get("id") == "k:total" and op["kind"] == "error"))
    tbl_detail = error_detail(next(op for op in ops_eu if op.get("id") == "k:tbl" and op["kind"] == "error"))
    assert "separator=';'" in agg_detail and "decimal_comma=True" in agg_detail
    assert "separator=';'" in tbl_detail and "decimal_comma=True" in tbl_detail

    # 3. Explicitly typed Polars scan of the same semicolon/comma-decimal CSV works end to end.
    app_ok, ops_ok = mount("""
        from datetime import date
        from pathlib import Path
        import polars as pl
        import palier as p
        eu = Path(__file__).with_name("eu.csv")
        sales = p.data(pl.scan_csv(eu, separator=";", decimal_comma=True, try_parse_dates=True))
        period = p.date("Period", (date(2026, 1, 1), date(2026, 3, 31)), key="period")
        visible = sales.where(date=p.between(period))
        p.metric("Total", visible.sum("amount"), key="total")
    """)
    app_ok.settle()
    assert not [op for op in ops_ok if op.get("kind") == "error"]
    total = next(op["props"]["value"] for op in reversed(ops_ok) if op.get("id") == "k:total")
    assert float(total) == 12.5

    # 4. Ambiguous date-like text is NOT silently coerced to dates.
    app_amb, ops_amb = mount("""
        import palier as p
        amb = p.data("ambiguous.csv")
        p.metric("First", p.derived(lambda: type(amb.to_polars()["code"][0]).__name__), key="kind")
    """)
    app_amb.settle()
    assert next(op["props"]["value"] for op in reversed(ops_amb) if op.get("id") == "k:kind") == "str"


@pytest.mark.parametrize(("expr", "op_name"), [
    ('sales.where(region="North").to_polars().height', "where"),
    ('sales.group_by("region").agg(amount="sum").to_polars().height', "group_by"),
    ("sales.count()()", "count"),
])
def test_dataset_plan_inside_derived_names_operation_and_where_to_move_it(mount, error_detail, expr, op_name):
    app, ops = mount(f"""
        import palier as p
        sales = p.data([{{"region": "North", "amount": 10}}, {{"region": "South", "amount": 20}}])
        p.metric("Out", p.derived(lambda: {expr}), key="out")
    """)
    app.settle()
    err = next(op for op in ops if op.get("id") == "k:out" and op["kind"] == "error")
    detail = error_detail(err)
    assert detail.startswith("ReactiveError:")
    assert op_name in detail and "outside @p.derived" in detail and ".to_polars()" in detail


def test_dataset_plan_declared_outside_derived_materializes_inside(mount):
    app, ops = mount("""
        import palier as p
        sales = p.data([{"region": "North", "amount": 10}, {"region": "South", "amount": 20}])
        north = sales.where(region="North")
        grouped = sales.group_by("region").agg(amount="sum")
        total = north.count()
        p.metric("Rows", p.derived(lambda: total() + grouped.to_polars().height), key="out")
    """)
    app.settle()
    assert not [op for op in ops if op.get("kind") == "error"]
    assert next(op["props"]["value"] for op in reversed(ops) if op.get("id") == "k:out") == "3"
