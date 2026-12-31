"""Asset lifecycle across pending states, recoverable errors, siblings, navigation, and unmount."""

from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.request
from typing import Any

import pytest
from test_server_boundaries import SERVER, _app
from websockets.sync.client import connect

requires_server = pytest.mark.skipif(not SERVER.is_file(), reason="build palier-server first")
MODULE_JS = (
    "export function mount(node, data) {"
    " const update = x => node.textContent = 'Module: ' + x.label;"
    " update(data); return { update }; }\n"
)


def _http_status(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=5.0) as resp:
            resp.read()
            return resp.status
    except urllib.error.HTTPError as err:
        return err.code


def _settle_ws(ws, elems: dict[str, dict[str, Any]], *, wait_pending: bool = True) -> dict[str, Any]:
    while True:
        msg = json.loads(ws.recv(timeout=10))
        op = msg["op"]
        if op == "snapshot":
            elems.clear()
            for item in msg.get("elements", []):
                elems[item["id"]] = item
        elif op == "set":
            elems[msg["id"]] = msg
        elif op == "del":
            elems.pop(msg["id"], None)
        run = msg.get("run") if op in ("snapshot", "run") else None
        if run and not run["busy"] and (not wait_pending or not (run.get("native") or {}).get("pending")):
            ws.palier_view = run["native"]
            return run


def _send_event(ws, values: dict[str, Any]) -> None:
    wire = ws.palier_view
    ws.send(json.dumps({
        **values,
        "__palier_event__": {
            "id": f"ev-{wire['revision']}-{time.monotonic_ns()}",
            "v": 1,
            "generation": wire["generation"],
            "base": wire["revision"],
        },
    }))


def test_component_and_plotly_keep_asset_ref_across_wait_and_error_without_retransfer(tmp_path, mount):
    pytest.importorskip("plotly")
    (tmp_path / "module.js").write_text(MODULE_JS, encoding="utf-8", newline="\n")
    app, ops = mount("""
        import asyncio
        import palier as p

        mode = p.select("Mode", ["alpha", "beta", "fail"], key="mode")

        @p.query(inputs={"mode": mode})
        async def report(mode):
            await asyncio.sleep(0.01)
            if mode == "fail":
                raise ValueError("temporary")
            return {"label": mode}

        p.component("module.js", props=report, key="display")
        p.plotly(
            p.derived(lambda: {"data": [], "layout": {"title": {"text": report()["label"]}}}),
            key="chart",
        )
        p.metric("Plain", p.derived(lambda: report()["label"]), key="plain")
    """)
    assets = {op["ref"]: op for op in ops if op["op"] == "asset"}
    comp_ref = hashlib.sha256(MODULE_JS.encode("utf-8")).hexdigest()
    assert comp_ref in assets and len(assets) == 2
    plot_ref = next(r for r in assets if r != comp_ref)

    # Initial pending spinners carry asset_ref only for asset-backed elements.
    initial = {op["id"]: op for op in ops if op["op"] == "set"}
    assert initial["k:display"]["kind"] == "spinner"
    assert initial["k:display"]["props"]["asset_ref"] == comp_ref
    assert initial["k:chart"]["kind"] == "spinner"
    assert initial["k:chart"]["props"]["asset_ref"] == plot_ref
    assert initial["k:plain"]["kind"] == "spinner"
    assert "asset_ref" not in initial["k:plain"]["props"]

    app.settle()
    # Async refresh: wait -> success -> wait -> success without re-sending assets.
    ops.clear()
    app.update(app.prepare({"k:mode": "beta"}))
    waiting = {op["id"]: op for op in ops if op["op"] == "set"}
    assert waiting["k:display"]["kind"] == "spinner" and waiting["k:display"]["props"]["asset_ref"] == comp_ref
    assert waiting["k:chart"]["kind"] == "spinner" and waiting["k:chart"]["props"]["asset_ref"] == plot_ref
    app.settle()
    settled = {op["id"]: op for op in ops if op["op"] == "set"}
    assert settled["k:display"]["kind"] == "component" and settled["k:display"]["props"]["ref"] == comp_ref
    assert settled["k:chart"]["kind"] == "plotly" and settled["k:chart"]["props"]["ref"] == plot_ref
    assert not any(op["op"] == "asset" for op in ops)

    # Recoverable error: error leaves carry asset_ref; recovery never re-sends assets.
    ops.clear()
    app.update(app.prepare({"k:mode": "fail"}))
    app.settle()
    errored = {op["id"]: op for op in ops if op["op"] == "set"}
    assert errored["k:display"]["kind"] == "error" and errored["k:display"]["props"]["asset_ref"] == comp_ref
    assert errored["k:chart"]["kind"] == "error" and errored["k:chart"]["props"]["asset_ref"] == plot_ref
    assert errored["k:plain"]["kind"] == "error" and "asset_ref" not in errored["k:plain"]["props"]

    app.update(app.prepare({"k:mode": "alpha"}))
    app.settle()
    recovered = {op["id"]: op for op in ops if op["op"] == "set"}
    assert recovered["k:display"]["kind"] == "component"
    assert recovered["k:chart"]["kind"] == "plotly"
    assert not any(op["op"] == "asset" for op in ops)


def test_aborted_branch_or_invalid_declaration_never_emits_orphan_asset(tmp_path, mount, error_detail):
    pytest.importorskip("plotly")
    (tmp_path / "module.js").write_text(MODULE_JS, encoding="utf-8", newline="\n")
    app, ops = mount("""
        import palier as p

        @p.view
        def broken_span():
            p.plotly({"data": []}, span=99, key="bad_span")

        @p.view
        def aborted_branch():
            p.component("module.js", props={"label": "A"}, key="comp")
            p.plotly({"data": []}, key="plot")
            raise RuntimeError("abort branch after asset declarations")
    """)
    assert not any(op["op"] == "asset" for op in ops)
    assert not app.screen._element_assets
    errors = [error_detail(op) for op in ops if op.get("kind") == "error"]
    assert len(errors) == 2


def test_normal_navigation_unmounts_and_remounts_assets_cleanly(tmp_path, mount):
    pytest.importorskip("plotly")
    (tmp_path / "module.js").write_text(MODULE_JS, encoding="utf-8", newline="\n")
    app, ops = mount("""
        import palier as p

        def page_a():
            p.component("module.js", props={"label": "A"}, key="comp")
            p.plotly({"data": []}, key="plot")

        def page_b():
            p.text("Other")

        p.navigation({"A": page_a, "B": page_b}, keep_alive=False)
    """)
    assert len([op for op in ops if op["op"] == "asset"]) == 2
    assert set(app.screen._element_assets) == {"k:comp", "k:plot"}

    ops.clear()
    app.update(app.prepare({"k:page": 1}))
    assert {"k:comp", "k:plot"} <= {op["id"] for op in ops if op["op"] == "del"}
    assert not app.screen._element_assets

    ops.clear()
    app.update(app.prepare({"k:page": 0}))
    assert len([op for op in ops if op["op"] == "asset"]) == 2
    assert set(app.screen._element_assets) == {"k:comp", "k:plot"}


@requires_server
def test_http_assets_survive_refresh_error_and_cold_resume_until_last_owner_unmounts(tmp_path):
    pytest.importorskip("plotly")
    from palier.ui.extras import _plotly_asset

    comp_ref = hashlib.sha256(MODULE_JS.encode("utf-8")).hexdigest()
    plot_ref, _ = _plotly_asset()

    # 1. Async wait -> Alpha -> wait -> Beta -> cold sid resume, without and with sibling.
    for pinned in (False, True):
        app_dir = tmp_path / f"async_{pinned}"
        app_dir.mkdir()
        (app_dir / "module.js").write_text(MODULE_JS, encoding="utf-8", newline="\n")
        sibling = (
            '        p.component("module.js", props={"label": "Static"}, key="spare")\n'
            '        p.plotly({"data": []}, key="spare_plot")\n'
        ) if pinned else ""
        script = f"""
        import asyncio
        import palier as p

        flag = p.toggle("Refresh", key="toggle")

        @p.query(inputs={{"flag": flag}})
        async def report(flag):
            await asyncio.sleep(0.05)
            return {{"label": "Beta" if flag else "Alpha"}}

        p.component("module.js", props=report, key="display")
        p.plotly(
            p.derived(lambda: {{"data": [], "layout": {{"title": {{"text": report()["label"]}}}}}}),
            key="chart",
        )
{sibling}"""
        with _app(app_dir, script, PALIER_WATCH="0") as url:
            ws_url = url.replace("http:", "ws:") + "/ws"
            elems: dict[str, dict[str, Any]] = {}
            with connect(ws_url) as ws:
                sid = json.loads(ws.recv(timeout=5))["sid"]
                _settle_ws(ws, elems)
                assert [_http_status(f"{url}/asset/{sid}/{r}") for r in (comp_ref, plot_ref)] == [200, 200]
                _send_event(ws, {"k:toggle": True})
                _settle_ws(ws, elems)
                assert [_http_status(f"{url}/asset/{sid}/{r}") for r in (comp_ref, plot_ref)] == [200, 200]
            with connect(f"{ws_url}?sid={sid}") as ws2:
                hello = json.loads(ws2.recv(timeout=5))
                assert hello.get("resumed") is True
                _settle_ws(ws2, {})
                assert [_http_status(f"{url}/asset/{sid}/{r}") for r in (comp_ref, plot_ref)] == [200, 200]

    # 2. Recoverable error + multiple holders -> remove sibling -> still 200 -> recover -> remove last -> 404.
    multi_dir = tmp_path / "multi"
    multi_dir.mkdir()
    (multi_dir / "module.js").write_text(MODULE_JS, encoding="utf-8", newline="\n")
    multi_script = """
        import palier as p

        show_a = p.toggle("Show A", True, key="show_a")
        show_b = p.toggle("Show B", True, key="show_b")
        fail_a = p.toggle("Fail A", False, key="fail_a")

        @p.derived
        def payload():
            if fail_a():
                raise ValueError("temporary")
            return {"label": "ok"}

        @p.view
        def holder_a():
            if show_a():
                p.component("module.js", props=payload, key="comp_a")
                p.plotly(
                    p.derived(lambda: {"data": [], "layout": {"title": {"text": payload()["label"]}}}),
                    key="plot_a",
                )

        @p.view
        def holder_b():
            if show_b():
                p.component("module.js", props={"label": "B"}, key="comp_b")
                p.plotly({"data": []}, key="plot_b")
    """
    with _app(multi_dir, multi_script, PALIER_WATCH="0") as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        elems = {}
        sid = json.loads(ws.recv(timeout=5))["sid"]
        _settle_ws(ws, elems)
        assert [_http_status(f"{url}/asset/{sid}/{r}") for r in (comp_ref, plot_ref)] == [200, 200]
        # Put holder A into error, then unmount sibling B: A still owns both assets.
        _send_event(ws, {"k:fail_a": True})
        _settle_ws(ws, elems)
        _send_event(ws, {"k:show_b": False})
        _settle_ws(ws, elems)
        assert [_http_status(f"{url}/asset/{sid}/{r}") for r in (comp_ref, plot_ref)] == [200, 200]
        # Recover A: still 200.
        _send_event(ws, {"k:fail_a": False})
        _settle_ws(ws, elems)
        assert [_http_status(f"{url}/asset/{sid}/{r}") for r in (comp_ref, plot_ref)] == [200, 200]
        # Unmount last holder A: both assets are released (404).
        _send_event(ws, {"k:show_a": False})
        _settle_ws(ws, elems)
        assert [_http_status(f"{url}/asset/{sid}/{r}") for r in (comp_ref, plot_ref)] == [404, 404]

    # 3. Initial spinner unmounted before first success releases both assets (no leak).
    early_dir = tmp_path / "early"
    early_dir.mkdir()
    (early_dir / "module.js").write_text(MODULE_JS, encoding="utf-8", newline="\n")
    early_script = """
        import asyncio
        import palier as p

        show = p.toggle("Show", True, key="show")

        @p.view
        def panel():
            if show():
                @p.query(inputs={})
                async def slow():
                    await asyncio.sleep(30)
                    return {"label": "late"}

                p.component("module.js", props=slow, key="comp")
                p.plotly(
                    p.derived(lambda: {"data": [], "layout": {"title": {"text": slow()["label"]}}}),
                    key="plot",
                )
    """
    with _app(early_dir, early_script, PALIER_WATCH="0") as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        elems = {}
        sid = json.loads(ws.recv(timeout=5))["sid"]
        while "k:comp" not in elems or "k:plot" not in elems:
            _settle_ws(ws, elems, wait_pending=False)
        assert [_http_status(f"{url}/asset/{sid}/{r}") for r in (comp_ref, plot_ref)] == [200, 200]
        _send_event(ws, {"k:show": False})
        _settle_ws(ws, elems)
        assert [_http_status(f"{url}/asset/{sid}/{r}") for r in (comp_ref, plot_ref)] == [404, 404]


@requires_server
@pytest.mark.parametrize("kind", ["spinner", "error"])
def test_new_owner_of_same_key_does_not_inherit_the_replaced_asset(tmp_path, kind):
    (tmp_path / "module.js").write_text(MODULE_JS, encoding="utf-8", newline="\n")
    source = f"""
        import asyncio
        import palier as p
        switch = p.toggle("Switch", key="switch")

        @p.query
        async def pending():
            await asyncio.Event().wait()

        @p.derived
        def broken():
            raise ValueError("metric failed")

        @p.view
        def panel():
            if switch():
                p.metric("Replacement", {"pending" if kind == "spinner" else "broken"}, key="slot")
            else:
                p.component("module.js", props={{"label": "first"}}, key="slot")
    """
    with _app(tmp_path, source, PALIER_WATCH="0") as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid = json.loads(ws.recv(timeout=5))["sid"]
        elems = {}
        _settle_ws(ws, elems)
        endpoint = f"{url}/asset/{sid}/{elems['k:slot']['props']['ref']}"
        assert _http_status(endpoint) == 200
        _send_event(ws, {"k:switch": True})
        _settle_ws(ws, elems, wait_pending=False)
        assert elems["k:slot"]["kind"] == kind
        assert "asset_ref" not in elems["k:slot"]["props"]
        assert _http_status(endpoint) == 404
