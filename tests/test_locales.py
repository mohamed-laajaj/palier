"""Project, page and theme priorities must agree in the session and in a snapshot."""

import pytest
from palier.config import load_project
from palier.export import export_html

BODY = """
p.text(p.locale())
p.metric("Total", Decimal("12345.67"), format="EUR")
p.metric("Exact", Decimal("123456789012345678.1234"))
p.metric("As supplied", "12,345.00 CAD")
"""


@pytest.mark.parametrize(
    ("project", "page", "locale", "style"),
    [
        ("", "", "en", "en-US"),
        ("", "p.page()", "en", "en-US"),
        ('locale="fr-FR"', "", "fr-FR", "fr-FR"),
        ('locale="fr"', "p.page()", "fr", "fr-FR"),
        ('locale="en"', 'p.page(locale="FR")', "fr", "fr-FR"),
        ('locale="fr"', 'p.page(locale="en-GB")', "en-GB", "en-US"),
        ('locale="de"', "", "de", "en-US"),
        ('theme="fr-FR.css"', "", "en", "fr-FR"),
        ('theme="en-US.css"', 'p.page(locale="fr-CA")', "fr-CA", "en-US"),
    ],
)
def test_locale_and_number_style_are_independent(tmp_path, mount, project, page, locale, style):
    if project:
        (tmp_path / "palier.toml").write_text("[ui]\n" + project, encoding="utf-8")
    for language in ("fr-FR", "en-US"):
        (tmp_path / f"{language}.css").write_text(f":root {{ --ligne-numbers: {language}; }}")
    script = f"import palier as p\nfrom decimal import Decimal\n{page}\n{BODY}"
    _, ops = mount(script)
    assert next(op["locale"] for op in ops if op["op"] == "page") == locale
    assert next(op["props"]["body"] for op in ops if op.get("kind") == "text") == locale
    metric = next(op["props"] for op in ops if op.get("kind") == "metric")
    assert (metric["number_kind"], metric["value"]) == ("EUR", "12345.67 €")
    doc, _ = export_html(script, str(tmp_path / "app.py"), strict=True)
    assert f'lang="{locale}" data-locale="{locale}" data-numbers="{style}"' in doc
    expected = (
        ("12 345,67\u00a0€", "123 456 789 012 345 678,1234")
        if style == "fr-FR"
        else ("12,345.67\u00a0€", "123,456,789,012,345,678.1234")
    )
    for value in (*expected, "12,345.00 CAD"):
        assert f'class="metric-value">{value}</div>' in doc


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_integer_euros_keep_every_digit_in_session_and_report(mount, tmp_path, sign, offset):
    amount = sign * (2**53 + offset)
    script = f'import palier as p\np.metric("Total", {amount}, format="EUR")'
    _, ops = mount(script)
    metric = next(op["props"] for op in ops if op.get("kind") == "metric")
    assert metric["value"] == f"{amount}.00 €"
    report, _ = export_html(script, str(tmp_path / "app.py"), strict=True)
    assert f'class="metric-value">{amount:,}.00\u00a0€</div>' in report


def test_numpy_integer_euros_keep_their_low_bits(mount):
    _, ops = mount("""
        import numpy as np
        import palier as p
        p.metric("Debit", np.int64(-(2**53 + 1)), format="EUR")
        p.metric("Credit", np.uint64(2**64 - 1), format="EUR")
    """)
    values = [op["props"]["value"] for op in ops if op.get("kind") == "metric"]
    assert values == ["-9007199254740993.00 €", "18446744073709551615.00 €"]


@pytest.mark.parametrize("value", ['""', '"fr_FR"', '"-en"', '"fr/fr"', "3", "false", "[]"])
def test_invalid_project_locale(tmp_path, value):
    (tmp_path / "palier.toml").write_text(f"[ui]\nlocale = {value}")
    with pytest.raises(ValueError, match="locale"):
        load_project(tmp_path / "app.py")


def test_localized_navigation_keeps_stable_destinations(mount, tmp_path):
    source = """import palier as p
p.page(locale="fr")
def home():
    p.page_link("Orders")
def orders():
    p.text("Deux commandes")
p.navigation({"Home": home, "Orders": orders}, keep_alive=True, labels={"Orders": "Commandes"})
"""
    _, ops = mount(source)
    props = next(op["props"] for op in ops if op.get("kind") == "tabs")
    assert props["labels"] == ["Home", "Orders"]
    assert props["page_labels"] == ["Home", "Commandes"]
    link = next(op["props"] for op in ops if op.get("kind") == "page_link")
    assert link["target"] == "Orders" and link["label"] == "Commandes"
    html, _ = export_html(source, str(tmp_path / "app.py"), strict=True, query={"page": ["Orders"]})
    assert 'class="page-name">Commandes<' in html and "Deux commandes" in html


@pytest.mark.parametrize("locale, count", [("en", "1 row"), ("fr", "1 ligne")])
def test_one_row_is_singular(tmp_path, locale, count):
    source = f'import palier as p\np.page(locale="{locale}")\np.table([{{"id": 1}}])'
    doc, _ = export_html(source, str(tmp_path / "app.py"), strict=True)
    assert f"data-table-count>{count}</span>" in doc
