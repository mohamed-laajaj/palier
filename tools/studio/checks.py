"""Bilingual acceptance checks for installed apps and Studio. All projects are disposable."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

from palier.config import load_project
from palier.export import export_script_to_html
from playwright.sync_api import expect

from tools.native.browser import client, layout, serve
from tools.native.check_wheel import serve as serve_cli

EXAMPLES = Path(__file__).resolve().parents[2] / "examples/reactive"
SCRIPT = """import palier as p
from decimal import Decimal
p.metric("Total", Decimal("12345.67"), format="EUR")
p.metric("Exact", Decimal("123456789012345678.1234"))
p.metric("Source", "12,345.00 CAD")
p.table(p.data([{"id":"A", "value":1}, {"id":"B", "value":2}]), row_key="id", key="records")
"""


def check_locale(page, language, *, offline=False):
    fr = language.startswith("fr")
    expect(page.locator("html")).to_have_attribute("lang", language)
    expect(page.locator(".metric-value")).to_have_text(
        [
            "12 345,67 €" if fr else "12,345.67 €",
            "123 456 789 012 345 678,1234" if fr else "123,456,789,012,345,678.1234",
            "12,345.00 CAD",
        ]
    )
    search = "Rechercher dans le tableau" if fr else ("Filter table rows" if offline else "Search table")
    field = page.get_by_role("searchbox", name=search)
    field.fill("B")
    counter = page.locator("[data-table-count]" if offline else ".table-count")
    expect(counter).to_have_text("1 / 2 lignes" if fr else "1 / 2 rows")
    field.fill("absent")
    expect(page.locator(".pal-table-empty:visible" if offline else ".table-empty:visible")).to_contain_text(
        "Aucune ligne" if fr else "No match"
    )
    field.fill("")
    expect(counter).to_have_text("2 lignes" if fr else "2 rows")


def locales(browser, folder):
    folder.mkdir()
    script = folder / "app.py"
    html = folder / "snapshot.html"
    config = folder / "palier.toml"
    for project, override, language in (
        ("", "", "en"),
        ("fr-FR", "", "fr-FR"),
        ("fr", "en", "en"),
        ("en", "fr", "fr"),
    ):
        if project:
            config.write_text(f'[ui]\nlocale = "{project}"\n')
        page_call = f'p.page(locale="{override}")\n' if override else ""
        script.write_text(SCRIPT.replace("p.metric", page_call + "p.metric", 1), encoding="utf-8")
        with serve(script) as url, client(browser, url) as page:
            check_locale(page, language)
            page.reload()
            check_locale(page, language)
        export_script_to_html(script, html, strict=True)
        with client(browser, html.as_uri()) as page:
            page.context.set_offline(True)
            check_locale(page, language, offline=True)
    return {"app_locales": ["en", "fr-FR", "fr"], "page_override": True, "reload": True, "offline": True}


def studio(browser, folder):
    folder.mkdir()
    editor = folder / "editor.html"
    subprocess.run([sys.executable, "-m", "palier", "theme", "-o", str(editor)], check=True)
    downloaded = folder / "import.css"
    with client(browser, editor.as_uri()) as page:
        page.context.set_offline(True)
        frame = page.frame_locator("#app")
        expect(frame.locator("h1")).to_have_text("Sales")
        expect(page.locator("html")).to_have_attribute("lang", "en")
        page.locator("#language").select_option("fr")
        expect(frame.locator("h1")).to_have_text("Ventes")
        expect(page.locator("#undo")).to_have_accessible_name("Annuler")
        expect(page.locator("#save")).to_have_text("Télécharger le CSS")
        page.locator('[data-example="contrast"]').click()
        page.locator("#name").fill("Blue Lake")
        page.locator("#name").blur()
        page.locator("#undo").click()
        expect(page.locator("#name")).not_to_have_value("Blue Lake")
        page.locator("#redo").click()
        expect(page.locator("#name")).to_have_value("Blue Lake")
        with page.expect_download() as job:
            page.locator("#save").click()
        assert job.value.suggested_filename == "theme.css"
        job.value.save_as(downloaded)
        css = downloaded.read_text(encoding="utf-8")
        assert "Palier-Ligne/1" in css and "Blue Lake" in unquote(css)
        page.locator('[data-example="default"]').click()
        page.locator("#sheet").set_input_files(downloaded)
        expect(page.locator("#name")).to_have_value("Blue Lake")
        page.locator("#language").select_option("en")
        expect(frame.locator("h1")).to_have_text("Sales")
        expect(page.locator("#undo")).to_have_accessible_name("Undo")
        expect(page.locator("#name")).to_have_value("Blue Lake")
        layout(page)

    # Reuse the installed-package harness so both modes exercise the same CLI and CSP.
    cli = Path(sys.executable).with_name("palier.exe" if os.name == "nt" else "palier")
    script = folder / "charts.py"
    code = SCRIPT.encode()
    script.write_bytes(code)
    config = folder / "palier.toml"
    original = b'[ui]\r\nlocale = "fr-FR" # preserve\r\n'
    config.write_bytes(original)
    existing = folder / "theme.css"
    existing.write_bytes(b"/* personal theme */")
    new = folder / "theme-2.css"
    with serve_cli(str(cli), folder, os.environ.copy(), studio=True) as port:
        with client(browser, f"http://127.0.0.1:{port}/") as page:
            expect(page.locator("#language")).to_have_value("fr")
            expect(page.locator("#save")).to_have_text("Enregistrer")
            frame = page.frame_locator("#app")
            expect(frame.locator(".metric-value").first).to_have_text("12 345,67 €")
            page.locator("#sheet").set_input_files(downloaded)
            expect(page.locator("#name")).to_have_value("Blue Lake")
            page.locator("#save").click()
            page.get_by_text("Fichiers du projet", exact=True).click()
            expect(page.locator("#restore")).to_be_visible()
            assert load_project(script).theme == new.name
            assert "Blue Lake" in unquote(new.read_text(encoding="utf-8"))
            assert script.read_bytes() == code and existing.read_bytes() == b"/* personal theme */"
            page.goto(f"http://127.0.0.1:{port}/?lang=en")
            expect(page.locator("#language")).to_have_value("en")
            expect(page.locator("#name")).to_have_value("Blue Lake")
            page.locator("#language").select_option("en")
            page.get_by_text("Project files", exact=True).click()
            expect(page.locator("#restore")).to_have_text("Restore original theme")
            page.locator("#restore").click()
            expect(page.locator("#restore")).to_be_hidden()
            assert config.read_bytes() == original and not new.exists()
    return {"offline": True, "import": True, "save": True, "restore": True, "languages": ["en", "fr"]}


def examples(browser, folder):
    """Focus on the interactions a static mount or an aggregate check cannot see."""
    folder.mkdir()
    for path in EXAMPLES.iterdir():
        if path.suffix in (".py", ".csv"):
            shutil.copyfile(path, folder / path.name)
    config = folder / "palier.toml"
    with serve(folder / "retail.py") as url, client(browser, url) as page:
        grid = page.locator(".scroller")
        expect(grid).to_have_attribute("aria-rowcount", "361")
        expect(page.locator(".rows .cell").first).to_be_visible()
        metrics = page.locator(".metric-value").all_text_contents()
        curve = page.locator(".chart .line").first.get_attribute("d")
        city = page.locator(".chart .axis-layer").get_by_text("Lyon", exact=True).first
        city.hover()
        expect(page.locator(".pal-table.pal-impact")).to_have_count(1)
        expect(page.locator(".metric.pal-impact, .chart.pal-impact")).to_have_count(0)
        page.locator(".chart-selection").select_option(label="Lyon")
        scope = page.locator(".pal-scope")
        expect(scope).to_contain_text("Lyon")
        expect(grid).to_have_attribute("aria-rowcount", "61")
        expect(page.locator(".rows .row").first).to_contain_text("Lyon")
        assert metrics == page.locator(".metric-value").all_text_contents()
        assert page.locator(".chart .line").first.get_attribute("d") == curve
        scope.press("Enter")
        expect(grid).to_have_attribute("aria-rowcount", "361")
        page.locator(".pal-undo button").first.click()
        expect(scope).to_contain_text("Lyon")
        layout(page)

    with serve(folder / "sales_channels.py") as url, client(browser, url) as page:
        reader = page.locator('.chart[data-mark="line"] .point-value input')
        expect(reader).to_have_attribute("max", "5")
        total = page.locator(".metric-value").first
        reader.press("Home")
        expect(total).to_have_text("1,058")
        reader.press("Enter")
        expect(total).to_have_text("892")
        expect(page.locator(".chart-title").last).to_contain_text("January")
        expect(reader).to_be_focused()
        reader.press("Enter")
        expect(total).to_have_text("1,058")
        layout(page)

    config.write_text('[ui]\nlocale = "fr"\ntheme = "contrast"\n')
    with serve(folder / "account_portfolio.py") as url, client(browser, url) as page:
        link = page.locator(".page-link")
        expect(link).to_contain_text("500 000")
        page.locator(".chart-selection").select_option(label="North")
        expect(link).to_contain_text("126 364")
        reader = page.locator('.chart[data-mark="line"] .point-value input')
        reader.press("Home")
        reader.press("ArrowRight")
        reader.press("Enter")
        expect(link).to_contain_text("1 059")
        link.click()
        expect(page.get_by_role("region", name="Factures", exact=True)).to_be_focused()
        assert page.url.endswith("#page=Invoices")
        grid = page.locator(".scroller")
        expect(grid).to_have_attribute("aria-rowcount", "1060")
        keys = grid.locator(".row-key")
        first, second = keys.first.inner_text(), keys.nth(1).inner_text()
        keys.first.click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text(first)
        expect(dialog.get_by_role("button", name="Ligne précédente")).to_be_disabled()
        page.keyboard.press("ArrowRight")
        expect(dialog).to_contain_text(second)
        expect(dialog.locator("footer")).to_contain_text("2 / 1 059")
        page.keyboard.press("Escape")
        expect(grid).to_be_focused()
        grid.press("Alt+Enter")
        expect(dialog).to_contain_text(second)
        page.keyboard.press("Escape")
        page.go_back()
        expect(page.locator(".page-nav [aria-current]")).to_have_text("Synthèse")
        expect(link).to_contain_text("1 059")

    config.write_text('[ui]\nlocale = "en"\n')
    with serve(folder / "billing_comparison.py") as url, client(browser, url) as page:
        expect(page.locator(".metric-value").first).to_have_text("30,589,052 €")
        expect(page.locator(".line[stroke-dasharray]")).to_have_count(1)
        expect(page.locator(".zero-axis")).to_have_count(1)
        expect(page.locator(".rows .row")).to_have_count(6)
        for scheme in ("dark", "light"):
            page.emulate_media(color_scheme=scheme)
            layout(page)
        page.locator(".page-nav").get_by_text("Invoices").click()
        expect(page.locator(".row-key").first).to_be_visible()
        page.locator(".page-nav").get_by_text("My views").click()
        expect(page.locator('[data-id="k:save"]')).to_be_visible()

    with serve(folder / "revenue_investigation.py") as url, client(browser, url) as page:
        expect(page.locator('[data-id="k:constant"] .metric-value')).to_have_text("+3,761 €")
        correction = page.locator('[data-id="k:correction"]')
        correction.click()
        expect(correction.locator(".metric-value")).to_have_text("+1,514,976 €")
        page.locator(".page-link").first.click()
        expect(page.locator(".page-nav [aria-current]")).to_have_text("Invoices")
        expect(page.locator(".row-key").first).to_be_visible()
        page.locator(".page-nav").get_by_text("Case").click()
        expect(page.locator(".page-link").first).to_be_visible()
    return {"retail": 60, "portfolio": 1059, "keyboard": True, "billing": True, "investigation": True}
