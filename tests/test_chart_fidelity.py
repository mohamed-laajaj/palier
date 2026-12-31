import pytest
from palier.charts import chart_props
from palier.errors import PalierError


def test_color_limit_is_explicit_not_a_top_k_approximation():
    rows = [{"x": 1, "v": 2, "g": str(i)} for i in range(257)]
    with pytest.raises(PalierError, match="color groups"):
        chart_props("bar", rows, "x", "v", "g", None, None, 300)


def test_native_decimation_is_signalled_and_extrema_retained():
    rows = [{"x":i, "v":-70 if i == 389 else 50 if i == 390 else 1} for i in range(5000)]
    payload = chart_props("line", rows, "x", "v", None, None, None, 300)
    assert "5000" in payload["notice"]
    assert {-70, 50} <= set(payload["series"][0]["values"])
