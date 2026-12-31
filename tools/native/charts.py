"""Native and standalone chart gallery, including non-script fallbacks and Plotly."""

import os
import re
from itertools import pairwise
from pathlib import Path
from xml.etree import ElementTree

from palier.export import export_script_to_html
from playwright.sync_api import expect

from tools.native.browser import client, serve


def capture(page, folder, name, width=1120, height=860):
    page.set_viewport_size({"width": width, "height": height})
    page.evaluate("""async () => {
        await document.fonts.ready;
        for (let i=0; i<4; i++) await new Promise(resolve => requestAnimationFrame(resolve));
    }""")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    if folder:
        page.screenshot(path=folder / f"{name}.png")


REGRESSIONS = """import palier as p
p.page(locale="fr", layout="wide", theme=THEME)
d = p.data([dict(x=x, y=y, s=s) for x,y,s in [("A",50,"a"),("A",50,"b"),("B",60,"a"),("B",5,"b")]])
with p.analysis():
    for horizontal in (False, True):
        p.bar(d, x="x", y="y", color="s", select="x", order="value", horizontal=horizontal,
              y_ref=90, label="Budget", format="EUR", title="Commandes")
with p.analysis():
    p.area(d, x="x", y="y", color="s", title="Aires")
    p.scatter(p.data([dict(id=f"D{i}",x=4,y=v,r=i+1) for i,v in enumerate([20,80])]),
              x="x", y="y", color="#ce460e", select="id", size="r", title="Bulles")
p.line([dict(x=x,y=(i+1)*10 if x==0 else 100,s=f"S{i}") for i in range(6) for x in [0,1]],
       x="x", y="y", color="s", zero=True, title="Séries proches", height=175)
p.waterfall([dict(x="Gain",v=20),dict(x="Chute",v=-120)], x="x", y="v", start=100, format="EUR")
p.waterfall([dict(x="Gain",v=15.25),dict(x="Retour",v=-3.0)], x="x", y="v", start=100.5, format=".1f", unit="M€")
p.heatmap([dict(x=None,y="P",v=.115)], x="x", y="y", value="v", format="0.1%")
p.histogram([dict(v=10),dict(v=30)], x="v", bins=2, format="EUR")
p.bullet([dict(x="T1",v=0.935)], x="x", y="v", target=1, format="percent")
"""

PLOTLY = """import palier as p
import plotly.graph_objects as go
p.page(title="Figures", layout="wide")
with p.sidebar:
    p.title("Scope")
    p.markdown("Two figures")
p.plotly({"data":[{"type":"bar","x":["A","B"],"y":[2,4]}],"layout":{"height":470}})
p.plotly(go.Figure(go.Scatter(x=[0,1],y=[3,5])).update_layout(paper_bgcolor="rgb(7, 45, 70)", font_color="white"))
"""


def downloads(page, chart, folder):
    for ext in ("svg", "png"):
        chart.locator("summary").click()
        with page.expect_download(timeout=7000) as pending:
            chart.get_by_role("button", name=re.compile(ext, re.IGNORECASE)).click()
        path = folder / ("export." + ext)
        pending.value.save_as(path)
        if ext == "svg":
            doc = ElementTree.fromstring(path.read_bytes())
            assert "Monthly revenue" in "".join(doc.itertext())
            assert "budget" in "".join(doc.itertext()).lower()
            assert "var(--" not in path.read_text()
        else:
            assert path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n" and path.stat().st_size > 5000


def gallery(page, folder, captures, offline=False):
    page.emulate_media(color_scheme="light")
    line = page.locator('.chart[data-mark="line"]').first
    expect(line.locator(".line")).to_have_count(2)
    expect(line.locator(".target-label")).to_contain_text("budget")
    expect(page.locator(".actual")).to_have_count(4)
    expect(page.locator(".matrix-cell").first).to_be_visible()
    expect(page.locator(".balance").first).to_be_visible()
    for width in (320, 390, 1050, 1360):
        capture(page, captures, "overview-" + str(width), width, 1190)
        assert page.evaluate("""() => [...document.querySelectorAll('figure.chart')].filter(e => e.clientWidth).every(e => {
          const btn=e.querySelector('.chart-bar button').getBoundingClientRect();
          const exp=e.querySelector('.chart-download summary').getBoundingClientRect();
          return btn.right < exp.left && e.querySelector('.plot').scrollWidth <= e.clientWidth + 2;
        })""")
    expect(line.locator(".axis-layer text")).to_have_count(12)
    page.emulate_media(color_scheme="dark")
    capture(page, captures, "overview-dark", 1360, 1200)
    line.locator(".series-toggle").last.press("Enter")
    expect(line.locator(".line")).to_have_count(1)
    expect(line.locator(".series-toggle").last).to_have_attribute("aria-pressed", "false")
    line.locator(".series-toggle").last.click(modifiers=["Shift"])
    expect(line.locator(".line")).to_have_count(1)
    expect(line.locator(".series-toggle").first).to_have_attribute("aria-pressed", "false")
    line.locator(".series-toggle").last.click(modifiers=["Shift"])
    expect(line.locator(".line")).to_have_count(2)
    downloads(page, line, folder)
    page.emulate_media(color_scheme="light")
    for tab in ("Channels", "Invoices", "Limits"):
        page.get_by_text(tab, exact=True).first.click()
        capture(page, captures, tab, 1280, 1140)
        if tab == "Channels":
            area = page.locator('[data-mark="area"]').nth(1)
            expect(area.locator(".grid-layer")).to_contain_text("100")
            area.locator(".series-toggle").first.click(modifiers=["Shift"])
            expect(area.locator(".area")).to_have_count(1)
            if not offline:
                page.locator('[data-mark="bar"] .bar').first.click()
                expect(page.locator('[data-mark="bar"] .picked')).to_have_count(6)
        elif tab == "Invoices":
            bubbles = page.locator('[data-mark="scatter"]')
            expect(bubbles.locator(".point")).to_have_count(120)
            if not offline:
                page.locator(".bin").first.click()
                expect(bubbles.locator(".point")).not_to_have_count(120)
                bubbles.locator(".chart-selection").select_option(index=1)
                expect(page.locator('[data-id="k:invoice_rows"] .scroller')).to_have_attribute(
                    "aria-rowcount", "2"
                )
                bubbles.locator("summary").click()
                with page.expect_download() as downloaded:
                    bubbles.get_by_role("button", name=re.compile("SVG")).click()
                svg = folder / "bubble.svg"
                downloaded.value.save_as(svg)
                text = "".join(ElementTree.fromstring(svg.read_bytes()).itertext())
                assert "amount" in text and "F-" in text
        else:
            assert page.locator('[data-mark="line"]').last.locator(".line").get_attribute("d").count("M") == 2
        capture(page, captures, tab + "-mobile", 390, 1200)


def regression(page):
    bars = page.locator('[data-mark="bar"]')
    for b in (bars.first, bars.last):
        expect(b.locator(".target-label")).to_contain_text("Budget")
        b.locator(".bar").first.click()
        expect(b.locator(".picked")).to_have_count(2)
        expect(b.locator(".muted-bar")).to_have_count(2)
        b.locator(".chart-selection").select_option(index=0)
        expect(b.locator(".picked")).to_have_count(0)
    area = page.locator('[data-mark="area"]')
    area.locator(".plot").hover(position={"x": 94, "y": 120})
    expect(area.locator(".cursor circle")).to_have_count(2)
    assert area.evaluate("""el => [...el.querySelectorAll(".line")].every((path, i) =>
        Math.abs(path.getPointAtLength(0).y - el.querySelectorAll(".cursor circle")[i].cy.baseVal.value) < .15)""")
    scatter = page.locator('[data-mark="scatter"]')
    for i in (0, 1):
        dot = scatter.locator(".point").nth(i)
        dot.hover()
        expect(scatter.locator(".tip strong")).to_have_text(f"D{i}")
        expect(scatter.locator(".cursor .dot")).to_have_css("fill", "rgb(206, 70, 14)")
        dot.click()
        expect(scatter.locator(".chart-selection")).to_have_value(str(i))
    labels = page.locator('[data-mark="line"] .marks-layer text')
    expect(labels).to_have_count(6)
    levels = labels.evaluate_all("els => els.map(el => Number(el.getAttribute('y')))")
    assert min(levels) >= 20 and max(levels) < 155 and all(b - a >= 15 for a, b in pairwise(levels))
    bridges = page.locator('[data-mark="waterfall"]')
    expect(bridges.first.locator(".marks-layer text.strong")).to_have_count(4)
    clearance = bridges.first.evaluate("""el => {
        const amount = el.querySelectorAll('.marks-layer text.strong')[2].getBBox();
        const name = [...el.querySelectorAll('.axis-layer text')].find(t => t.textContent === 'Chute').getBBox();
        return name.y - (amount.y + amount.height);
    }""")
    assert clearance >= 4, clearance
    amounts = bridges.last.locator("svg text.strong")
    expected = ["100,5 M€", "+15,3 M€", "-3,0 M€", "112,8 M€"]
    expect(amounts).to_have_text(expected)
    capture(page, None, "mobile", 390, 1050)
    expect(bridges.last.locator(".axis-layer text.strong")).to_have_text(expected)


def no_script(browser, html):
    context = browser.new_context(
        java_script_enabled=False, locale=os.environ.get("PALIER_TEST_BROWSER_LOCALE", "en-US"), offline=True
    )
    try:
        page = context.new_page()
        page.goto(html.as_uri())

        def table(mark):
            return page.locator(f'[data-mark="{mark}"] .chart-data table').last

        expect(table("waterfall")).to_be_visible()
        expect(table("waterfall")).to_contain_text("+15,3 M€")
        expect(table("waterfall")).to_contain_text("112,8 M€")
        expect(table("heatmap")).to_contain_text("— · P")
        expect(table("heatmap")).to_contain_text("11,5 %")
        expect(table("histogram")).to_contain_text("[20 € ; 30 €]")
        expect(table("bullet")).to_contain_text("93,5 %")
    finally:
        context.close()


def figures(page):
    page.emulate_media(color_scheme="light")
    expect(page.locator(".js-plotly-plot .main-svg").first).to_be_visible(timeout=12000)
    page.wait_for_function(
        "() => [...document.querySelectorAll('.js-plotly-plot')].filter(n => n._fullLayout).length === 2"
    )
    layout = """() => {const e=document.querySelector('.js-plotly-plot'); return [e.clientWidth,e._fullLayout.paper_bgcolor,e._fullLayout.font.color]}"""
    plots = page.locator(".js-plotly-plot")
    assert plots.first.evaluate("e => e._fullLayout.height") == 470
    first, second = plots.first.bounding_box(), plots.last.bounding_box()
    assert second["y"] >= first["y"] + first["height"] - 1
    width, paper, ink = page.evaluate(layout)
    page.locator("#theme").click()
    page.wait_for_function(
        """old => {const l=document.querySelector('.js-plotly-plot')._fullLayout;
        return l.paper_bgcolor !== old[0] && l.font.color !== old[1]}""",
        arg=[paper, ink],
    )
    assert page.locator(".js-plotly-plot").last.evaluate("e => e._fullLayout.font.color") == "white"
    page.locator("#fold").click()
    page.wait_for_function(
        """w => {const e=document.querySelector('.js-plotly-plot');
        return e.clientWidth > w+30 && Math.abs(e._fullLayout.width - e.clientWidth) <= 1}""",
        arg=width,
    )


RETAINED = """import palier as p
p.page(title="Activity")
zone = p.select("Region", ["North", "South"], key="region")
def overview():
    p.metric("Active", zone)
def plots():
    @p.derived
    def chart():
        return {"data":[{"type":"bar","x":[zone()],"y":[4]}],"layout":{"height":425}}
    p.plotly(chart, key="plot")
    p.toggle("Keep me", key="retained")
p.navigation({"Overview": overview, "Plots": plots},keep_alive=True,labels={"Plots":"Charts"})
"""


def retained_plot(browser, folder):
    script = folder / "retained.py"
    script.write_text(RETAINED, encoding="utf-8")
    with serve(script) as url, client(browser, url) as page:
        nav = page.locator(".page-nav")
        plot = page.locator(".js-plotly-plot")
        expect(page.locator(".metric-value")).to_have_text("North")
        expect(plot).to_have_count(0)
        nav.get_by_text("Charts").click()
        expect(plot.locator(".main-svg").first).to_be_visible(timeout=12000)
        plot.evaluate("el => el.dataset.identity = 'first'")
        page.get_by_text("Keep me", exact=True).click()
        nav.get_by_text("Overview").click()
        expect(plot).to_be_hidden()
        page.locator("select").first.select_option("South")
        expect(page.locator(".metric-value")).to_have_text("South")
        assert plot.evaluate("el => el.data[0].x[0]") == "North"
        nav.get_by_text("Charts").click()
        page.wait_for_function("() => document.querySelector('.js-plotly-plot')?.data?.[0].x[0] === 'South'")
        assert plot.evaluate("el => el.dataset.identity === 'first' && el._fullLayout.height === 425")
        assert page.url.endswith("#page=Plots")
    html = folder / "retained.html"
    export_script_to_html(script, html, strict=True)
    assert "js-plotly-plot" not in html.read_text(encoding="utf-8")


def run(browser, folder, captures=None):
    folder.mkdir(exist_ok=True)
    script = Path(__file__).resolve().parents[2] / "examples/reactive/charts.py"
    html = folder / "charts.html"
    export_script_to_html(script, html, strict=True)
    with serve(script) as url, client(browser, url) as page:
        gallery(page, folder, captures)
    with client(browser, html.as_uri()) as page:
        page.context.set_offline(True)
        gallery(page, folder, None, offline=True)
    for theme in ("default", "contrast"):
        script = folder / "regressions.py"
        script.write_text(REGRESSIONS.replace("THEME", repr(theme)), encoding="utf-8")
        with serve(script) as url, client(browser, url) as page:
            regression(page)
    export_script_to_html(script, html, strict=True)
    no_script(browser, html)
    script = folder / "figures.py"
    script.write_text(PLOTLY, encoding="utf-8")
    export_script_to_html(script, html, strict=True)
    with serve(script) as url, client(browser, url) as page:
        figures(page)
    with client(browser, html.as_uri()) as page:
        page.context.set_offline(True)
        figures(page)
    retained_plot(browser, folder)
    return {
        "offline": True,
        "non_script": True,
        "plotly_height": 470,
        "downloads": ["png", "svg"],
        "retained_plot": True,
    }
