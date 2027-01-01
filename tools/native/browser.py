"""Loopback-only acceptance test. Time the same visible business outcome, not framework internals."""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from palier.cli import _find_server
from palier.hashing import engine_build_stamp

if __package__:
    from .provenance import provenance
else:
    from provenance import provenance


@contextmanager
def serve(script, *, inspect=False):
    with socket.socket() as vacant:
        vacant.bind(("127.0.0.1", 0))
        port = vacant.getsockname()[1]
    command = [_find_server(), "127.0.0.1", str(port), sys.executable, str(script)]
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ, PALIER_WORKERS="1", PALIER_INSPECT=str(int(inspect)))
    with tempfile.TemporaryFile() as logs:
        proc = subprocess.Popen(command, env=env, cwd=script.parent, stdout=logs, stderr=logs)
        try:
            end = time.monotonic() + 30
            while proc.poll() is None and time.monotonic() < end:
                try:
                    # The HTTP listener can be live before Python can accept a session.
                    with urllib.request.urlopen(base + "/ready", timeout=1) as response:
                        if response.status == 200:
                            break
                except OSError:
                    time.sleep(.08)
            else:
                raise RuntimeError("Server not ready")
            yield base
        except BaseException:
            logs.seek(0)
            print(logs.read().decode(errors="replace")[-1300:], file=sys.stderr)
            raise
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


@contextmanager
def client(browser, url, *, on_frame=None, locale=None):
    context = browser.new_context(locale=locale or os.environ.get("PALIER_TEST_BROWSER_LOCALE", "en-US"), viewport={"width":1280, "height":920},
                                  reduced_motion="reduce", service_workers="block")
    errors = []
    context.route("**/*", lambda route: route.continue_() if urlsplit(route.request.url).hostname
                  in ("localhost","127.0.0.1",None) else route.abort())
    page = context.new_page()
    if on_frame is not None:
        page.on("websocket", lambda socket: socket.on("framereceived", on_frame))
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(20000)
    try:
        page.goto(url, wait_until="domcontentloaded")
        yield page
        if errors:
            raise RuntimeError(errors)
    except BaseException:
        print("Page errors:", errors, "Screen:", page.locator("body").inner_text()[:750], file=sys.stderr)
        raise
    finally:
        context.close()


def layout(page):
    results = []
    for width, height, zoom in ((320,640,1),(390,844,1),(768,1024,1),(1360,960,2),(1280,920,1)):
        page.set_viewport_size({"width":width, "height":height})
        result = page.evaluate("""async zoom => {
          document.body.style.zoom = zoom;
          await document.fonts.ready;
          for (let n=0; n<4; n++) await new Promise(done => requestAnimationFrame(done));
          const nodes = [...document.querySelectorAll('.metric-value, .chart svg, .table .scroller')];
          const clipped = nodes.filter(el => {
            const rect = el.getBoundingClientRect();
            return rect.width < 1 || rect.left < -1 || rect.right > innerWidth + 1;
          }).map(el => [el.tagName,el.getBoundingClientRect().right]);
          return {width: innerWidth, height: innerHeight, zoom, clipped,
                  overflow: document.documentElement.scrollWidth - innerWidth};
        }""", zoom)
        assert not result["clipped"] and result["overflow"] <= 1, result
        results.append(result)
    return results


LARGE = """import palier as p
p.page(title="Large table", layout="wide")
t = p.table(p.data("lines"), row_key="id", key="lines", height=360)

@p.derived
def choice():
    return str(t.selection().keys[0]) if t.selection() else "—"

p.metric("Row", choice)
"""


def large(browser, folder, n):
    import pyarrow as pa
    import pyarrow.parquet as pq

    folder.mkdir()
    pq.write_table(pa.table({"id":range(n),"amount":range(n,0,-1)}),folder/"lines.parquet",row_group_size=65536)
    (folder/"palier.toml").write_text('[sources]\nlines="lines.parquet"\n')
    script = folder/"app.py"
    script.write_text(LARGE, encoding="utf-8")
    with serve(script, inspect=True) as url, client(browser,url) as page:
        grid = page.locator(".scroller")
        grid.wait_for()
        assert grid.get_attribute("aria-rowcount") == str(n+1)
        page.locator(".rows .row").first.wait_for()
        start = page.evaluate("performance.now()")
        grid.press("End")
        page.wait_for_function("""() => {
            const grid = document.querySelector('.scroller');
            const row = document.getElementById(grid.getAttribute('aria-activedescendant'));
            return row && row.innerText.trim().length && !row.classList.contains('loading');
        }""")
        end = page.evaluate("performance.now()")
        grid.press("Enter")
        page.wait_for_function("() => document.querySelector('.metric-value')?.innerText === '" + str(n-1) + "'")
        # A local sort and a search must keep a selection keyed to the source row.
        page.locator(".head button").nth(1).click()
        page.wait_for_function("""() => document.querySelector('.rows .row[aria-selected="true"]') &&
            document.querySelector('[aria-sort=ascending]')""")
        await_id = str(n-1)
        page.locator(".table-search").fill(await_id)
        page.wait_for_function("""() => {
            const grid = document.querySelector('.scroller');
            return +grid.getAttribute('aria-rowcount') < 10 &&
              grid.querySelector('.row[aria-selected="true"]');
        }""")
        assert page.locator('.metric-value').inner_text() == await_id
        page.locator(".table-search").fill("")
        page.wait_for_function("n => +document.querySelector('.scroller').getAttribute('aria-rowcount') === n+1",arg=n)
        page.locator(".rows .row").first.wait_for()
        mounted = page.locator(".rows .row").count()
        assert 0 < mounted <= 128
        page.locator("#execution-inspector summary").click()
        with page.expect_download() as downloading:
            page.locator("#execution-inspector button").last.click()
        trace = json.loads(downloading.value.path().read_bytes())
        assert trace["nodes"] and trace["schema"]=="palier-reactive/v1"
        return {"rows":n,"mounted":mounted,"end_navigation_ms":end-start,
                "trace_revision":trace["revision"], "last_id":n-1}


def reactive(browser):
    """Exercise the Palier examples against the release server, not a mock DOM."""
    examples = Path(__file__).resolve().parents[2] / "examples" / "reactive"
    with serve(examples / "app.py", inspect=True) as url, client(browser, url) as page:
        slider = page.locator('input[type="range"]')
        slider.wait_for()
        assert page.locator(".metric-value").inner_text() == "100.00\u00a0€"
        page.evaluate("window.originalTitle = document.querySelector('main h1')")
        page.evaluate("""() => {
            history.pushState({}, "", "?x=1");
            history.back();
        }""")
        page.wait_for_url(url + "/")
        slider.press("ArrowRight")
        page.locator(".metric-value", has_text="125.00\u00a0€").wait_for()
        price = page.locator('input[type="number"]')
        price.fill("-1")
        price.blur()
        assert page.locator(".field-error").inner_text() == "Minimum: 0. Results unchanged."
        assert page.locator(".metric-value").inner_text() == "125.00\u00a0€"
        price.fill("30")
        price.press("Enter")
        page.locator(".metric-value", has_text="150.00\u00a0€").wait_for()
        assert page.evaluate("window.originalTitle && window.originalTitle === document.querySelector('main h1')")
        page.locator("#execution-inspector summary").click()
        cost = page.locator("#execution-inspector .execution-cost").inner_text()
        assert "Python → Rust: " in cost and "Rust → view: " in cost
        graph = page.locator("#execution-inspector .execution-graph")
        graph.locator("button").first.wait_for()
        assert graph.locator("svg path").count() == 2
        graph.locator("button", has_text="Amount").click()
        assert "←" in graph.locator("output").inner_text()
        graph.locator("button", has_text="Quantity").click()
        assert graph.locator(".dag-dim").count() == 2
        assert page.locator("#execution-inspector li").count() == 3
        page.locator("#execution-inspector summary").click()
        quote = layout(page)
    with serve(examples / "sales.py") as url, client(browser, url) as page:
        page.locator(".rows .row").first.wait_for()
        page.locator("select").select_option("South")
        page.locator(".rows .row", has_text="South").nth(3).wait_for()
        assert page.locator(".rows .row").count() == 4
        assert page.locator(".metric-value").first.inner_text().replace(",", "") == "3250.00\u00a0€"
        assert page.locator(".metric-value").nth(1).inner_text() == "4"
        page.locator(".chart svg").first.wait_for()
        sales_layout = layout(page)
    # Verify a real keyboard submission, not only the worker's button payload.
    with tempfile.TemporaryDirectory() as work:
        form = Path(work) / "form.py"
        form.write_text("""
import palier as p
@p.command
def save(data):
    return data["note"]
with p.form(on_submit=save):
    p.input("Note", key="note")
p.text(p.derived(lambda: save.result() or "Waiting"))
""", encoding="utf-8")
        with serve(form, inspect=True) as url, client(browser, url) as page:
            page.get_by_role("button", name="Submit", exact=True).wait_for()
            field = page.get_by_role("textbox", name="Note")
            field.fill("Confirmed")
            field.press("Enter")
            page.get_by_text("Confirmed", exact=True).wait_for()
            page.locator("#execution-inspector summary").click()
            assert page.locator("#execution-inspector strong").first.inner_text().endswith(" · 1 execution")
    return {"quote_layout": quote, "sales_layout": sales_layout}


def recovery(browser, folder):
    """A link supersedes a live session. Losing the session cannot undo a server reset."""
    folder.mkdir()
    script = folder / "app.py"
    script.write_text(
        """import palier as p
p.page(locale="fr")
region = p.select("Région", ["Nord","Sud"], url="region", key="region")
category = p.select("Catégorie", ["Tous","A"], key="category")
p.text(p.derived(lambda: region() + " / " + category()))
@p.command
def reset():
    category.set("Tous")
p.button("Réinitialiser", command=reset)
""", encoding="utf-8")
    frames = []
    with serve(script) as url, client(
        browser, url + "/?region=Nord", on_frame=lambda raw: frames.append(json.loads(raw))
    ) as page:
        page.get_by_text("Nord / Tous", exact=True).wait_for()
        page.locator("select").nth(1).select_option("A")
        page.get_by_text("Nord / A", exact=True).wait_for()
        page.goto(url + "/?region=Sud")
        page.get_by_text("Sud / A", exact=True).wait_for()
        assert urlsplit(page.url).query == "region=Sud"
        page.get_by_role("button", name="Réinitialiser").click()
        page.get_by_text("Sud / Tous", exact=True).wait_for()
        assert page.evaluate("""() => JSON.parse(sessionStorage.getItem(
            "palier-widget-state:" + location.pathname))["k:category"]""") == "Tous"
        # Simulate the old worker no longer knowing this tab, without clearing
        # the browser's real filter cache or navigating to another origin.
        page.evaluate('sessionStorage.setItem("palier-session:" + location.pathname, "0".repeat(32))')
        page.reload()
        page.get_by_text("Sud / Tous", exact=True).wait_for()
        assert [f["resumed"] for f in frames if f["op"] == "hello"] == [False, True, False]
        assert page.locator("select").nth(1).input_value() == "Tous"
        return {"link": "Sud", "after_loss": "Tous"}


def remount(browser, folder):
    """Verify the server's committed toggle, not just the native checkbox's optimistic value."""
    folder.mkdir()
    script = folder / "app.py"
    script.write_text(
        """import palier as p
p.page(locale="fr")
show = p.toggle("Afficher", key="show")
chosen = p.state("Inconnu")
p.text(p.derived(lambda: str(show()) + " / " + chosen()))

@p.view
def panel():
    if show():
        @p.derived
        def options():
            return ["Sud","Nord"] if chosen()=="Sud" else ["Nord","Sud"]
        p.select("Région", options, bind=chosen, key="region")
""",
        encoding="utf-8",
    )
    frames = []
    with (
        serve(script, inspect=True) as url,
        client(browser, url, on_frame=lambda raw: frames.append(json.loads(raw))) as page,
    ):
        page.get_by_text("False / Inconnu", exact=True).wait_for()
        show = page.get_by_role("switch")
        frames.clear()
        show.click()
        page.get_by_text("True / Nord", exact=True).wait_for()
        assert show.is_checked()
        assert [f["props"]["value"] for f in frames if f["op"] == "set" and f["id"] == "k:show"] == [True]
        trace = next(f["run"]["execution"] for f in reversed(frames) if (f.get("run") or {}).get("execution"))
        assert trace["revision"] == 1
        (constraint,) = trace["domains"]
        page.locator("#execution-inspector summary").click()
        graph = page.locator("#execution-inspector .execution-graph")
        options = graph.locator(f'button[data-node="{constraint["source"]}"]')
        chosen = graph.locator(f'button[data-node="{constraint["target"]}"]')
        options.wait_for()
        assert options.evaluate("n => n.offsetLeft") > chosen.evaluate("n => n.offsetLeft")
        # A backwards line at button height would be obscured. Check the
        # rendered geometry rather than relying on the SVG path syntax.
        returns = graph.locator("path[stroke-dasharray]").evaluate_all("""paths => paths.filter(
            p => p.getPointAtLength(0).x > p.getPointAtLength(p.getTotalLength()).x
              && p.getBBox().y < 10
        ).length""")
        assert returns == 1
        chosen.click()
        assert options.evaluate("n => !n.classList.contains('dag-dim')")
        page.locator("#execution-inspector summary").click()
        page.locator("main select").select_option("Sud")
        page.get_by_text("True / Sud", exact=True).wait_for()
        show.click()
        page.get_by_text("False / Sud", exact=True).wait_for()
        assert page.locator("main select").count() == 0
        return {"committed_toggle": True, "revision_after_open": trace["revision"], "constraint_links": returns}


def controls(browser, folder):
    """Keep a live slider through a view rebuild and close a multiselect from either focus target."""
    from playwright.sync_api import expect

    folder.mkdir()
    script = folder / "app.py"
    script.write_text(
        """import palier as p
level = p.state(4)
@p.view
def quantity():
    p.slider("Quantity", 0, level() + 10, bind=level, key="quantity")
p.text(p.derived(lambda: f"Selected: {level()}"))
p.select("Regions", ["North", "South"], multiple=True, key="regions")
""", encoding="utf-8")
    with serve(script) as url, client(browser, url) as page:
        slider = page.get_by_role("slider", name="Quantity")
        slider.focus()
        node = slider.element_handle()
        for value in (5, 6):
            page.keyboard.press("ArrowRight")
            expect(slider).to_have_attribute("max", str(value + 10))
            expect(page.get_by_text(f"Selected: {value}", exact=True)).to_be_visible()
            assert node.evaluate("el => el.isConnected && document.activeElement === el")
        summary = page.locator("details.multi > summary")
        expect(summary).to_have_accessible_name(re.compile("^Regions:"))
        for trigger in (False, True):
            summary.press("Enter")
            expect(page.get_by_role("checkbox", name="North")).to_be_focused()
            if trigger:
                summary.focus()
            page.keyboard.press("Escape")
            expect(summary).to_be_focused()
            expect(page.locator("details.multi")).not_to_have_attribute("open", "")
    return {"slider_focus": True, "multiselect_escape": True}


def exploration(browser):
    """Test cascading domains, owned branches, and keyboard navigation over Rust."""
    script = Path(__file__).resolve().parents[2] / "examples" / "reactive" / "exploration.py"
    with serve(script, inspect=True) as url, client(browser, url) as page:
        region, product = (page.locator("select").nth(i) for i in range(2))
        page.locator(".metric-value", has_text="1,800.00").wait_for()
        region.select_option("South")
        product.select_option("Lamp")
        page.locator(".metric-value", has_text="1,400.00").wait_for()
        region.select_option("North")
        page.locator(".metric-value", has_text="1,800.00").wait_for()
        assert product.input_value() == "Desk"
        assert product.locator("option").all_text_contents() == ["Desk", "Stool"]
        toggle = page.get_by_role("tabpanel", name="Summary").get_by_text("Compare products")
        chart = page.locator(".chart svg")
        toggle.click()
        chart.wait_for()
        toggle.click()
        chart.wait_for(state="detached")
        page.get_by_role("tab", name="Orders").click()
        page.locator(".rows .row", has_text="Desk").nth(1).wait_for()
        assert page.locator(".metric-value").count() == 0
        page.get_by_role("tab", name="Orders").press("ArrowLeft")
        page.locator(".metric-value", has_text="1,800.00").wait_for()
        assert page.locator(".rows .row").count() == 0
        assert page.get_by_role("tab", name="Summary").get_attribute("aria-selected") == "true"
        return {"layout": layout(page)}


def offline(browser, folder):
    """Open native snapshots from file:// with no Python or HTTP server."""
    from palier.export import export_script_to_html

    script = Path(__file__).resolve().parents[2] / "examples" / "reactive" / "exploration.py"
    target = folder / "offline.html"
    params = {"region": ["South"], "product": ["Stool"]}
    trace = []
    with browser.new_context(offline=True, java_script_enabled=True) as context:
        page = context.new_page()
        page.on("pageerror", lambda error: trace.append(str(error)))
        page.on("request", lambda r: trace.append(r.url) if not r.url.startswith(("file:", "data:")) else None)
        export_script_to_html(script, target, query={**params, "chart": ["true"]}, strict=True)
        page.goto(target.as_uri())
        assert page.locator(".metric-value").inner_text() == "900.00\u00a0€"
        assert page.locator("main svg").count()
        target = folder / "orders.html"
        export_script_to_html(script, target, query={**params, "tab": ["Orders"]}, strict=True)
        page.goto(target.as_uri())
        assert page.locator("[role=tab]").all_text_contents() == ["Orders"]
        rows = page.locator(".pal-export-table tbody tr")
        assert rows.count() == 2
        page.locator("th button").last.click()
        assert "180" in rows.first.inner_text()
        page.locator(".table-search").fill("720")
        assert rows.count() == 1 and "720" in rows.first.inner_text()
        assert not trace, trace
        return {"network_requests": 0, "offline_documents": 2}


def upload(browser, folder):
    """Both local validation and a server rejection must preserve the committed file."""
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "app.py"
    script.write_text(
        'import palier as p\nf=p.upload("Document", max_bytes=8)\n'
        'p.text(p.derived(lambda: f().read().decode() if f() else "empty"))\n'
    )
    with serve(script) as url, client(browser, url) as page:
        control = page.locator('input[type="file"]')
        status = page.locator("small[role=status]")

        def select(name, data):
            control.set_input_files({"name": name, "mimeType": "text/plain", "buffer": data})

        select("active.txt", b"accepted")
        page.get_by_text("accepted", exact=True).wait_for()
        select("oversize.txt", b"way too large")
        status.filter(has_text="active.txt").wait_for()
        assert "oversize.txt" not in status.inner_text() and not control.input_value()
        page.route("**/upload/**", lambda route: route.fulfill(status=413))
        select("refused.txt", b"refused")
        status.filter(has_text="413").wait_for()
        note = status.inner_text()
        assert "active.txt" in note and "refused.txt" not in note and not control.input_value()
        assert page.get_by_text("accepted", exact=True).is_visible()
        return {"rejections": 2}


def reservations(browser, folder):
    """Two independent screens compete for a seat; only the DB arbitrates."""
    examples = Path(__file__).resolve().parents[2] / "examples" / "reactive"
    folder.mkdir(parents=True, exist_ok=True)
    for file in ("reservations.py",):
        (folder / file).write_bytes((examples / file).read_bytes())
    with (
        serve(folder / "reservations.py", inspect=True) as url,
        client(browser, url) as a,
        client(browser, url) as b,
    ):
        reserve = "Book a seat"

        def wait(page, n):
            page.locator(".metric-value", has_text=str(n)).wait_for()
            page.get_by_role("button", name=reserve).wait_for()

        wait(a, 20)
        wait(b, 20)
        a.get_by_role("button", name=reserve).evaluate("el => { el.click(); el.click(); }")
        wait(a, 19)
        a.get_by_text("Python · Seat 1 booked").wait_for()
        b.get_by_role("button", name=reserve).click()
        b.get_by_role("alert").filter(has_text="Seat already booked").wait_for()
        wait(b, 19)  # The refusal refreshed the availability
        b.get_by_role("button", name="Refresh").click()
        b.get_by_role("button", name=reserve).click()
        wait(b, 18)
        b.get_by_text("Python · Seat 2 booked").wait_for()
        a.locator("select").first.select_option("SQL")
        wait(a, 20)
        assert b.locator(".metric-value").inner_text() == "18"
        return {"sessions": 2, "reservations": 2, "conflicts": 1, "layout": layout(b)}


def chat(browser, folder):
    """Real mounts, replay, scoped Stop, focus retention and composer actions."""
    folder.mkdir()
    script = folder / "test_chat.py"
    script.write_text("""
import asyncio
from pathlib import Path
import palier as p
p.page(locale="fr")
from palier.ui.chat import chat

assistant = chat(key="assistant")

@assistant.block
def detail():
    visible = p.toggle("Détail", key="switch")
    @p.view
    def panel():
        p.text("Ouvert" if visible() else "Fermé")

@assistant.block
def field(label):
    p.input(label, key="edit")

@assistant.on_message()
async def answer(turn):
    if turn.text == "freeze":
        for i in range(5):
            yield turn.block(field, label=f"Champ {i}", summary=f"Résumé {i}")
        while not Path("freeze").exists():
            await asyncio.sleep(.01)
        yield turn.block(field, label="Champ 5")
        return
    with Path("starts").open("a") as out:
        print("started", file=out)
    turn.status("Rapprochement en cours")
    turn.source("<img src=x>", detail="Source locale", url="https://example.invalid/rapport")
    yield "Avant"
    yield turn.block(detail)
    yield "Après ![secret](https://example.invalid/leak)"
    while not Path("continue").exists():
        await asyncio.sleep(.01)
    yield " Suite"
    await asyncio.sleep(60)
""", encoding="utf-8")
    with serve(script) as url, client(browser, url) as page:
        section = page.locator('[data-id="k:assistant"]')
        section.locator("textarea").fill("Question")
        section.locator('[type="submit"]').click()
        section.get_by_text("Fermé", exact=True).wait_for()
        section.get_by_text("Après", exact=False).wait_for()
        assert section.locator("img").count() == 0
        section.locator('[data-id$=":k:switch"]').click()
        section.get_by_text("Ouvert", exact=True).wait_for()
        page.reload(wait_until="domcontentloaded")
        section.get_by_text("Ouvert", exact=True).wait_for()
        section.get_by_text("Après", exact=False).wait_for()
        note = section.get_by_text("Rapprochement en cours", exact=True)
        note.wait_for()
        link = section.locator(".chat-sources a")
        assert link.inner_text() == "<img src=x>" and link.get_attribute("href") == "https://example.invalid/rapport"
        assert link.get_attribute("rel") == "noopener noreferrer" and section.locator("img").count() == 0
        content = section.text_content()
        assert content.index("Avant") < content.index("Ouvert") < content.index("Après") < content.index("Source locale")
        first = section.get_by_text("Avant", exact=True).element_handle()
        tail = section.get_by_text("Après", exact=False).element_handle()
        (folder / "continue").touch()
        section.get_by_text("Suite", exact=False).wait_for()
        assert first.evaluate("el => el.isConnected")
        assert tail.evaluate("el => el.isConnected && el.textContent.endsWith(' Suite')")
        section.get_by_role("button", name="Arrêter").click()
        section.get_by_text("Réponse interrompue", exact=True).wait_for()
        note.wait_for(state="detached")
        with page.expect_download() as downloading:
            section.get_by_role("button", name="Exporter", exact=True).click()
        html = downloading.value.path().read_text(encoding="utf-8")
        assert 'href="https://example.invalid/rapport"' in html and "&lt;img src=x&gt;" in html
        assert not any(term in html for term in ("<img", "Rapprochement en cours", "example.invalid/leak"))
        assert (folder / "starts").read_text(encoding="utf-8").splitlines() == ["started"]
        section.locator("textarea").fill("freeze")
        section.locator("textarea").press("Enter")
        fields = section.locator('.pal-chat-slot [data-id$=":k:edit"] input')
        fields.nth(4).wait_for()
        retained = fields.nth(2).element_handle()
        retained.focus()
        (folder / "freeze").touch()
        section.get_by_text("Résumé 0", exact=True).wait_for()
        section.get_by_text("Champ 5", exact=True).wait_for()
        assert retained.evaluate("el => el.isConnected && document.activeElement === el")
    return {"starts": 1, "preserved_block": True, "stopped": True, "kept_focus": True,
            **chat_composer(browser, folder)}


def chat_composer(browser, folder):
    """A transfer must not silently move a question to a newer dashboard revision."""
    script = folder / "test_composer.py"
    script.write_text(r'''
from pathlib import Path
import palier as p
p.page(locale="fr")
region = p.toggle("Change", key="region")
p.text(p.derived(lambda: "South" if region() else "North"))
bot = p.chat("Assistant", suggestions=["Bonjour"], attachments=True, max_bytes=8, height=280)

@bot.on_message(capture={"region":region})
def answer(turn, region):
    with Path("questions").open("a") as out:
        print(region, len(turn.files), file=out)
    yield "**Sud**" if region else "**Nord**"
    yield "\n\n![tracking](https://example.invalid/leak) [unsafe](javascript:noop)\n"
    yield "<img src=x onerror=alert()>\n\n``"
    yield "`python\nprint(42)\n```\n"
    yield "| Ligne | Total |\n|---|---:|\n| Q1 |\n| Q2 | 42 | extra |\n"
    yield "> Lecture\n>\n> Suite\n---\n3. Premier\n4. Second\n"
    yield f"Fichiers : {sum(f.size for f in turn.files)}"
''', encoding="utf-8")
    with serve(script) as url, client(browser, url) as page:
        section = page.locator(".pal-chat")
        draft = section.locator("textarea")
        draft.fill("Document")
        draft.press("Shift+Enter")
        assert draft.input_value() == "Document\n"
        picker = section.locator('input[type="file"]')
        picker.set_input_files({"name":"large.txt", "mimeType":"text/plain", "buffer":b"123456789"})
        section.get_by_text("Maximum :", exact=False).wait_for()
        picker.set_input_files({"name":"note.txt", "mimeType":"text/plain", "buffer":b"secret"})
        pending = []
        page.route("**/upload/**", lambda route: pending.append(route), times=1)
        with page.expect_request("**/upload/**"):
            draft.press("Enter")
        page.locator('[data-id="k:region"]').click()
        page.get_by_text("South", exact=True).wait_for()
        pending[0].continue_()
        section.get_by_text("La vue a changé", exact=False).wait_for()
        assert not (folder / "questions").exists()
        assert draft.input_value().strip() == "Document" and section.locator(".chat-file").count() == 1
        draft.press("Enter")
        retry = section.get_by_role("button", name="Régénérer")
        retry.wait_for()
        assert draft.input_value() == "" and section.locator(".chat-file").count() == 0
        assert section.locator("strong").inner_text() == "Sud"
        assert section.locator("pre code").inner_text().strip() == "print(42)"
        assert section.locator("img, a, script").count() == 0
        assert section.locator("tbody td").all_text_contents() == ["Q1", "", "Q2", "42"]
        assert section.locator("blockquote").text_content() == "Lecture\n\nSuite"
        assert section.locator("hr").count() == 1
        assert section.locator("ol").get_attribute("start") == "3"
        assert section.locator("ol li").all_text_contents() == ["Premier", "Second"]
        page.locator('[data-id="k:region"]').click()
        page.get_by_text("North", exact=True).wait_for()
        previous = section.locator(".chat-turn").element_handle()
        retry.click()
        previous.wait_for_element_state("hidden")
        section.get_by_text("Fichiers : 6", exact=True).wait_for()
        assert section.locator("strong").inner_text() == "Sud"
        with page.expect_download() as downloading:
            section.get_by_role("button", name="Exporter").click()
        html = downloading.value.path().read_text(encoding="utf-8")
        assert "note.txt" in html and "<strong>Sud</strong>" in html and "&lt;img" in html
        assert '<ol start="3">' in html and "<hr>" in html and "extra" not in html
        assert not any(word in html for word in ("secret", "<img", "<script", "example.invalid", "javascript:"))
        assert (folder / "questions").read_text(encoding="utf-8").splitlines() == ["True 1", "True 1"]
        page.on("dialog", lambda dialog: dialog.accept())
        section.get_by_role("button", name="Effacer").click()
        section.get_by_role("button", name="Bonjour").click()
        section.get_by_text("Fichiers : 0", exact=True).wait_for()
        assert section.locator("strong").inner_text() == "Nord"
        assert (folder / "questions").read_text(encoding="utf-8").splitlines()[-1] == "False 0"
        return {"stale_attachment": "refused", "export": True, "layout": layout(page)}


def chat_analytics(browser):
    """Run the shipped app, including Rust XLSX bytes and the browser-only transcript."""
    from zipfile import ZipFile

    script = Path(__file__).resolve().parents[2] / "examples/reactive/chat_analytics.py"
    with serve(script) as url, client(browser, url) as page:
        chat = page.locator(".pal-chat")
        slot = chat.locator(".pal-chat-slot")
        top = page.locator(".pal-metrics").first.locator(".metric-value")
        chat.locator(".chat-suggest").first.wait_for()
        dashboard = top.all_text_contents()
        assert dashboard[1] == "6"
        chat.locator(".chat-suggest").first.click()
        progress = chat.get_by_text("Regional comparison · March…", exact=True)
        progress.wait_for()
        chat.locator(".chat-sources", has_text="Order register").wait_for()
        progress.wait_for(state="detached")
        assert "March 2026" in chat.locator(".chat-sources").inner_text()
        slot.get_by_text("6 rows", exact=True).wait_for()
        slot.locator(".bar").first.click()
        slot.locator(".bar.picked").wait_for()
        slot.get_by_text("2 rows", exact=True).wait_for()
        slot.locator(".rows .row", has_text="Linden").wait_for()
        assert slot.locator(".rows .row").count() == 2
        assert slot.locator(".rows .row", has_text="North").count() == 2
        assert slot.locator(".metric-value").last.text_content() == "2"
        assert top.all_text_contents() == dashboard
        with page.expect_download() as downloading:
            slot.get_by_role("button", name="Export rows").click()
        with ZipFile(downloading.value.path()) as book:
            xml = book.read("xl/worksheets/sheet1.xml").decode()
            assert xml.count("<row") == 3 and "Acacia" in xml and "Linden" in xml and "Elm" not in xml
        # A change in the other direction must not rebind the response.
        page.locator("select").first.select_option("February")
        page.locator(".pal-metrics").first.get_by_text("4", exact=True).wait_for()
        page.reload(wait_until="domcontentloaded")
        slot.locator(".bar.picked").wait_for()
        slot.get_by_text("2 rows", exact=True).wait_for()
        assert top.nth(1).text_content() == "4"
        assert "March 2026" in chat.locator(".chat-sources").inner_text()
        assert not progress.count()
        with page.expect_download() as downloading:
            chat.get_by_role("button", name="Export", exact=True).click()
        html = downloading.value.path().read_text(encoding="utf-8")
        assert "Order register" in html and "March 2026 · 6 sample sales" in html
        assert "Frozen analysis" in html and "North leads" in html
        assert not any(word in html for word in ("Regional comparison", "Acacia", "<script", "<img", "chat_slot"))
        return {"rows": [6, 2], "xlsx_rows": 2, "independent_filters": True,
                "status": "cleared", "transcript": "source + summary", "layout": layout(page)}


def chat_actions(browser, folder):
    """Act on the real dashboard, then reconnect and export only the receipts."""
    frames = []
    script = Path(__file__).resolve().parents[2] / "examples/reactive/chat_actions.py"
    with serve(script) as url, client(browser, url, on_frame=lambda frame: frames.append(frame)) as page:
        chat = page.locator(".pal-chat")
        cards = chat.locator(".chat-action")
        metrics = page.locator(".metric-value")
        chat.locator(".chat-suggest").first.click()
        cards.nth(1).get_by_text("Ceramics · Lille", exact=True).wait_for()
        assert cards.nth(1).get_attribute("data-tone") == "danger"
        assert metrics.all_text_contents() == ["38", "Confirmed", "0"]
        sizes = layout(page)
        cards.first.get_by_role("button", name="Apply").click()
        chat.locator('.chat-action[data-status="done"]').wait_for()
        page.locator(".metric-value", has_text="22").wait_for()
        cards.nth(1).get_by_role("button", name="Decline").click()
        chat.locator('.chat-action[data-status="rejected"]').wait_for()
        assert metrics.all_text_contents() == ["22", "Confirmed", "0"]
        retry = chat.get_by_role("button", name="Regenerate")
        old = cards.first.element_handle()
        retry.click()
        old.wait_for_element_state("hidden")
        chat.locator('.chat-action[data-status="rejected"]').wait_for()
        assert cards.locator("button").count() == 0
        assert cards.first.get_attribute("data-status") == "done"
        chat.locator("textarea").fill("Cancel AT-104")
        chat.get_by_role("button", name="Send").click()
        cards.nth(3).get_by_role("button", name="Apply").click()
        page.locator(".metric-value", has_text="Cancelled").wait_for()
        old = cards.nth(3).element_handle()
        retry.click()
        old.wait_for_element_state("hidden")
        chat.locator('.chat-action[data-status="expired"]').wait_for()
        retry.wait_for()
        page.reload(wait_until="domcontentloaded")
        cards.nth(3).wait_for()
        states = cards.evaluate_all("nodes => nodes.map(n => n.dataset.status)")
        assert states == ["done", "rejected", "expired", "done"], states
        assert cards.locator("button").count() == 0
        assert metrics.all_text_contents() == ["20", "Cancelled", "1"]
        with page.expect_download() as downloading:
            chat.get_by_role("button", name="Export", exact=True).click()
        html = downloading.value.path().read_text(encoding="utf-8")
        assert "Ceramics · Lille" in html and "Declined" in html and "Expired" in html and "Applied" in html
        ids = {json.loads(f)["proposal_id"] for f in frames if isinstance(f, str) and '"chat_proposal"' in f}
        assert len(ids) == 4 and not any(i in html for i in ids)
        assert not any(word in html for word in ("<button", "<script", "proposal_id", "intent_id"))
    return {"decisions": states, "effects": 1, "inert_export": True, "layout": sizes,
            **chat_action_errors(browser, folder)}


def chat_action_errors(browser, folder):
    """Keep receipts readable even when the dashboard cannot commit an async result."""
    folder.mkdir()
    script = folder / "test_receipts.py"
    script.write_text("""
import asyncio
from pathlib import Path
import palier as p
p.page(locale="fr")

choice = p.state("N")
bot = p.chat("Décisions", suggestions=["Examiner"], store=p.chat_store("decisions.palier.sqlite3"))

@p.command
def refuse(value):
    raise ValueError(value)

@p.command
async def apply():
    while not Path("finish").exists():
        await asyncio.sleep(.01)
    return True

@p.view
def panel():
    if apply.result():
        # Fail during reconciliation, *after* the command already returned.
        def fail(domain, value):
            raise ValueError("invalid domain")
        choice.owner.runtime.constrain(choice, p.derived(lambda: ["S"]), fail)

@bot.on_message()
def answer(turn):
    yield turn.propose("Refus serveur", command=refuse, args=("hidden-secret",), detail="<img src=x>")
    yield turn.propose("Issue incertaine", command=apply)
""", encoding="utf-8")
    with serve(script) as url, client(browser, url) as page:
        chat = page.locator(".pal-chat")
        chat.locator(".chat-suggest").click()
        apply = chat.get_by_role("button", name="Appliquer")
        apply.first.click()
        chat.locator('.chat-action[data-status="failed"] [role=alert]').wait_for()
        assert not chat.locator("img").count() and "hidden-secret" not in chat.inner_text()
        apply.click()
        chat.locator('.chat-action[data-status="running"]').wait_for()
        assert not apply.count()
        chat.get_by_role("button", name="Brancher").wait_for()
        (folder / "finish").touch()
        warning = chat.locator('.chat-action[data-status="unknown"] [role=alert]')
        warning.wait_for()
        chat.locator("textarea").wait_for(state="detached")
        assert chat.get_by_role("button").all_text_contents() == ["Exporter"]
        page.reload(wait_until="domcontentloaded")
        warning.wait_for()
        assert "Vérifiez le résultat" in warning.inner_text()
        assert chat.get_by_role("button").all_text_contents() == ["Exporter"]
        with page.expect_download() as downloading:
            chat.get_by_role("button", name="Exporter").click()
        html = downloading.value.path().read_text(encoding="utf-8")
        assert "Issue indéterminée" in html and "Échec" in html and "&lt;img" in html
        assert all(w not in html for w in ("hidden-secret", "<img", "<button", "<script"))
    return {"redacted_failure": True, "pending_to_unknown": True, "read_only_archive": True}


def chat_history(browser, folder):
    """Two overlapping replies, one prefix fork, then a different server and browser."""
    folder.mkdir()
    script = folder / "app.py"
    script.write_text((Path(__file__).resolve().parents[2] / "examples/reactive/chat_history.py").read_text(encoding="utf-8"), encoding="utf-8")
    with serve(script) as url, client(browser, url) as page:
        chat = page.locator(".pal-chat")
        log = chat.locator(".chat-log")
        chat.locator(".chat-suggest").first.click()
        chat.get_by_text("Calculating available seats…", exact=True).wait_for()
        chat.get_by_role("button", name="New conversation", exact=True).click()
        chat.locator(".chat-suggest").last.click()
        log.locator(".chat-sources", has_text="Lyon").wait_for()
        assert "Lille" not in log.inner_text()
        links = chat.locator(".chat-thread-link")
        assert links.count() == 2
        find = chat.get_by_role("searchbox")
        find.fill("LILL")
        find.press("Enter")
        links.nth(1).wait_for(state="detached")
        links.filter(has_text="Lille").click()
        log.locator(".chat-frozen", has_text="Lille").wait_for()
        assert "Lyon" not in log.inner_text()
        chat.get_by_role("button", name="Rename").click()
        chat.locator(".chat-rename input").fill("Northern report")
        chat.get_by_role("button", name="Save").click()
        chat.locator(".chat-head h3", has_text="Northern report").wait_for()
        chat.get_by_role("button", name="Branch").click()
        chat.get_by_role("button", name="Parent thread").wait_for()
        chat.locator("textarea").fill("How many seats are left?")
        chat.get_by_role("button", name="Send", exact=True).click()
        log.locator(".chat-sources").nth(1).wait_for()
        assert "Lille · Question 2" in log.inner_text()
        with page.expect_download() as downloading:
            chat.get_by_role("button", name="Export", exact=True).click()
        html = downloading.value.path().read_text(encoding="utf-8")
        assert "How many seats are left?" in html and "Question 2" in html
        assert not any(word in html for word in ("<button", "<script", "Northern report", "Lyon", "conversation_id"))
        sizes = layout(page)
    with serve(script) as url, client(browser, url) as page:
        chat = page.locator(".pal-chat")
        chat.locator(".chat-frozen").nth(1).wait_for()
        assert chat.locator(".pal-chat-slot").count() == 0
        assert not chat.get_by_role("button", name="Regenerate").is_visible()
        chat.get_by_role("button", name="Parent thread").click()
        chat.locator(".chat-head h3", has_text="Northern report").wait_for()
        assert "Question 2" not in chat.locator(".chat-log").inner_text()
        page.once("dialog", lambda dialog: dialog.accept())
        chat.get_by_role("button", name="Delete").click()
        chat.locator(".chat-suggest").first.wait_for()
        page.set_viewport_size({"width":370, "height":920})
        nav = chat.get_by_role("navigation", name="Conversations")
        nav.wait_for(state="hidden")
        chat.get_by_role("button", name="Conversations", exact=True).click()
        nav.wait_for()
        assert nav.locator(".chat-thread-link").count() == 2
        nav.locator(".chat-thread-link", has_text="Lille").click()
        chat.locator(".chat-frozen").nth(1).wait_for()
        assert "Question 2" in chat.locator(".chat-log").inner_text()
    return {"overlap": True, "branch": True, "restart": True, "inert_export": True, "layout": sizes}


def chat_ecosystem(browser):
    """Local SSE → AG-UI → isolated table + a decision that needs a real click."""
    from zipfile import ZipFile

    script = Path(__file__).resolve().parents[2] / "examples/reactive/chat_integrations.py"
    with serve(script) as url, client(browser, url) as page:
        chat = page.locator(".pal-chat")
        slot = chat.locator(".pal-chat-slot")
        dashboard = page.locator(".pal-metrics").first.locator(".metric-value")
        chat.locator(".chat-suggest").first.click()
        progress = chat.get_by_text("Reading shipments · Lille…", exact=True)
        progress.wait_for()
        page.locator("select").first.select_option("Lyon")
        chat.locator(".chat-sources", has_text="Lille").wait_for()
        progress.wait_for(state="detached")
        slot.get_by_text("4 rows", exact=True).wait_for()
        slot.locator(".bar").first.click()
        slot.get_by_text("2 rows", exact=True).wait_for()
        slot.locator(".rows .row", has_text="L03").wait_for()
        assert dashboard.all_text_contents() == ["15", "None"]
        with page.expect_download() as downloading:
            slot.get_by_role("button", name="Export shipments").click()
        with ZipFile(downloading.value.path()) as book:
            xml = book.read("xl/worksheets/sheet1.xml").decode()
            assert xml.count("<row") == 3 and "L01" in xml and "L03" in xml and "L02" not in xml
        chat.get_by_role("button", name="Apply").click()
        chat.locator('.chat-action[data-status="done"]').wait_for()
        dashboard.nth(1).get_by_text("Lille", exact=True).wait_for()
        chat.locator("textarea").fill("Try a blocked tool")
        chat.get_by_role("button", name="Send", exact=True).click()
        chat.get_by_text("Deletion blocked.", exact=True).wait_for()
        assert chat.locator(".chat-action").count() == 1 and slot.count() == 1
        assert "TOOL_CALL_ARGS" not in chat.inner_text() and dashboard.all_text_contents() == ["15", "Lille"]
        return {"source":"SSE", "xlsx_rows":2, "confirmed":"Lille", "unregistered":"blocked",
                "layout":layout(page)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--locale", choices=["en-US", "fr-FR"], default="en-US", help="browser language, not the app locale")
    parser.add_argument("--browsers", nargs="+", default=["chromium","webkit"])
    parser.add_argument("--chart-captures", type=Path, help="save gallery screenshots by browser")
    cases = ("charts", "locales", "studio", "examples", "chat", "chat_analytics", "chat_actions", "chat_history", "chat_ecosystem",
             "reactive", "billing", "reservations", "exploration", "offline",
             "remount", "controls", "large", "upload", "recovery")
    parser.add_argument("--cases", nargs="+", choices=cases, default=cases)
    parser.add_argument("--rows", type=int, default=1_000_000)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    os.environ["PALIER_TEST_BROWSER_LOCALE"] = args.locale
    from importlib.metadata import version

    from playwright.sync_api import sync_playwright
    if args.repeats < 1 or args.rows < 1000:
        parser.error("Use positive repetitions and at least 1,000 table rows.")
    report = {"browser_locale":args.locale, "build": provenance(Path(_find_server())), "engine":engine_build_stamp(),"results":[],"errors":[],
              "versions":{k:version(k) for k in ("pyarrow", "playwright")},
              "measure":"selection event to correct visible results, ms; see individual case for scope"}
    with sync_playwright() as pw, tempfile.TemporaryDirectory() as work:
        for name in args.browsers:
            path = os.environ.get("PW_" + name.upper())
            browser = getattr(pw,name).launch(executable_path=path)
            try:
                for kind in (args.cases if name=="chromium" else list(reversed(args.cases))):
                    item = {"browser":name,"version":browser.version,"app":kind}
                    folder = Path(work)/f"{name}-{kind}"
                    try:
                        if kind == "charts":
                            from tools.native.charts import run
                            captures = args.chart_captures / name if args.chart_captures else None
                            if captures:
                                captures.mkdir(parents=True, exist_ok=True)
                            item.update(run(browser, folder, captures))
                        elif kind in ("studio", "locales", "examples"):
                            from tools.studio import checks
                            item.update(getattr(checks, kind)(browser, folder))
                        elif kind == "billing":
                            from tools.native.billing import cockpit
                            item.update(cockpit(browser, folder, args.repeats))
                        elif kind == "chat":
                            item.update(chat(browser, folder))
                        elif kind == "chat_analytics":
                            item.update(chat_analytics(browser))
                        elif kind == "chat_actions":
                            item.update(chat_actions(browser, folder))
                        elif kind == "chat_history":
                            item.update(chat_history(browser, folder))
                        elif kind == "chat_ecosystem":
                            item.update(chat_ecosystem(browser))
                        elif kind == "reactive":
                            item.update(reactive(browser))
                        elif kind == "recovery":
                            item.update(recovery(browser, folder))
                        elif kind == "remount":
                            item.update(remount(browser, folder))
                        elif kind == "controls":
                            item.update(controls(browser, folder))
                        elif kind == "exploration":
                            item.update(exploration(browser))
                        elif kind == "offline":
                            item.update(offline(browser,folder))
                        elif kind == "reservations":
                            item.update(reservations(browser,folder))
                        elif kind == "upload":
                            item.update(upload(browser, folder))
                        elif kind == "large":
                            item.update(large(browser,folder,args.rows))
                        report["results"].append(item)
                        print("OK",name,kind,flush=True)
                    except Exception as exc:  # noqa: BLE001 - record the case and run the remaining browsers
                        import traceback
                        traceback.print_exc()
                        item["error"] = repr(exc)[:800]
                        report["errors"].append(item)
                        print("FAIL",item,flush=True)
                    args.report.write_text(json.dumps(report,indent=2),encoding="utf-8")
            finally:
                browser.close()
    return int(bool(report["errors"]))


if __name__ == "__main__":
    sys.exit(main())
