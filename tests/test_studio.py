"""A chart filters data, not its neighbours. Studio edits a project, not the script."""

import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from palier.cli import main
from palier.config import load_project
from palier.export import export_html
from palier.studio import ProjectTheme, _configure, studio

from tools.studio.checks import (
    assert_retail_curve_contract,
    decode_svg_series,
    parse_svg_line_path,
    retail_ground_truth,
)

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "reactive"

CSS = "/* Palier-Ligne/1 %7B%7D */\n:root { --ligne-numbers: en-US; --pal-accent: #233344; }\n"


@pytest.mark.parametrize("sql", [False, True])
def test_direct_scope_is_carried_by_a_plan_not_by_matching_column_names(mount, tmp_path, sql):
    pytest.importorskip("polars")
    if sql:
        db = pytest.importorskip("duckdb")
        with db.connect(str(tmp_path / "test.db")) as conn:
            conn.execute(
                "create table sales as select * from (values ('Lyon',10,1),('Paris',20,2)) v(city,ca,day)"
            )
        data = f'p.data(p.sql.duckdb("sales", database={str(tmp_path / "test.db")!r}))'
    else:
        data = "p.data([dict(city='Lyon',ca=10,day=1),dict(city='Paris',ca=20,day=2)])"
    session, ops = mount(f"""
        import palier as p
        d = {data}
        city = p.state(p.Selection())
        p.metric("National", d.sum("ca"), key="all")
        p.metric("Local", d.where(city=city).sum("ca"), key="local")
        chart = p.bar(d, x="city", y="ca", bind=city, select="city", key="cities")
        scoped = d.where(city=chart.selection).select("city","ca","day").sort("day").limit(10)
        p.line(scoped, x="day", y="ca", key="line")
        p.table(scoped, key="detail", row_key="city")
        p.table(d, key="national")
        p.metric("Unrelated formula", p.derived(lambda: len(city())), key="indirect")
    """)
    session.settle()

    def fields():
        assert not [op["props"]["body"] for op in ops if op.get("kind") == "error"]
        return {op["id"]: op["props"] for op in ops if op.get("op") == "set"}

    initial = fields()
    assert {key for key, props in initial.items() if "filter_sources" in props} == {
        "k:local",
        "k:line",
        "k:detail",
    }
    for key in ("k:local", "k:line", "k:detail"):
        assert initial[key]["filter_sources"] == ["k:cities"]
    select = {"data_version": initial["k:cities"]["data_version"], "selection": {"rows": [0]}}
    ops.clear()
    session.update(session.prepare({"k:cities": select}))
    session.settle()
    change = fields()
    assert "k:all" not in change and "k:national" not in change
    assert change["k:local"]["value"] == "10" and change["k:detail"]["rows"] == 1
    assert change["k:detail"]["filter_sources"] == ["k:cities"]


@pytest.mark.parametrize(
    "original",
    [
        b"",
        b"# dashboard\n[sources]\nx = 'data.csv'\n",
        b'[ui]\nfont = "system"\n[sources]\ntheme = "new.csv"\n',
        b"[ui] # note\r\n theme  =  'contrast'  # keep me\r\n",
        b'ui.theme = "old.css" # keep me\n',
    ],
)
def test_edit_config_and_restore_exact_bytes(tmp_path, original):
    app = tmp_path / "app.py"
    app.write_text("import palier as p", encoding="utf-8")
    config = app.with_name("palier.toml")
    if original:
        config.write_bytes(original)
    target = app.with_name("theme.css")
    target.write_text("my own stylesheet", encoding="utf-8")
    project = ProjectTheme(app)
    before = project.revision
    saved = project.apply(before, CSS)
    assert app.read_text(encoding="utf-8") == "import palier as p"
    assert target.read_text(encoding="utf-8") == "my own stylesheet"
    assert saved["name"] == load_project(app).theme == "theme-2.css"
    new = app.with_name(saved["name"])
    assert new.read_text(encoding="utf-8") == CSS
    if b"# keep me" in original:
        assert b"# keep me" in config.read_bytes()
    if b"\r\n" in original:
        assert config.read_bytes().replace(b"\r\n", b"").count(b"\n") == 0
    with pytest.raises(ValueError, match="tab"):
        project.apply(before, CSS)
    saved = project.apply(saved["revision"], CSS.replace("en-US", "fr-FR"))
    assert new.read_text(encoding="utf-8") != CSS
    assert ProjectTheme(app).info()["css"] == new.read_text(encoding="utf-8")
    project.apply(saved["revision"], None)
    assert not new.exists() and target.read_text(encoding="utf-8") == "my own stylesheet"
    assert config.read_bytes() == original if original else not config.exists()


def test_refuse_concurrent_changes_ambiguous_config_and_unsafe_style(tmp_path):
    app = tmp_path / "app.py"
    app.touch()
    project = ProjectTheme(app)
    with pytest.raises(ValueError):
        _configure(b'ui = {theme = "contrast"}\n', "theme.css")
    with pytest.raises(ValueError, match="Invalid"):
        project.apply(project.revision, CSS + "@import 'https://example.org/a';")
    assert not project.target.exists() and not project.config.exists()
    project.config.write_text("# concurrent edit", encoding="utf-8")
    with pytest.raises(ValueError, match="disk"):
        project.apply(project.revision, CSS)
    assert not project.target.exists()
    project = ProjectTheme(app)
    project.apply(project.revision, CSS)
    project.target.write_text("external", encoding="utf-8")
    for value in (None, CSS):
        with pytest.raises(ValueError):
            project.apply(project.revision, value)
    assert project.target.read_text(encoding="utf-8") == "external"
    assert load_project(app).theme == project.target.name


def test_studio_origin_and_file_boundary(tmp_path):
    app = tmp_path / "app.py"
    app.write_text("secret = 42", encoding="utf-8")
    with studio(app, launch=False) as host:
        url = host.studio_origin
        assert url.startswith("http://127.0.0.1:")
        with urllib.request.urlopen(url + "/project", timeout=3) as response:
            data = json.load(response)
            assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
        with urllib.request.urlopen(url + "/?lang=fr", timeout=3) as response:
            assert b"Palier Studio" in response.read()
        token = data["revision"]
        headers = {"Content-Type": "text/css", "Origin": url, "X-Palier-Studio": token}
        for target, overrides in [
            ("/app.py", {}),
            ("/save", {"Origin": url + "1"}),
            ("/save", {"Host": "localhost"}),
            ("/save", {"X-Palier-Studio": "wrong"}),
            ("/save", {"Content-Type": "text/plain"}),
        ]:
            req = urllib.request.Request(
                url + target, headers=headers | overrides, data=None if target == "/app.py" else CSS.encode()
            )
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(req, timeout=3)
            assert error.value.code in (403, 404, 409)
        assert not (tmp_path / "palier.toml").exists()
        req = urllib.request.Request(url + "/save", headers=headers, data=CSS.encode())
        with urllib.request.urlopen(req, timeout=3) as response:
            assert json.load(response)["canRestore"]
        assert load_project(app).theme == "theme.css"


def test_number_formats_keep_precision_and_ignore_strings_in_snapshot(tmp_path):
    (tmp_path / "theme.css").write_text(CSS, encoding="utf-8")
    (tmp_path / "palier.toml").write_text('[ui]\ntheme="theme.css"', encoding="utf-8")
    html, _ = export_html(
        """
import palier as p
p.metric("Budget", 2456, format="EUR")
p.metric("Nombre", 9007199254740993)
p.metric("Code", "00023456")
p.metric("Autre", 6543, format="08d")
p.table([{"Ventes": 12345, "Identifiant": "002345"}])
""",
        str(tmp_path / "app.py"),
        strict=True,
    )
    for value in ["2,456.00\u00a0€", "9,007,199,254,740,993", "00023456", "00006543", "12,345", "002345"]:
        assert f">{value}<" in html


def test_app_mode_never_exports_an_editor_instead(tmp_path):
    app = tmp_path / "app.py"
    app.touch()
    out = tmp_path / "editor.html"
    with pytest.raises(SystemExit) as result:
        main(["theme", str(app), "--out", str(out)])
    assert result.value.code == 2 and not out.exists()


def _synthetic_line_state(values: list[float], *, svg_width: int, plot_width: int | None = None) -> dict:
    """Render a deterministic SVG line state matching server/web/chart.js geometry."""
    pad_left, right, pad_top, height, pad_bottom = 49.0, 16.0, 20.0, 300.0, 30.0
    inner_w = max(40.0, svg_width - pad_left - right)
    inner_h = height - pad_top - pad_bottom
    high = 8000.0
    n = len(values)
    coords = []
    for i, val in enumerate(values):
        x = pad_left + (inner_w * i) / (n - 1)
        y = pad_top + inner_h * (1.0 - val / high)
        coords.append(f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}")
    y_ticks = [
        {"text": f"{tick:,}", "y": pad_top + inner_h * (1.0 - tick / high)}
        for tick in (0, 2000, 4000, 6000, 8000)
    ]
    return {
        "d": "".join(coords),
        "svg_width": svg_width,
        "plot_width": svg_width if plot_width is None else plot_width,
        "view_box": f"0 0 {svg_width} 300",
        "y_ticks": y_ticks,
    }


def test_retail_oracle_accepts_width_only_changes_and_rejects_data_mutations():
    truth = retail_ground_truth(EXAMPLES / "retail.csv")
    assert truth["total_rows"] == 360 and truth["city_rows"] == 60
    assert truth["metrics"] == ["94,943.00 €", "2,412", "3,656", "39.36 €"]
    assert len(truth["daily_x"]) == 30 and truth["daily_x"][0] == 1 and truth["daily_x"][-1] == 30

    at_698 = _synthetic_line_state(truth["daily_revenue"], svg_width=698)
    at_598 = _synthetic_line_state(truth["daily_revenue"], svg_width=598)
    at_312 = _synthetic_line_state(truth["daily_revenue"], svg_width=312)
    assert at_698["d"] != at_598["d"] and at_698["d"] != at_312["d"]

    decoded, _ = decode_svg_series(at_698["d"], at_698["y_ticks"])
    assert len(parse_svg_line_path(at_698["d"])) == 30
    assert all(abs(a - b) < 3.5 for a, b in zip(decoded, truth["daily_revenue"]))

    table_rows = [[str(d), f"{round(v):,}"] for d, v in zip(truth["daily_x"], truth["daily_revenue"])]
    post_frames = [
        {"op": "set", "kind": "chart", "id": "v:bar"},
        {"op": "set", "kind": "dataframe", "id": "v:grid"},
    ]

    # Same settled width passes all business + geometry assertions.
    assert_retail_curve_contract(
        at_698,
        at_698,
        expected_daily=truth["daily_revenue"],
        expected_metrics=truth["metrics"],
        actual_metrics=truth["metrics"],
        expected_days=truth["daily_x"],
        ws_daily_x=truth["daily_x"],
        ws_daily_values=truth["daily_revenue"],
        ws_post_select_frames=post_frames,
        daily_chart_id="v:line",
        metric_ids={"v:m1", "v:m2", "v:m3", "v:m4"},
        data_table_rows=table_rows,
    )

    # Harmless width-only differences (e.g. 598px -> 698px or 698px -> 312px) pass when settled.
    for other in (at_598, at_312):
        assert_retail_curve_contract(
            other,
            at_698,
            expected_daily=truth["daily_revenue"],
            expected_metrics=truth["metrics"],
            actual_metrics=truth["metrics"],
        )

    # Matching coordinates alone do not draw a line. Each additional M lifts
    # the pen, even when the new viewport justifies different coordinates.
    for broken in (at_598["d"].replace("L", "M"), at_598["d"].replace("L", "M", 1)):
        with pytest.raises(ValueError, match="continuous"):
            assert_retail_curve_contract(
                at_698, {**at_598, "d": broken}, expected_daily=truth["daily_revenue"],
                expected_metrics=truth["metrics"], actual_metrics=truth["metrics"],
            )
    for event in ({"op": "snapshot", "elements": []}, {"op": "set", "kind": "error"}):
        with pytest.raises(AssertionError, match="Unexpected"):
            assert_retail_curve_contract(
                at_698, at_598, expected_daily=truth["daily_revenue"],
                expected_metrics=truth["metrics"], actual_metrics=truth["metrics"],
                ws_post_select_frames=[*post_frames, event],
            )

    # Unsettled transient layout (svg_width=598 while plot_width=698) is explicitly rejected.
    unsettled = _synthetic_line_state(truth["daily_revenue"], svg_width=598, plot_width=698)
    with pytest.raises(AssertionError, match="Unsettled SVG geometry"):
        assert_retail_curve_contract(
            unsettled,
            at_698,
            expected_daily=truth["daily_revenue"],
            expected_metrics=truth["metrics"],
            actual_metrics=truth["metrics"],
        )

    # Deliberate single-day data mutation (+250 EUR on day 5) is caught by the SVG oracle.
    mutated_daily = list(truth["daily_revenue"])
    mutated_daily[4] += 250.0
    mutated_curve = _synthetic_line_state(mutated_daily, svg_width=698)
    with pytest.raises(AssertionError, match="Rendered SVG curve"):
        assert_retail_curve_contract(
            at_698,
            mutated_curve,
            expected_daily=truth["daily_revenue"],
            expected_metrics=truth["metrics"],
            actual_metrics=truth["metrics"],
        )

    # Deliberate city-filtered curve (Lyon only) is caught even at a different width.
    lyon_curve = _synthetic_line_state(truth["city_daily_revenue"], svg_width=598)
    with pytest.raises(AssertionError, match="Rendered SVG curve"):
        assert_retail_curve_contract(
            at_698,
            lyon_curve,
            expected_daily=truth["daily_revenue"],
            expected_metrics=truth["metrics"],
            actual_metrics=truth["metrics"],
        )

    # Server invalidation of the daily line chart or KPIs on city selection is rejected.
    with pytest.raises(AssertionError, match="invalidated"):
        assert_retail_curve_contract(
            at_698,
            at_698,
            expected_daily=truth["daily_revenue"],
            expected_metrics=truth["metrics"],
            actual_metrics=truth["metrics"],
            ws_post_select_frames=[*post_frames, {"op": "set", "kind": "chart", "id": "v:line"}],
            daily_chart_id="v:line",
            metric_ids={"v:m1"},
        )
    with pytest.raises(AssertionError, match="KPI metrics were invalidated"):
        assert_retail_curve_contract(
            at_698,
            at_698,
            expected_daily=truth["daily_revenue"],
            expected_metrics=truth["metrics"],
            actual_metrics=truth["metrics"],
            ws_post_select_frames=[*post_frames, {"op": "set", "kind": "metric", "id": "v:m1"}],
            daily_chart_id="v:line",
            metric_ids={"v:m1"},
        )

    # Data table mismatch or KPI mismatch is rejected.
    bad_rows = [list(r) for r in table_rows]
    bad_rows[0][1] = "9,999"
    with pytest.raises(AssertionError, match="data table diverged"):
        assert_retail_curve_contract(
            at_698,
            at_698,
            expected_daily=truth["daily_revenue"],
            expected_metrics=truth["metrics"],
            actual_metrics=truth["metrics"],
            expected_days=truth["daily_x"],
            data_table_rows=bad_rows,
        )
    with pytest.raises(AssertionError, match="KPIs diverged"):
        assert_retail_curve_contract(
            at_698,
            at_698,
            expected_daily=truth["daily_revenue"],
            expected_metrics=truth["metrics"],
            actual_metrics=["15,000.00 €", "400", "600", "37.50 €"],
        )


def test_retail_app_city_selection_updates_only_grid_not_daily_series_or_kpis(mount, tmp_path):
    """Protocol-level contract: selecting Lyon filters only the table and preserves daily series & KPIs."""
    pytest.importorskip("polars")
    truth = retail_ground_truth(EXAMPLES / "retail.csv")
    (tmp_path / "retail.csv").write_bytes((EXAMPLES / "retail.csv").read_bytes())
    source = (EXAMPLES / "retail.py").read_text(encoding="utf-8")
    session, ops = mount(source)
    session.settle()

    initial = {op["id"]: op for op in ops if op.get("op") == "set"}
    metrics = [op["props"]["value"] for op in initial.values() if op.get("kind") == "metric"]
    assert metrics == [v.replace(",", "") for v in truth["metrics"]]
    line = next(op for op in initial.values() if op.get("kind") == "chart" and op["props"]["mark"] == "line")
    bar = next(op for op in initial.values() if op.get("kind") == "chart" and op["props"]["mark"] == "bar")
    grid = next(op for op in initial.values() if op.get("kind") == "dataframe")
    assert line["props"]["x"] == truth["daily_x"]
    assert line["props"]["series"][0]["values"] == truth["daily_revenue"]
    assert grid["props"]["rows"] == truth["total_rows"]

    lyon_index = bar["props"]["x"].index("Lyon")
    ops.clear()
    session.update(
        session.prepare({bar["id"]: {"data_version": bar["props"]["data_version"], "selection": {"rows": [lyon_index]}}})
    )
    session.settle()

    updated_ids = {op["id"] for op in ops if op.get("op") in ("set", "del")}
    metric_ids = {op["id"] for op in initial.values() if op.get("kind") == "metric"}
    assert line["id"] not in updated_ids
    assert not (metric_ids & updated_ids)
    updated_grid = next(op for op in reversed(ops) if op.get("id") == grid["id"] and op.get("op") == "set")
    assert updated_grid["props"]["rows"] == truth["city_rows"]
