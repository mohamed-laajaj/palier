"""Public applications, checked against receipts and files outside the runtime."""

import csv
import io
import json

import pytest
from test_server_boundaries import SERVER, _app, _get, _run, _send
from test_server_protocol import _settled
from websockets.sync.client import connect

pytestmark = pytest.mark.skipif(not SERVER.is_file(), reason="build the release binary first")


def _accept(ws):
    delta, run = _run(ws, {"k:accept": True})
    assert not run.get("rejected") and any(
        item["id"] == "k:accept" and item["props"]["pending"] for item in delta
    )
    complete, _ = _run(ws)
    return next(item["props"]["value"] for item in complete if item["id"] == "k:result")


def test_quote_belongs_to_the_click_and_the_customer(tmp_path):
    source = """
        import json
        from pathlib import Path
        import palier as p

        plan = p.select("Plan", ["Silver", "Gold"], key="plan")
        hide = p.toggle("Hide details", key="hide")
        p.text(plan)

        @p.query(inputs={"plan": plan})
        async def quote(plan):
            return {"Silver": 25, "Gold": 75}[plan]

        @p.view
        def detail():
            if not hide():
                p.metric("Price", quote(), key="price")

        @p.command
        async def accept(selected, ctx):
            try:
                price = quote()
            except RuntimeError:
                return "Refresh the quote"
            with Path("receipts").open("a", encoding="utf-8") as out:
                print(json.dumps([ctx.user.id, selected, price]), file=out)
            return "Accepted"

        p.button("Accept", key="accept", command=accept, args=(plan,))
        p.metric("Status", accept.result, key="result")
    """
    receipts = tmp_path / "receipts"
    with _app(tmp_path, source, PALIER_AUTH_MODE="headers", PALIER_WATCH="0") as url:
        endpoint = url.replace("http:", "ws:") + "/ws"
        first = {"X-Forwarded-User": "first"}
        second = {"X-Forwarded-User": "second"}
        with connect(endpoint, additional_headers=first) as a:
            sid = json.loads(a.recv(timeout=5))["sid"]
            assert _settled(a)["k:price"]["props"]["value"] == "25"
            _run(a, {"k:hide": True})
            _run(a, {"k:plan": "Gold"})
            status = _accept(a)
        assert status in {"Accepted", "Refresh the quote"}
        with connect(endpoint, additional_headers=second) as b:
            assert json.loads(b.recv(timeout=5))["sid"] != sid
            assert _settled(b)["k:price"]["props"]["value"] == "25"
            assert _accept(b) == "Accepted"
        # A transport reconnect must not replay the previous intent.
        with connect(endpoint + "?sid=" + sid, additional_headers=first) as resumed:
            assert json.loads(resumed.recv(timeout=5))["resumed"]
            snapshot = json.loads(resumed.recv(timeout=5))
            assert snapshot["op"] == "snapshot"
            assert any(row["id"] == "k:plan" and row["props"]["value"] == "Gold"
                       for row in snapshot["elements"])
        expected = [["first", "Gold", 75]] if status == "Accepted" else []
        expected.append(["second", "Silver", 25])
        actual = [json.loads(line) for line in receipts.read_text(encoding="utf-8").splitlines()]
        assert actual == expected


def test_report_matches_chart_grid_pages_and_download(tmp_path):
    pytest.importorskip("polars")
    source = """
        from datetime import date
        from decimal import Decimal
        import palier as p
        import pyarrow as pa

        source = p.data(pa.table({
            "id": [10, 11, 12, 13],
            "area": ["N", "S", "N", "S"],
            "units": [3, 5, 7, 9],
            "price": [Decimal("1.11"), Decimal("2.50"), None, None],
            "day": [date(2026, 1, i) for i in range(1, 5)],
        }))
        area = p.select("Area", ["N", "S"], key="area")
        rows = source.where(area=area).sort("id", descending=True)
        p.metric("Units", rows.sum("units"), key="total")
        p.bar(rows, x="area", y="units", agg="sum", key="chart")
        grid = p.table(rows, key="rows", row_key="id")
        p.download("Download", data=grid.filtered, format="csv")
    """
    with _app(tmp_path, source, PALIER_WATCH="0") as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid = json.loads(ws.recv(timeout=5))["sid"]
        _settled(ws)
        for area, expected in (
            ("S", [[13, "S", 9, None, "2026-01-04"], [11, "S", 5, "2.50", "2026-01-02"]]),
            ("N", [[12, "N", 7, None, "2026-01-03"], [10, "N", 3, "1.11", "2026-01-01"]]),
        ):
            _send(ws, {"k:area": area})
            state = _settled(ws)
            count = sum(row[2] for row in expected)
            assert state["k:total"]["props"]["value"] == str(count)
            chart = state["k:chart"]["props"]
            assert chart["x"] == [area] and chart["series"][0]["values"] == [count]
            ref = state["k:rows"]["props"]["ref"]
            table = f"{url}/table/{sid}/{ref}"
            pages = [json.loads(_get(f"{table}?limit=1&offset={i}")) for i in (0, 1)]
            assert all(page["total"] == len(expected) for page in pages)
            display = [[None if x is None else str(x) for x in row] for row in expected]
            assert [page["rows"][0] for page in pages] == display
            data = _get(table + "/export?format=csv").decode("utf-8-sig")
            header, *records = csv.reader(io.StringIO(data))
            assert header == ["id", "area", "units", "price", "day"]
            assert records == [["" if x is None else str(x) for x in row] for row in expected]
