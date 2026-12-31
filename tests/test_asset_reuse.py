"""Intra-session asset reuse: skip redundant worker transfers while keeping resupply safe."""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request

import pytest
from test_asset_lifecycle import (
    MODULE_JS,
    _http_status,
    _send_event,
    _settle_ws,
    requires_server,
)
from test_server_boundaries import _app
from websockets.sync.client import connect

OTHER_JS = (
    "export function mount(node, data) {"
    " node.textContent = 'Other: ' + data.label;"
    " return { update() {} }; }\n"
)


def _http_get(url: str) -> tuple[int, int]:
    try:
        with urllib.request.urlopen(url, timeout=5.0) as resp:
            return resp.status, len(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, 0


def _cas_entries(url: str) -> int:
    with urllib.request.urlopen(f"{url}/metrics", timeout=5.0) as resp:
        return int(json.loads(resp.read())["asset_cas_entries"])


def _asset_ops(ops: list[dict]) -> list[dict]:
    return [op for op in ops if op["op"] == "asset"]


def test_retained_pages_and_distinct_modules_deduplicate_intra_session(tmp_path, mount):
    pytest.importorskip("plotly")
    (tmp_path / "module.js").write_text(MODULE_JS, encoding="utf-8", newline="\n")
    (tmp_path / "other.js").write_text(OTHER_JS, encoding="utf-8", newline="\n")
    comp_ref = hashlib.sha256(MODULE_JS.encode("utf-8")).hexdigest()
    other_ref = hashlib.sha256(OTHER_JS.encode("utf-8")).hexdigest()

    app, ops = mount("""
        import palier as p

        def page_a():
            p.component("module.js", props={"label": "A"}, key="comp_a")
            p.plotly({"data": [{"type": "bar", "x": ["a"], "y": [1]}]}, key="plot_a")

        def page_b():
            p.component("module.js", props={"label": "B"}, key="comp_b")
            p.plotly({"data": [{"type": "bar", "x": ["b"], "y": [2]}]}, key="plot_b")

        def page_other():
            p.component("other.js", props={"label": "C"}, key="comp_c")

        p.navigation({"A": page_a, "B": page_b, "Other": page_other}, keep_alive=True)
    """)
    initial_assets = {op["ref"] for op in _asset_ops(ops)}
    assert comp_ref in initial_assets and len(initial_assets) == 2
    plot_ref = next(r for r in initial_assets if r != comp_ref)

    # Switching to retained page B reuses both resident assets with zero worker re-transfers.
    ops.clear()
    app.update(app.prepare({"k:page": 1}))
    assert _asset_ops(ops) == []
    sets_b = {op["id"]: op for op in ops if op["op"] == "set"}
    assert sets_b["k:comp_b"]["props"]["ref"] == comp_ref
    assert sets_b["k:plot_b"]["props"]["ref"] == plot_ref

    # Counter-witness: a distinct JS module still transfers its own asset once.
    ops.clear()
    app.update(app.prepare({"k:page": 2}))
    assert [op["ref"] for op in _asset_ops(ops)] == [other_ref]

    # Returning to A and B emits no further assets.
    ops.clear()
    app.update(app.prepare({"k:page": 0}))
    app.update(app.prepare({"k:page": 1}))
    assert _asset_ops(ops) == []


def test_direct_replacement_reuses_while_last_unmount_and_reload_resupply(tmp_path, mount):
    pytest.importorskip("plotly")
    (tmp_path / "module.js").write_text(MODULE_JS, encoding="utf-8", newline="\n")

    app, ops = mount("""
        import palier as p

        def page_a():
            p.component("module.js", props={"label": "A"}, key="comp_a")
            p.plotly({"data": []}, key="plot_a")

        def page_b():
            p.component("module.js", props={"label": "B"}, key="comp_b")
            p.plotly({"data": []}, key="plot_b")

        def page_empty():
            p.text("Empty")

        p.navigation({"A": page_a, "B": page_b, "Empty": page_empty}, keep_alive=False)
    """)
    assert len(_asset_ops(ops)) == 2

    # Atomic del(A) + set(B) keeps both assets live in the same commit: zero re-transfer.
    ops.clear()
    app.update(app.prepare({"k:page": 1}))
    assert _asset_ops(ops) == []
    assert {"k:comp_a", "k:plot_a"} <= {op["id"] for op in ops if op["op"] == "del"}
    assert {"k:comp_b", "k:plot_b"} <= {op["id"] for op in ops if op["op"] == "set"}

    # Unmounting the last owners clears resident tracking so returning to A re-supplies both.
    ops.clear()
    app.update(app.prepare({"k:page": 2}))
    assert not app.screen._element_assets
    assert not app.screen._resident_assets

    ops.clear()
    app.update(app.prepare({"k:page": 0}))
    assert len(_asset_ops(ops)) == 2

    # Hot reload creates a fresh Screen and always re-emits live assets.
    ops.clear()
    app.reload(app.program)
    assert len(_asset_ops(ops)) == 2


def test_second_owner_reuses_asset_while_first_owner_waits_or_errors(tmp_path, mount):
    pytest.importorskip("plotly")
    (tmp_path / "module.js").write_text(MODULE_JS, encoding="utf-8", newline="\n")

    app, ops = mount("""
        import asyncio
        import palier as p

        mode = p.select("Mode", ["ok", "fail"], key="mode")
        show_a = p.toggle("Show A", True, key="show_a")
        show_b = p.toggle("Show B", False, key="show_b")

        @p.query(inputs={"mode": mode})
        async def report(mode):
            await asyncio.sleep(0.01)
            if mode == "fail":
                raise ValueError("temporary")
            return {"label": mode}

        @p.view
        def holder_a():
            if show_a():
                p.component("module.js", props=report, key="comp_a")
                p.plotly(
                    p.derived(lambda: {"data": [], "layout": {"title": {"text": report()["label"]}}}),
                    key="plot_a",
                )

        @p.view
        def holder_b():
            if show_b():
                p.component("module.js", props={"label": "B"}, key="comp_b")
                p.plotly({"data": []}, key="plot_b")
    """)
    assert len(_asset_ops(ops)) == 2

    # Mount second owner while first owner is still pending (spinner): zero re-transfer.
    ops.clear()
    app.update(app.prepare({"k:show_b": True}))
    assert _asset_ops(ops) == []
    app.settle()
    assert _asset_ops(ops) == []

    # Put owner A in error, unmount B, then remount B while A stays in error: zero re-transfer.
    ops.clear()
    app.update(app.prepare({"k:mode": "fail"}))
    app.settle()
    app.update(app.prepare({"k:show_b": False}))
    app.update(app.prepare({"k:show_b": True}))
    assert _asset_ops(ops) == []

    # Unmount both owners (including errored A): resident set clears and remount re-supplies.
    ops.clear()
    app.update(app.prepare({"k:show_a": False, "k:show_b": False}))
    assert not app.screen._resident_assets

    ops.clear()
    app.update(app.prepare({"k:show_b": True}))
    assert len(_asset_ops(ops)) == 2


@requires_server
def test_server_reuses_worker_bytes_handles_error_cold_resume_last_ref_and_new_session(tmp_path):
    pytest.importorskip("plotly")
    from palier.ui.extras import _plotly_asset

    comp_ref = hashlib.sha256(MODULE_JS.encode("utf-8")).hexdigest()
    plot_ref, plotly_bytes = _plotly_asset()
    bundle_size = len(plotly_bytes)

    # 1. Retained pages (keep_alive=True) + direct non-retained handoff (keep_alive=False):
    #    worker_bytes drops from >4.7 MiB on mount to a small JSON delta on switch, while HTTP stays 200.
    for keep_alive in (True, False):
        nav_dir = tmp_path / f"nav_{keep_alive}"
        nav_dir.mkdir()
        (nav_dir / "module.js").write_text(MODULE_JS, encoding="utf-8", newline="\n")
        nav_script = f"""
        import palier as p

        def page_a():
            p.component("module.js", props={{"label": "A"}}, key="comp_a")
            p.plotly({{"data": [{{"type": "bar", "x": ["a"], "y": [1]}}]}}, key="plot_a")

        def page_b():
            p.component("module.js", props={{"label": "B"}}, key="comp_b")
            p.plotly({{"data": [{{"type": "bar", "x": ["b"], "y": [2]}}]}}, key="plot_b")

        p.navigation({{"A": page_a, "B": page_b}}, keep_alive={keep_alive})
        """
        with (
            _app(nav_dir, nav_script, PALIER_WATCH="0", PALIER_INSPECT="1") as url,
            connect(url.replace("http:", "ws:") + "/ws") as ws,
        ):
            elems = {}
            sid = json.loads(ws.recv(timeout=5))["sid"]
            mount_run = _settle_ws(ws, elems)
            assert mount_run["execution"]["last_work"]["worker_bytes"] > bundle_size
            assert [_http_status(f"{url}/asset/{sid}/{r}") for r in (comp_ref, plot_ref)] == [200, 200]

            _send_event(ws, {"k:page": 1})
            switch_run = _settle_ws(ws, elems)
            assert switch_run["execution"]["last_work"]["worker_bytes"] < 32_768
            assert _http_get(f"{url}/asset/{sid}/{plot_ref}") == (200, bundle_size)
            assert _http_status(f"{url}/asset/{sid}/{comp_ref}") == 200

    # 2. Two owners, recoverable error, cold ?sid= resume, last-owner release (404/CAS=0),
    #    remount re-supply, and independent second session.
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    (live_dir / "module.js").write_text(MODULE_JS, encoding="utf-8", newline="\n")
    live_script = """
        import palier as p

        show_a = p.toggle("Show A", True, key="show_a")
        show_b = p.toggle("Show B", False, key="show_b")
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
    with _app(live_dir, live_script, PALIER_WATCH="0", PALIER_INSPECT="1") as url:
        ws_url = url.replace("http:", "ws:") + "/ws"
        elems1 = {}
        with connect(ws_url) as ws1:
            sid1 = json.loads(ws1.recv(timeout=5))["sid"]
            run_s1 = _settle_ws(ws1, elems1)
            assert run_s1["execution"]["last_work"]["worker_bytes"] > bundle_size
            assert [_http_status(f"{url}/asset/{sid1}/{r}") for r in (comp_ref, plot_ref)] == [200, 200]

            # Fail A, mount B while A is errored: zero bundle re-transfer and still HTTP 200.
            _send_event(ws1, {"k:fail_a": True})
            _settle_ws(ws1, elems1)
            _send_event(ws1, {"k:show_b": True})
            run_b = _settle_ws(ws1, elems1)
            assert run_b["execution"]["last_work"]["worker_bytes"] < 32_768
            assert [_http_status(f"{url}/asset/{sid1}/{r}") for r in (comp_ref, plot_ref)] == [200, 200]

            # Second concurrent session starts fresh (intra-session phase 1) and owns its own access.
            with connect(ws_url) as ws2:
                elems2 = {}
                sid2 = json.loads(ws2.recv(timeout=5))["sid"]
                assert sid2 != sid1
                run_s2 = _settle_ws(ws2, elems2)
                assert run_s2["execution"]["last_work"]["worker_bytes"] > bundle_size
                assert [_http_status(f"{url}/asset/{sid2}/{r}") for r in (comp_ref, plot_ref)] == [200, 200]

                # Unmount both holders in session 1 -> 404 in sid1, still 200 in sid2.
                _send_event(ws1, {"k:show_a": False, "k:show_b": False})
                _settle_ws(ws1, elems1)
                assert [_http_status(f"{url}/asset/{sid1}/{r}") for r in (comp_ref, plot_ref)] == [404, 404]
                assert [_http_status(f"{url}/asset/{sid2}/{r}") for r in (comp_ref, plot_ref)] == [200, 200]

                # Unmount session 2 as well -> global CAS drops to 0 (no infinite retention).
                _send_event(ws2, {"k:show_a": False})
                _settle_ws(ws2, elems2)
                assert [_http_status(f"{url}/asset/{sid2}/{r}") for r in (comp_ref, plot_ref)] == [404, 404]
                assert _cas_entries(url) == 0

            # Remount in session 1 after full release -> re-transfers bundle and restores HTTP 200.
            _send_event(ws1, {"k:show_b": True})
            run_remount = _settle_ws(ws1, elems1)
            assert run_remount["execution"]["last_work"]["worker_bytes"] > bundle_size
            assert [_http_status(f"{url}/asset/{sid1}/{r}") for r in (comp_ref, plot_ref)] == [200, 200]
            assert _cas_entries(url) == 2

        # Cold reconnect (?sid=) after reuse and remount still serves both assets.
        with connect(f"{ws_url}?sid={sid1}") as ws_cold:
            hello = json.loads(ws_cold.recv(timeout=5))
            assert hello.get("resumed") is True
            _settle_ws(ws_cold, {})
            assert [_http_status(f"{url}/asset/{sid1}/{r}") for r in (comp_ref, plot_ref)] == [200, 200]
