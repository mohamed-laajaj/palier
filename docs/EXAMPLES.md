# Runnable templates and optional extras

[Français](fr/EXAMPLES.md) · [Charts](CHARTS.md) · [Dependencies](DEPENDENCIES.md) · [Reactive guide](REACTIVITY.txt)

The base `palier` installation stays minimal (`pyarrow>=26.0.1` only, without `numpy` or `polars`). Optional templates and Plotly Express require explicit extras rather than pulling NumPy or Polars into every environment.

## Starter templates (`palier init`)

`palier init <dir> --template <name>` writes `<dir>/app.py` offline and refuses to overwrite an existing file. It never installs packages automatically.

| Template | Minimal install command | Notes |
|---|---|---|
| `quote` (default) | `python -m pip install palier` | Runs on the base install (`pyarrow>=26.0.1`, no `numpy`). |
| `async` | `python -m pip install palier` | Runs on the base install (`pyarrow>=26.0.1`, no `numpy`). |
| `sales` | `python -m pip install "palier[data]"` | Uses `polars>=1` (verified from `polars==1.0.0`, no `numpy`). Starts with inline sample rows and switches to a local file by replacing `p.data(...)` with `p.data("sales.csv")`. If `polars` is missing during `palier init`, the command prints the exact `pip install` line before `palier run`. |

## Plotly figures (`p.plotly`)

`palier[plotly]` declares `plotly>=5` without adding `numpy` or `pandas`. Raw dictionaries and `plotly.graph_objects` run across `plotly>=5` (including the `5.0.0` floor) without `numpy`.

Plotly itself only added the `plotly[express]` extra and Narwhals support (Arrow/Polars without `pandas`) in **`plotly>=6`**. Because `pyarrow>=26.0.1` requires NumPy 2 when NumPy is installed, pair `plotly[express]>=6` with `numpy>=2`:

| Usage | Minimal bounded install command | Notes |
|---|---|---|
| Raw Plotly dict | `python -m pip install "palier[plotly]"` | Works from `plotly>=5` (floor `5.0.0`) without `numpy` or `pandas`. |
| `plotly.graph_objects` | `python -m pip install "palier[plotly]"` | Works from `plotly>=5` (floor `5.0.0`) without `numpy` or `pandas`. |
| `plotly.express` with Arrow | `python -m pip install "palier[plotly]" "plotly[express]>=6" "numpy>=2"` | Uses `pyarrow.table(...)` (Arrow is in base `palier`; no `pandas` required). |
| `plotly.express` with Polars | `python -m pip install "palier[data,plotly]" "plotly[express]>=6" "numpy>=2"` | Uses `polars.DataFrame(...)` (no `pandas` required). |
| `plotly.express` with plain dicts or lists | `python -m pip install "palier[plotly]" "plotly[express]>=6" "numpy>=2" "pandas>=2.2.2"` | Under `plotly>=6`, `px.*` requires `pandas` when given plain dicts or lists. On `plotly 5.22–5.24`, `[express]` does not exist and `pandas>=2.2.2` + `numpy>=2` are required explicitly (`plotly 5.0.0` Express is incompatible with `numpy>=2`). |

### Minimal raw dictionary example (`palier[plotly]`, `plotly>=5`)

```python
import palier as p

p.plotly({"data": [{"type": "bar", "x": ["A", "B"], "y": [2, 5]}],
          "layout": {"height": 420}})
```

### Minimal `plotly.graph_objects` example (`palier[plotly]`, `plotly>=5`)

```python
import palier as p
import plotly.graph_objects as go

fig = go.Figure(go.Bar(x=["A", "B"], y=[2, 5]))
fig.update_layout(height=420)
p.plotly(fig)
```

### Minimal `plotly.express` example (`palier[plotly]` + `plotly[express]>=6` + `numpy>=2`)

```python
import palier as p
import plotly.express as px
import pyarrow as pa

rows = pa.table({"x": ["A", "B"], "y": [2, 5]})
p.plotly(px.bar(rows, x="x", y="y", height=420))
```
