"""The source and row-access contract is the same in both guides, and both run."""

import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from palier.config import load_project
from palier.dataset.sql import Compiler
from palier.export import export_html
from palier.reference import guide
from palier.ui.warehouse import configured
from palier.user import UserContext

pytest.importorskip("polars")
pytest.importorskip("duckdb")

ROOT = Path(__file__).resolve().parents[1]
GUIDES = {
    "en": ("docs/REACTIVITY.txt", "Named sources and row access"),
    "fr": ("docs/fr/REACTIVITY.txt", "Sources nommées et droits sur les lignes"),
}
PEOPLE = {
    "alice, role north": UserContext(True, "alice", roles=("north",)),
    "alice, no role": UserContext(True, "alice"),
    "carol, role north": UserContext(True, "carol", roles=("north",)),
    "anonymous": UserContext(),
}
FRENCH = {
    "alice, rôle north": "alice, role north",
    "alice, sans rôle": "alice, no role",
    "carol, rôle north": "carol, role north",
    "anonyme": "anonymous",
}
ALICE = PEOPLE["alice, role north"]


def section(language):
    path, title = GUIDES[language]
    text = (ROOT / path).read_text(encoding="utf-8")
    body = text.split(f"\n{title}\n", 1)[1].split("\n", 1)[1]
    following = re.search(r"\n[^\n]+\n-{5,}\n", body)
    return body[: following.start()]


def example(language, marker):
    """The one indented example of the section which contains this marker."""
    blocks = re.findall(r"(?:^ {4}.*\n(?:\n(?= {4}))*)+", section(language), re.MULTILINE)
    found = [textwrap.dedent(block) for block in blocks if marker in block]
    assert len(found) == 1, (language, marker)
    return found[0]


def expected(language):
    """The results the guide promises to each identity."""
    lines = example(language, "North, South").splitlines()[1:]
    rows = {}
    for line in filter(None, lines):
        who, regions, count, revenue = re.split(r"\s{2,}", line.strip())
        regions = [] if regions in ("none", "aucune") else regions.split(", ")
        rows[FRENCH.get(who, who)] = (regions, count, revenue)
    assert set(rows) == set(PEOPLE)
    return rows


@pytest.fixture
def project(tmp_path, monkeypatch):
    """The guide's own configuration and data script, run beside the app."""

    def install(language):
        (tmp_path / "palier.toml").write_text(example(language, "[sources]"), encoding="utf-8")
        (tmp_path / "make_data.py").write_text(example(language, "import duckdb"), encoding="utf-8")
        subprocess.run([sys.executable, "make_data.py"], cwd=tmp_path, check=True, timeout=60)
        monkeypatch.chdir(tmp_path)
        return tmp_path

    return install


def last(ops):
    return {op["id"]: op for op in ops if "id" in op and "kind" in op}.values()


def metrics(ops):
    return [op["props"]["value"] for op in last(ops) if op["kind"] == "metric"]


def test_both_guides_give_the_same_configuration_data_and_results():
    for marker in ("[sources]", "import duckdb"):
        assert example("en", marker) == example("fr", marker), marker
    assert expected("en") == expected("fr")
    for term in ("[sources]", "[warehouses.", "user_column", "role_column", "dsn_env", "policy="):
        for text in (section("en"), section("fr")):
            assert term in text, term
    for term in ("[sources]", "[warehouses.name]", "user_column", "role_column", "ignore palier.toml"):
        assert term in guide(), term


@pytest.mark.parametrize("language", GUIDES)
def test_guide_journey_shows_each_identity_only_its_rows(language, project, mount):
    project(language)
    for who, (regions, count, revenue) in expected(language).items():
        app, ops = mount(example(language, 'p.data("targets")'), user=PEOPLE[who])
        app.settle()
        assert not [op for op in ops if op.get("kind") == "error"], who
        assert metrics(ops) == [count, revenue], who
        menu = next(op["props"] for op in last(ops) if op["kind"] == "multiselect")
        assert menu["options"] == regions, who
        chart = next(op["props"] for op in last(ops) if op["kind"] == "chart")
        assert chart["x"] == regions, who
        assert chart["series"][0]["values"] == ([100, 25] if regions else []), who
        tables = [op["props"] for op in last(ops) if op["kind"] == "dataframe"]
        restricted = next(table["rows"] for table in tables if table.get("row_key") == "id")
        unrestricted = next(table["rows"] for table in tables if "row_key" not in table)
        assert (restricted, unrestricted) == (int(count), 2), who


@pytest.mark.parametrize("language", GUIDES)
def test_guide_source_built_in_code_carries_only_its_own_policy(language, project, mount, tmp_path, monkeypatch):
    project(language)
    source = example(language, "p.sql.duckdb(")
    unrestricted = re.sub(r"\n\s*policy=.*,", "", source)
    assert unrestricted != source
    # Run from elsewhere: the anchored path of the example still finds the data.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    for who, count in [("alice, role north", "3"), ("carol, role north", "0"), ("anonymous", "0")]:
        app, ops = mount(source, user=PEOPLE[who])
        app.settle()
        assert metrics(ops) == [count], who
    # Neither the rule of palier.toml nor its folder follows the source.
    app, ops = mount(unrestricted, user=UserContext())
    app.settle()
    assert metrics(ops) == ["4"]
    bare = 'import palier as p\np.metric("n", p.data(p.sql.duckdb("sales", database="demo.duckdb")).count())'
    app, ops = mount(bare, user=ALICE)
    app.settle()
    assert not metrics(ops) and any(op.get("kind") == "error" for op in ops)


def test_filters_statements_and_scope_keep_the_rule(project, mount, error_detail):
    project("en")
    head = 'import palier as p\nsales = p.data("sales", scope="global")\n'
    own = head + 'own = p.sql.duckdb("sales", database="demo.duckdb", policy=lambda user: {"owner": user.id})\n'
    app, ops = mount(head + 'p.metric("n", sales.where(owner="bob").count())', user=ALICE)
    app.settle()
    assert metrics(ops) == ["0"]
    app, ops = mount(head + "p.text(p.derived(lambda: sales.frame._scope))", user=ALICE)
    app.settle()
    assert [op["props"]["body"] for op in last(ops) if op["kind"] == "text"] == ["user"]
    for statement, measure, value in [
        ("SELECT * FROM sales", "sum", "165"),
        # Computed below the rule: the total also adds what alice may not read.
        ("SELECT owner, sum(amount) OVER () AS amount FROM sales", "max", "172"),
    ]:
        app, ops = mount(own + f'p.metric("n", p.sql.query(own, "{statement}").{measure}("amount"))', user=ALICE)
        app.settle()
        assert metrics(ops) == [value], statement
    # A name of palier.toml is not a source for a statement.
    app, ops = mount(head + 'p.metric("n", p.sql.query(sales, "SELECT * FROM sales").count())', user=ALICE)
    app.settle()
    assert not metrics(ops)
    assert ["SQL source" in error_detail(op) for op in ops if op.get("kind") == "error"] == [True]
    # A statement which drops the access column is refused, never read unfiltered.
    app, ops = mount(own + 'p.metric("n", p.sql.query(own, "SELECT id, amount FROM sales").count())', user=ALICE)
    app.settle()
    failures = [error_detail(op) for op in ops if op.get("kind") == "error"]
    assert not metrics(ops) and failures and "owner" in failures[0]


def test_guide_export_holds_no_row_of_a_restricted_source(project):
    folder = project("en")
    path = folder / "app.py"
    path.write_text(example("en", 'p.data("targets")'), encoding="utf-8")
    html, _ = export_html(path.read_text(encoding="utf-8"), str(path), strict=True)
    assert re.findall(r'class="metric-value"[^>]*>([^<]*)<', html) == ["0", "0"]


@pytest.mark.parametrize("language", GUIDES)
def test_every_declared_driver_parses_with_its_rule(language, tmp_path, monkeypatch):
    (tmp_path / "palier.toml").write_text(example(language, "[sources]"), encoding="utf-8")
    monkeypatch.setenv("APP_POSTGRES_DSN", "postgresql://example.invalid/demo")
    filters = {}
    for name, options in load_project(tmp_path / "app.py").warehouses:
        source = configured(dict(options), tmp_path)
        filters[name] = (source.dialect, Compiler(source, ALICE).base.partition(" WHERE ")[2])
        nobody = Compiler(source, UserContext()).base
        assert nobody.endswith(" WHERE FALSE") == (name != "invoices"), name
    assert filters == {
        "sales": ("duckdb", '"owner" = ? AND "team" IN (?)'),
        "orders": ("postgres", '"team" IN ($1)'),
        "invoices": ("bigquery", ""),
    }


def test_configuration_refusals_of_the_guide(project, monkeypatch, tmp_path):
    project("en")
    config = tmp_path / "palier.toml"
    text = config.read_text(encoding="utf-8")
    orders = dict(dict(load_project(tmp_path / "app.py").warehouses)["orders"])
    monkeypatch.delenv("APP_POSTGRES_DSN", raising=False)
    with pytest.raises(ValueError, match="APP_POSTGRES_DSN"):
        configured(orders, tmp_path)
    with pytest.raises(ValueError, match="dsn_env"):
        configured({**orders, "dsn": "postgresql://example.invalid/demo"}, tmp_path)
    config.write_text(text.replace("[warehouses.sales]", "[warehouses.targets]"), encoding="utf-8")
    with pytest.raises(ValueError, match="distinct"):
        load_project(tmp_path / "app.py")
