"""Contract tests for PAL-094 (Arrow null validity on mixed fallback) and PAL-096 (Decimal filters)."""

from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal, DefaultContext, Inexact, Rounded, localcontext
from typing import Any

import palier as p
import pyarrow as pa
import pytest
from palier.reactive import Runtime
from palier.tables import table_view, to_arrow

LEDGER_ROWS: list[tuple[int, Decimal | None]] = [
    (1, Decimal("2.00")),
    (2, Decimal("10.00")),
    (3, Decimal("11.50")),
    (4, Decimal("13.00")),
    (5, None),
    (6, Decimal("-0.05")),
    (7, Decimal("0.00")),
]

DECIMAL_FILTER_CASES: list[tuple[str, Any]] = [
    ("uniform_tuple", (Decimal("2.00"), Decimal("13.00"))),
    ("int_scale0_tuple", (10, 13)),
    ("mixed_scale_tuple", (2, 11.5, Decimal("13.00"))),
    ("finer_scale_non_match", (Decimal("2.005"), 11.505)),
    ("neg_and_neg_zero", (Decimal("-0.00"), Decimal("-0.05"))),
    ("with_null_tuple", (None, Decimal("2.00"))),
    ("empty_tuple", ()),
    ("single_decimal", Decimal("11.50")),
    ("single_finer_decimal", Decimal("2.005")),
    ("single_finer_float", 2.005),
]


def _oracle_ids(condition: Any) -> list[int]:
    if isinstance(condition, tuple):
        want_null = any(item is None or item is p.NULL for item in condition)
        targets: list[Decimal] = []
        for item in condition:
            if item is None or item is p.NULL or isinstance(item, bool):
                continue
            if isinstance(item, float) and not math.isfinite(item):
                continue
            val = item if isinstance(item, Decimal) else Decimal(str(item))
            if val.is_finite():
                targets.append(val)
        return [
            row_id
            for row_id, amount in LEDGER_ROWS
            if (amount is None and want_null) or (amount is not None and any(amount == target for target in targets))
        ]
    target = condition if isinstance(condition, Decimal) else Decimal(str(condition))
    return [row_id for row_id, amount in LEDGER_ROWS if amount is not None and amount == target]


def _is_string_type(arrow_type: pa.DataType) -> bool:
    return bool(pa.types.is_string(arrow_type) or pa.types.is_large_string(arrow_type))


def _latest_table_for_key(ops: list[dict[str, Any]], key: str) -> pa.Table:
    ref = next(op["props"]["ref"] for op in reversed(ops) if op.get("op") == "set" and op.get("id") == "k:" + key)
    blob = next(op["blob"] for op in reversed(ops) if op.get("op") == "table" and op.get("ref") == ref)
    return pa.ipc.open_stream(blob).read_all()


def test_pandas_mixed_fallback_preserves_nulls_literals_non_scalars_and_clean_siblings() -> None:
    """Mixed object fallback must keep real nulls as Arrow null, preserve literals/non-scalars and leave siblings typed."""
    np = pytest.importorskip("numpy")
    pd = pytest.importorskip("pandas")

    nested = np.array([3, 4])
    mixed_values: list[Any] = [
        1,
        "A2",
        None,
        np.nan,
        pd.NA,
        pd.NaT,
        Decimal("NaN"),
        "None",
        "nan",
        "<NA>",
        "NaT",
        "",
        [1, 2],
        {"k": 1},
        nested,
    ]
    n = len(mixed_values)
    frame = pd.DataFrame(
        {
            "mixed": pd.Series(mixed_values, dtype=object),
            "clean_int": pd.Series([None if i == 2 else i * 10 for i in range(n)], dtype=object),
            "clean_date": pd.Series([None if i == 1 else dt.date(2026, 1, i + 1) for i in range(n)], dtype=object),
            "clean_dec": pd.Series([None if i == 3 else Decimal(f"{i}.50") for i in range(n)], dtype=object),
            "clean_bytes": pd.Series([None if i == 4 else f"b{i}".encode() for i in range(n)], dtype=object),
            "clean_text": pd.Series(
                ["None", "nan", None, "<NA>", "NaT", ""] + [f"t{i}" for i in range(n - 6)], dtype=object
            ),
        }
    )

    table = table_view(frame)
    mixed_col = table["mixed"]
    assert _is_string_type(table.schema.field("mixed").type)
    assert mixed_col.null_count == 5
    assert mixed_col.is_null().to_pylist() == [
        False,
        False,
        True,
        True,
        True,
        True,
        True,
        False,
        False,
        False,
        False,
        False,
        False,
        False,
        False,
    ]
    assert mixed_col.to_pylist() == [
        "1",
        "A2",
        None,
        None,
        None,
        None,
        None,
        "None",
        "nan",
        "<NA>",
        "NaT",
        "",
        "[1, 2]",
        "{'k': 1}",
        str(nested),
    ]

    assert pa.types.is_integer(table.schema.field("clean_int").type) and table["clean_int"].null_count == 1
    assert pa.types.is_date(table.schema.field("clean_date").type) and table["clean_date"].null_count == 1
    assert pa.types.is_decimal(table.schema.field("clean_dec").type) and table["clean_dec"].null_count == 1
    assert pa.types.is_binary(table.schema.field("clean_bytes").type) and table["clean_bytes"].null_count == 1
    assert _is_string_type(table.schema.field("clean_text").type) and table["clean_text"].null_count == 1
    assert table["clean_text"].to_pylist()[:6] == ["None", "nan", None, "<NA>", "NaT", ""]

    # Opposing control: clean sibling schema matches when no mixed column triggers the fallback.
    clean_only = table_view(frame.drop(columns=["mixed"]))
    for col in ("clean_int", "clean_date", "clean_dec", "clean_bytes", "clean_text"):
        assert table.schema.field(col).type == clean_only.schema.field(col).type
        assert table[col].null_count == clean_only[col].null_count


def test_numpy_object_mixed_fallback_preserves_nulls_and_non_scalars() -> None:
    """NumPy 1-D object fallback preserves None/NaN/Decimal('NaN') as nulls and literal strings as text."""
    np = pytest.importorskip("numpy")

    arr = np.empty(8, dtype=object)
    arr[:] = [1, "A2", None, np.nan, Decimal("NaN"), "None", "nan", [1, 2]]
    table = to_arrow(arr, index=False)
    col = table["0"]

    assert _is_string_type(table.schema.field("0").type)
    assert col.null_count == 3
    assert col.is_null().to_pylist() == [False, False, True, True, True, False, False, False]
    assert col.to_pylist() == ["1", "A2", None, None, None, "None", "nan", "[1, 2]"]


def test_pandas_markers_in_a_numpy_object_column_are_not_text() -> None:
    np, pd = pytest.importorskip("numpy"), pytest.importorskip("pandas")
    values = np.array([1, pd.NA, pd.NaT, "<NA>", "NaT"], dtype=object)
    assert to_arrow(values, index=False)["0"].to_pylist() == ["1", None, None, "<NA>", "NaT"]


def test_decimal_keys_are_independent_of_process_defaults(monkeypatch) -> None:
    pl = pytest.importorskip("polars")
    maximum = Decimal("9999999999.99")
    df = pl.DataFrame({"id": [1, 2], "amount": [Decimal("2.00"), maximum]},
                      schema_overrides={"amount": pl.Decimal(12, 2)})
    with Runtime().mount():
        ds = p.data(df)
        monkeypatch.setattr(DefaultContext, "Emax", 8)
        monkeypatch.setitem(DefaultContext.traps, Inexact, True)
        monkeypatch.setitem(DefaultContext.traps, Rounded, True)
        assert ds.where(amount=maximum).to_polars()["id"].to_list() == [2]
        assert ds.where(amount=(Decimal("2.000"), Decimal("2.005"))).to_polars()["id"].to_list() == [1]


@pytest.mark.parametrize("backend", ["polars", "duckdb"])
def test_decimal_filters_match_oracle_by_key_without_truncating_finer_scales(mount: Any, backend: str) -> None:
    """Homogeneous, mixed-scale and finer-scale Decimal filters return exact primary keys on Polars and DuckDB."""
    pl = pytest.importorskip("polars")
    if backend == "polars":
        df = pl.DataFrame(
            {"id": [row[0] for row in LEDGER_ROWS], "amount": [row[1] for row in LEDGER_ROWS]},
            schema_overrides={"amount": pl.Decimal(12, 2)},
        )
        with Runtime().mount():
            ds = p.data(df)
            for label, condition in DECIMAL_FILTER_CASES:
                got = ds.where(amount=condition).sort("id").to_polars()["id"].to_list()
                assert got == _oracle_ids(condition), f"polars mismatch on {label}"
        return

    pytest.importorskip("duckdb")
    lines = [
        "from decimal import Decimal, Inexact, localcontext",
        "import palier as p",
        "d = p.sql.query(p.sql.duckdb(database=':memory:'), '''",
        "    SELECT * FROM (VALUES",
        "        (1, 2.00::DECIMAL(12,2)),",
        "        (2, 10.00::DECIMAL(12,2)),",
        "        (3, 11.50::DECIMAL(12,2)),",
        "        (4, 13.00::DECIMAL(12,2)),",
        "        (5, NULL::DECIMAL(12,2)),",
        "        (6, (-0.05)::DECIMAL(12,2)),",
        "        (7, 0.00::DECIMAL(12,2))",
        "    ) t(id, amount)",
        "''')",
    ]
    for label, condition in DECIMAL_FILTER_CASES:
        lines.append(f"p.table(d.where(amount={condition!r}).sort('id'), key={label!r})")

    app, ops = mount("\n".join(lines))
    app.settle(15)
    assert not [op for op in ops if op.get("kind") == "error"], ops
    for label, condition in DECIMAL_FILTER_CASES:
        got = _latest_table_for_key(ops, label)["id"].to_pylist()
        assert got == _oracle_ids(condition), f"duckdb mismatch on {label}"


def test_decimal_filters_handle_non_finite_overflow_and_large_choice_sets() -> None:
    """Decimal filters ignore non-finite/overflowing values without panic and scale to large choice sets."""
    pl = pytest.importorskip("polars")

    df = pl.DataFrame(
        {"id": [row[0] for row in LEDGER_ROWS], "amount": [row[1] for row in LEDGER_ROWS]},
        schema_overrides={"amount": pl.Decimal(12, 2)},
    )
    with Runtime().mount():
        ds = p.data(df)
        mixed_special = (float("nan"), float("inf"), Decimal("NaN"), Decimal("Infinity"), Decimal("1e40"), Decimal("2.00"))
        assert ds.where(amount=mixed_special).sort("id").to_polars()["id"].to_list() == [1]
        for scalar in (float("nan"), float("inf"), Decimal("NaN"), Decimal("1e40")):
            assert ds.where(amount=scalar).to_polars()["id"].to_list() == []
        with localcontext() as ctx:
            ctx.traps[Inexact] = True
            assert ds.where(amount=(Decimal("2.005"), Decimal("10.0"))).to_polars()["id"].to_list() == [2]
        large_choices = tuple(Decimal(f"{i}.00") for i in range(1, 2001))
        assert ds.where(amount=large_choices).sort("id").to_polars()["id"].to_list() == [1, 2, 4]
