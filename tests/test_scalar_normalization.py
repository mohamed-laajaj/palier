"""Numerical scalars obey the same domains as native values without requiring NumPy."""

import json
import subprocess
import sys

import pytest
from palier.validation import _number


def test_native_numbers_without_numpy():
    subprocess.run([sys.executable, "-c", """
import sys
sys.modules["numpy"] = None
from palier.validation import _number
assert _number(5, int) == 5
"""], check=True)


@pytest.mark.parametrize("make", [
    lambda np: np.bool_(True), lambda np: np.timedelta64(2, "ns"), lambda np: np.datetime64("2026-01-01"),
    lambda np: np.array(2), lambda np: np.array([2]), lambda np: np.complex64(1), lambda np: np.float32("nan"),
    lambda np: np.float64("inf"), lambda np: np.uint64(2**53), lambda np: np.int64(-(2**53)),
])
def test_numeric_domain_rejects_non_numbers_and_unsafe_values(make):
    np = pytest.importorskip("numpy")
    value = make(np)
    with pytest.raises(ValueError):
        _number(value, float)


def test_pandas_aggregates_and_numpy_controls_emit_native_values(mount, causes):
    pd = pytest.importorskip("pandas")
    with pytest.raises(ValueError):
        _number(pd.NA, float)
    app, ops = mount("""
        import numpy as np, pandas as pd, palier as p
        count = pd.Series([1, 2]).sum()
        with p.grid(np.int64(3), min_width=np.int32(200)):
            p.slider("Amount", np.int32(0), count, np.float32(1.5), np.float32(0.5), key="s")
            p.number("Count", count, key="n", span=np.int64(2))
        p.metric("Total", count, format="EUR", key="m")
        p.tabs(["First", "Last"], default=np.int32(1), key="t")
    """)
    assert not causes
    props = {op["id"]: op["props"] for op in ops if op["op"] == "set"}
    json.dumps(props, allow_nan=False)
    assert type(app.screen.controls["k:s"].state.peek()) is float
    assert type(app.screen.controls["k:n"].state.peek()) is int
    assert props["k:s"]["step"] == 0.5 and props["k:n"]["integer"]
    assert props["k:t"]["default_index"] == 1
    assert props["k:m"]["number_kind"] == "EUR"
    with pytest.raises(ValueError, match="step grid"):
        app.prepare({"k:s": 1.25})


def test_native_charts_and_quantiles_use_normalized_scalars(mount, causes):
    pytest.importorskip("numpy")
    _, ops = mount("""
        import numpy as np, palier as p
        rows = {"x":[1,2], "y":[2,3]}
        p.scatter(rows, x="x", y="y", size=np.float32(3), height=np.int32(240), y_ref=np.int64(3))
        p.bullet(rows, x="x", y="y", target=np.int32(7))
        p.waterfall(rows, x="x", y="y", start=np.float32(5))
        p.histogram(rows, x="x", bins=np.int32(2))
        p.metric("Median", p.data(rows).limit(np.int64(2)).quantile("y", np.float32(0.5)))
    """)
    assert not causes
    plots = [op["props"] for op in ops if op.get("kind") == "chart"]
    assert len(plots) == 4 and plots[0]["height"] == 240 and plots[0]["y_ref"] == 3
    assert plots[1]["series"][1]["values"] == [7, 7]
    json.dumps(plots, allow_nan=False)
