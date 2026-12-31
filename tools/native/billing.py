"""Loopback acceptance case for the actual Palier cockpit. No timing thresholds."""

from __future__ import annotations

import csv
import json
import shutil
import statistics
import xml.etree.ElementTree as ET
import zipfile
from importlib.metadata import version
from pathlib import Path

import pyarrow.compute as pc
import pyarrow.parquet as pq

from examples.reactive.sample_invoices import invoices
from tools.native.browser import client, layout, serve

# Install the timer BEFORE dispatch. Neither Playwright round trips nor Python
# server timers define the end: wait for actual cell contents on two frames.
_ARM = r"""event => {
  window.measured = new Promise((resolve, reject) => {
    document.addEventListener(event, () => {
      const start = performance.now();
      let previous = false;
      function frame() {
        const {metrics, first} = window.expected;
        const values = Array.from(document.querySelectorAll('.metric-value'),
          e => Number(e.innerText.replace(/[\s€,]/g, '')));
        const count = Number(document.querySelector('.scroller')?.getAttribute('aria-rowcount')) - 1;
        const cell = document.querySelector('.rows .row[aria-selected] [role=gridcell]');
        const matches = values.length === 4 && metrics.every((x,i) => x === values[i])
          && count === metrics[1] && (cell?.innerText ?? null) === first
          && !document.body.classList.contains('busy');
        if (previous && matches) {
          const http = performance.getEntriesByType('resource').filter(
            e => e.startTime >= start && new URL(e.name).pathname.startsWith('/table/'));
          resolve({visible_ms: +(performance.now()-start).toFixed(1), pages: http.length,
            page_bytes: http.reduce((s,e) => s+e.decodedBodySize,0)});
          return;
        }
        if (performance.now() - start > 15000) {
          reject(Error(JSON.stringify({expected:window.expected, values, count, got:cell?.innerText})));
          return;
        }
        previous = matches;
        requestAnimationFrame(frame);
      }
      requestAnimationFrame(frame);
    }, {capture:true, once:true});
  });
}"""


def expected(rows, **filters):
    """Independent oracle: read the actual Parquet through Arrow, not the app's Polars plan."""
    for name, value in filters.items():
        rows = rows.filter(pc.equal(rows[name], value))
    totals = [pc.sum(rows[col]).as_py() or 0 for col in ("revenue", "units", "returns")]
    daily = rows.group_by("invoice_date").aggregate([("revenue", "sum")]).sort_by([("invoice_date", "ascending")])
    return {
        "metrics": [totals[0], len(rows), *totals[1:]],
        "first": rows["customer_id"][0].as_py() if len(rows) else None,
        "daily": [[str(day) for day in daily["invoice_date"].to_pylist()], daily["revenue_sum"].to_pylist()],
    }


class Capture:
    def __init__(self, *, browser_name: str):
        # Playwright's Firefox observer maps each UTF-8 byte to one code point.
        # Chromium and WebKit deliver decoded text. Binary frames are already bytes.
        self.text_encoding = "latin-1" if browser_name == "firefox" else "utf-8"
        self.runs = []
        self.bytes = 0
        self.deltas = 0
        self.curve = None

    def receive(self, raw: str | bytes) -> None:
        payload = raw.encode(self.text_encoding) if isinstance(raw, str) else raw
        length = len(payload)
        self.bytes += length
        msg = json.loads(payload)
        if msg["op"] in {"set", "del", "page", "query"}:
            self.deltas += length
        for item in msg["elements"] if msg["op"] == "snapshot" else [msg]:
            if item.get("kind") == "chart" and item["props"]["mark"] == "line":
                self.curve = [item["props"]["x"], item["props"]["series"][0]["values"]]
        run = msg.get("run") or {}
        if run.get("execution") and not run["busy"]:
            self.runs.append(run)

    def interaction(self, page, expected, event, change):
        start, delta_start, n = self.bytes, self.deltas, len(self.runs)
        page.evaluate("d => { window.expected=d; }", {k: expected[k] for k in ("metrics", "first")})
        page.evaluate(_ARM, event)
        change()
        sample = page.evaluate("() => window.measured")
        assert len(self.runs) == n + 1 and not self.runs[-1].get("rejected")
        assert self.curve == expected["daily"]
        before, after = [item["execution"]["work"] for item in self.runs[-2:]]
        sample.update({key: value - before[key] for key, value in after.items()})
        trace = self.runs[-1]["execution"]
        assert all(sample[key] == value for key, value in trace["last_work"].items())
        assert sample["browser_bytes"] == self.deltas - delta_start
        sample["resident_table_bytes"] = trace["resident_table_bytes"]
        sample.update(run_ms=self.runs[-1]["ms"], websocket_bytes=self.bytes - start)
        assert sample["aggregate_plans"] == 1 and sample["aggregates"] == 4, sample
        return sample


def export(page, kind, expected_ids):
    button = (
        page.get_by_role("button", name="Export XLSX")
        if kind == "xlsx"
        else page.locator(".table-export", has_text="CSV")
    )
    with page.expect_download() as job:
        button.click()
    path = job.value.path()
    if kind == "xlsx":
        with zipfile.ZipFile(path) as workbook:
            sheet = ET.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
            ids = [row[0].find(".//{*}t").text for row in sheet.findall(".//{*}row")]
    else:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            ids = [row[0] for row in csv.reader(stream)]
    assert ids == ["customer_id", *expected_ids], (ids[:3], len(ids), len(expected_ids))
    return len(ids) - 1


def full_export(page, rows):
    """Compare every exported cell without loading the XML document into RAM."""
    with page.expect_download() as job:
        page.get_by_role("button", name="Export XLSX").click()
    path = job.value.path()
    columns = ["customer_id", "invoice_date", "segment", "region", "revenue", "units", "returns"]

    def records():
        yield tuple(columns)
        for batch in rows.select(columns).to_batches(max_chunksize=4096):
            for record in zip(*(col.to_pylist() for col in batch.columns), strict=True):
                yield tuple(map(str, record))

    def cells(stream):
        sheet = None
        for event, elem in ET.iterparse(stream, events=("start", "end")):
            if event == "start" and elem.tag.endswith("}sheetData"):
                sheet = elem
            elif event == "end" and elem.tag.endswith("}row"):
                yield tuple("".join(cell.itertext()) for cell in elem)
                sheet.clear()

    with zipfile.ZipFile(path) as workbook, workbook.open("xl/worksheets/sheet1.xml") as stream:
        for i, (actual, wanted) in enumerate(zip(cells(stream), records(), strict=True)):
            assert actual == wanted, (i, actual, wanted)
    job.value.delete()
    return i  # The first row is the header.


def cockpit(browser, folder, repeats):
    pilot = Path(__file__).resolve().parents[2] / "examples" / "reactive"
    folder.mkdir()
    for name in ("billing_dashboard.py", "sample_invoices.py"):
        shutil.copyfile(pilot / name, folder / name)
    parquet = folder / "sample_invoices.parquet"
    invoices().write_parquet(parquet)
    rows = pq.read_table(parquet)
    assert len(rows) == 500_000
    full = expected(rows)
    north = expected(rows, region="North")
    capture = Capture(browser_name=browser.browser_type.name)
    with (
        serve(folder / "billing_dashboard.py", inspect=True) as url,
        client(browser, url, on_frame=capture.receive) as page,
    ):
        page.locator(".rows .row[aria-selected]").first.wait_for()
        assert capture.curve == expected(rows, month="September 2026")["daily"]
        month = page.locator('[data-id="k:month"] select')
        period = capture.interaction(
            page, full, "change", lambda: month.select_option(label="June to September 2026")
        )
        assert period["scans"] == 1
        samples = {"select": [], "clear": []}
        bar = page.locator(".chart .bar").first
        for _ in range(repeats):
            for name, target in (("select", north), ("clear", full)):
                sample = capture.interaction(page, target, "click", bar.click)
                assert sample["scans"] == 0
                assert sample["table_slices"] == 1 and sample["table_bytes"] == 0
                assert sample["slice_bytes"] == (4 * north["metrics"][1] if name == "select" else 0)
                assert page.locator(".bar.picked").count() == int(name == "select")
                samples[name].append(sample)

        n_exported = full_export(page, rows)
        # A second simultaneous session on the same worker cannot change the first.
        with client(browser, url) as second:
            second.locator(".rows .row[aria-selected]").first.wait_for()
            second.locator(".multi summary").click()
            second.locator(".multi label", has_text="Wholesale").click()
            n = expected(rows, month="September 2026", segment="Wholesale")["metrics"][1]
            second.locator(f'.scroller[aria-rowcount="{n + 1}"] .row[aria-selected]').first.wait_for()
            assert page.locator(".scroller").get_attribute("aria-rowcount") == "500001"
            assert page.locator(".multi .tag").count() == 0

        # A category absent from a new domain still constrains the table and XLSX.
        choice = page.locator(".chart-selection")
        capture.interaction(
            page, expected(rows, region="Island"), "change", lambda: choice.select_option(label="Island")
        )
        absent = capture.interaction(
            page,
            expected(rows, month="August 2026", region="Island"),
            "change",
            lambda: month.select_option(label="August 2026"),
        )
        assert absent["scans"] == 1 and "Island" in choice.locator("option:checked").inner_text()
        missing = page.get_by_role("button", name="Clear filter: Island")
        assert missing.is_visible()
        assert page.locator(".bar.muted-bar").count() == page.locator(".bar").count() > 0
        assert export(page, "xlsx", []) == 0
        capture.interaction(
            page, expected(rows, month="August 2026"), "click", missing.click
        )
        assert not missing.count() and not page.locator(".bar.muted-bar").count()
        capture.interaction(
            page,
            expected(rows, month="September 2026"),
            "change",
            lambda: month.select_option(label="September 2026"),
        )
        capture.interaction(page, expected(rows, month="September 2026", region="North"), "click", bar.click)
        # Descending order, more than one 200-row page. No Python event for search/sort/export.
        commits = len(capture.runs)
        ids = rows.filter(
            pc.and_(pc.equal(rows["month"], "September 2026"), pc.equal(rows["region"], "North"))
        )["customer_id"]
        expected_ids = sorted((i for i in ids.to_pylist() if i.startswith("P000")), reverse=True)
        assert len(expected_ids) > 200
        page.locator(".table-search").fill("P000")
        page.locator(f'.scroller[aria-rowcount="{len(expected_ids) + 1}"]').wait_for()
        for _ in range(2):
            page.locator(".head button").first.click()
        page.locator(".rows .row", has_text=expected_ids[0]).first.wait_for()
        downloads = {kind: export(page, kind, expected_ids) for kind in ("xlsx", "csv")}
        assert len(capture.runs) == commits
        page.locator(".scroller").press("Enter")
        page.get_by_text("Selection: 1", exact=True).wait_for()
        assert len(capture.runs) == commits + 1
        assert (
            capture.runs[-1]["execution"]["work"]["table_bytes"]
            == capture.runs[-2]["execution"]["work"]["table_bytes"]
        )
        page.locator("#execution-inspector summary").click()
        page.locator(".execution-cost", has_text="Python → Rust").wait_for()
        page.locator("#execution-inspector summary").click()
        sizes = layout(page)
    return {
        "measure": "click through four correct metrics, actual first row and two animation frames (ms)",
        "rows": len(rows),
        "polars": version("polars"),
        "mount": capture.runs[0]["execution"]["work"],
        "period": period,
        "samples": samples,
        "median_ms": {k: statistics.median(s["visible_ms"] for s in v) for k, v in samples.items()},
        "expected": {"all": full["metrics"], "north": north["metrics"]},
        "export_rows": downloads,
        "full_xlsx_rows": n_exported,
        "orphan_rows": 0,
        "sessions": 2,
        "layout": sizes,
    }
