# Palier

[Français](https://github.com/mohamed-laajaj/palier/blob/main/docs/fr/README.md) · [Guides](https://github.com/mohamed-laajaj/palier/blob/main/docs/README.md) · [Release notes](https://github.com/mohamed-laajaj/palier/blob/main/CHANGELOG.md)

Build a data app in Python. Palier mounts a reactive graph once per session, then updates only the outputs affected by a change. A Rust server delivers views, tables and downloads. You do not need a JavaScript build step.

![Palier sales dashboard rendered from a local CSV file](https://raw.githubusercontent.com/mohamed-laajaj/palier/main/docs/assets/sales-app.png)

## Installation

Use Python 3.11 or newer in a virtual environment:

```sh
python -m pip install palier
palier demo
```

`palier demo` launches an interactive sales workbench directly from the base install (no clone or extra packages needed). For local CSV, Parquet or Polars datasets (including the `sales` starter below), install the `data` extra:

```sh
python -m pip install "palier[data]"
```

Wheels for macOS (Apple silicon), Windows (x86-64), Linux (manylinux x86-64) and Linux ARM64 (manylinux aarch64) include the Rust server. To build from source instead, install Rust and run:

```sh
git clone --branch v1.3.0 --depth 1 https://github.com/mohamed-laajaj/palier.git
cd palier
python -m pip install ".[data,duckdb,plotly]"
```

The base install includes Arrow. Add `data` for Polars, `duckdb` for local SQL, `postgres` or `bigquery` for the corresponding warehouse, `bigquery-storage` for optional Storage Read, and `plotly` for Plotly figures. `remote` remains an alias for the DuckDB dependencies. The import is always `import palier as p`.

The [template and Plotly guide](https://github.com/mohamed-laajaj/palier/blob/main/docs/EXAMPLES.md) lists the dependencies for `palier init --template sales`, figures and Plotly Express.

## First app

Save this as `app.py` (or scaffold it with `palier init my_app`):

```python
import palier as p

p.page(title="Quote")
p.title("Quote calculator")
quantity = p.slider("Quantity", 1, 100, 4, key="n")
price = p.number("Unit price (€)", 25, min=0)
total = p.derived(lambda: quantity() * price())
p.metric("Amount", total, format="EUR")
```

Run `palier run app.py` and open the local address it prints. Move the slider to 7. The amount becomes **175.00 €** without rerunning the title or recreating the controls. Try `palier run --inspect app.py` on loopback to see which dependencies changed.

## Use your own CSV

With `palier[data]` installed, scaffold the sales starter:

```sh
palier init my_sales --template sales
```

Place your CSV file next to `my_sales/app.py` (for example `sales.csv` with `region,product,sales` columns), replace the sample `sales = p.data(...)` line with `sales = p.data("sales.csv")` (optionally add `p.bar(orders, x="product", y="sales", agg="sum")`), and run:

```sh
palier run my_sales/app.py
```

To freeze a checked HTML report for a specific filter state:

```sh
palier export html my_sales/app.py --param region=North --param product=A --strict -o report.html
```

## Build an app

- Pass a signal directly to an output. Read it with `value()` inside `@p.derived` for calculations or `@p.view` for structure. A top-level Python `if` runs at mount, not on every click.
- Use `p.query` for reads, `p.stream` for successive results and `p.command` for writes. Validate authorization and make durable writes idempotent in the application.
- Use `p.tabs(..., lazy=True)` or `p.navigation(...)` for on-demand views. Set `keep_alive=True` to suspend previously visited panels rather than unmounting them. Put shared filters above the panels and use distinct keys.
- Use `p.code`, `p.progress`, `p.image`, `p.expander` and `p.input(..., secret=True)` alongside charts, metrics and forms.
- Use `p.table(data, row_key="id")` for stable selections. Pass `table.filtered` to `p.download` to export search and sort (with optional `safe_formulas=True` for CSV and `excel_types="native"` for XLSX), or pass raw `bytes`/`str` with `filename=`. For large SQL results, see [remote tables](https://github.com/mohamed-laajaj/palier/blob/main/docs/REMOTE_TABLES.md). See [XLSX cell types](https://github.com/mohamed-laajaj/palier/blob/main/docs/REPORTS.md).
- Sessions live in the server's RAM and are not replicated across instances: run a single instance sized with `--workers`, or configure sticky sessions at your load balancer. See [operations](https://github.com/mohamed-laajaj/palier/blob/main/docs/OPERATIONS.md).
- Add `p.chat` for a conversation with your own handler. The included demos are local simulations, not hosted AI services. See [chat](https://github.com/mohamed-laajaj/palier/blob/main/docs/CHAT.md).

## Language and appearance

English is the default, regardless of browser language. Set `locale="fr"` on `p.page` or put the following in `palier.toml` beside the script. An explicit page choice wins. Use `p.locale()` for your own labels. Palier does not translate data, SQL, user text or model responses.

```toml
[ui]
locale = "fr-FR"
theme = "contrast"
```

Choose `default`, `contrast`, `editorial` or a local CSS file. `palier theme app.py` opens **Palier Studio** on loopback. `palier theme -o editor.html` creates an offline editor with no app connection. See the [Studio guide](https://github.com/mohamed-laajaj/palier/blob/main/docs/STUDIO.md).

## Commands available after installation

```sh
palier demo
palier init my_app --template quote
palier run my_app/app.py
palier export html my_app/app.py --param n=7 --strict -o quote.html
palier docs --llm
palier docs --json
```

Coming from Streamlit or Shiny for Python? Start with the [10-recipe transition guide](https://github.com/mohamed-laajaj/palier/blob/main/docs/FROM_STREAMLIT_SHINY.md).

HTML export mounts a fresh anonymous session. It embeds the displayed data, native charts, fonts and Plotly figures when used. It does not execute commands or resume a chat. Review the content before sharing. Only run scripts you trust. See [execution boundaries](https://github.com/mohamed-laajaj/palier/blob/main/docs/THREAT_MODEL.md).

## Examples in the source checkout

Run `palier run examples/reactive/<file>` from the repository. The wheel does not install these scripts. All datasets are synthetic.

| Start with | What to try | Extra |
|---|---|---|
| `app.py`, `reservations.py` | Reactive quote, concurrent seat booking in a local SQLite file | Base |
| `sales.py`, `retail.py`, `exploration.py` | CSV, cascading filters and lazy tabs | `data` |
| `sales_channels.py`, `charts.py` | Linked views and [eight native charts](https://github.com/mohamed-laajaj/palier/blob/main/docs/CHARTS.md) | `data` |
| `billing_dashboard.py`, `account_portfolio.py` | Filter 500,000 invoices, inspect a day and export rows | `data` |
| `billing_comparison.py`, `revenue_investigation.py` | Separate a revenue change from the August reassignment of Island to Central | `data` |
| `orders_sql.py` | Page through three million generated orders | `duckdb` |
| `chat.py`, `chat_actions.py`, `chat_history.py` | Calculated replies, confirmations and local conversation history | Base |
| `chat_analytics.py`, `chat_integrations.py`, `chat_sales.py` | Linked tables, simulated event streams and SQL snapshots | `data`; `duckdb` for sales |

## Development

From a checkout with Rust, Node.js and uv, see [CONTRIBUTING.md](https://github.com/mohamed-laajaj/palier/blob/main/CONTRIBUTING.md), install `python -m pip install -e ".[dev,postgres,bigquery,plotly]"` and run `bash scripts/devloop.sh --full`. Build with `uv run --no-project tools/native/build_wheel.py`. Use `python tools/native/check_wheel.py dist/palier-1.3.0-*.whl` for an isolated installation test. Browser tests also need Playwright, Chromium and WebKit.

[Compatibility](https://github.com/mohamed-laajaj/palier/blob/main/docs/COMPATIBILITY.md) · [Operations](https://github.com/mohamed-laajaj/palier/blob/main/docs/OPERATIONS.md) · [Sizing & performance](https://github.com/mohamed-laajaj/palier/blob/main/docs/SIZING.md) · [Container deployment and notices](https://github.com/mohamed-laajaj/palier/blob/main/docs/DEPLOYMENT.md) · [Dependency support](https://github.com/mohamed-laajaj/palier/blob/main/docs/DEPENDENCIES.md) · [Application errors](https://github.com/mohamed-laajaj/palier/blob/main/docs/ERRORS.md) · [Runtime configuration](https://github.com/mohamed-laajaj/palier/blob/main/docs/CONFIGURATION.md) · [Reactive runtime](https://github.com/mohamed-laajaj/palier/blob/main/docs/REACTIVITY.txt) · [Migration](https://github.com/mohamed-laajaj/palier/blob/main/docs/MIGRATION.md) · [Apache 2.0](https://github.com/mohamed-laajaj/palier/blob/main/LICENSE) · [Geist font license](https://github.com/mohamed-laajaj/palier/blob/main/server/web/fonts/OFL.txt)
