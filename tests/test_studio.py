"""A chart filters data, not its neighbours. Studio edits a project, not the script."""

import json
import urllib.error
import urllib.request

import pytest
from palier.cli import main
from palier.config import load_project
from palier.export import export_html
from palier.studio import ProjectTheme, _configure, studio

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
    app.write_text("import palier as p")
    config = app.with_name("palier.toml")
    if original:
        config.write_bytes(original)
    target = app.with_name("theme.css")
    target.write_text("my own stylesheet")
    project = ProjectTheme(app)
    before = project.revision
    saved = project.apply(before, CSS)
    assert app.read_text() == "import palier as p"
    assert target.read_text() == "my own stylesheet"
    assert saved["name"] == load_project(app).theme == "theme-2.css"
    new = app.with_name(saved["name"])
    assert new.read_text() == CSS
    if b"# keep me" in original:
        assert b"# keep me" in config.read_bytes()
    if b"\r\n" in original:
        assert config.read_bytes().replace(b"\r\n", b"").count(b"\n") == 0
    with pytest.raises(ValueError, match="tab"):
        project.apply(before, CSS)
    saved = project.apply(saved["revision"], CSS.replace("en-US", "fr-FR"))
    assert new.read_text() != CSS
    assert ProjectTheme(app).info()["css"] == new.read_text()
    project.apply(saved["revision"], None)
    assert not new.exists() and target.read_text() == "my own stylesheet"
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
    project.config.write_text("# concurrent edit")
    with pytest.raises(ValueError, match="disk"):
        project.apply(project.revision, CSS)
    assert not project.target.exists()
    project = ProjectTheme(app)
    project.apply(project.revision, CSS)
    project.target.write_text("external")
    for value in (None, CSS):
        with pytest.raises(ValueError):
            project.apply(project.revision, value)
    assert project.target.read_text() == "external"
    assert load_project(app).theme == project.target.name


def test_studio_origin_and_file_boundary(tmp_path):
    app = tmp_path / "app.py"
    app.write_text("secret = 42")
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
    (tmp_path / "theme.css").write_text(CSS)
    (tmp_path / "palier.toml").write_text('[ui]\ntheme="theme.css"')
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
    for value in ["2,456.00 €", "9,007,199,254,740,993", "00023456", "00006543", "12,345", "002345"]:
        assert f">{value}<" in html


def test_app_mode_never_exports_an_editor_instead(tmp_path):
    app = tmp_path / "app.py"
    app.touch()
    out = tmp_path / "editor.html"
    with pytest.raises(SystemExit) as result:
        main(["theme", str(app), "--out", str(out)])
    assert result.value.code == 2 and not out.exists()
