"""Regression tests covering all audit 1.1.0 hardening fixes."""

from __future__ import annotations

import asyncio
import csv
import datetime as dt
import gzip
import io
import json
import math
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from types import SimpleNamespace

import palier as p
import pytest
from palier import diagnostics, knobs
from palier.chat_store import chat_store
from palier.design import Theme
from palier.errors import PalierError
from palier.export import _render_inline_md, export_html
from palier.pep723 import parse_pep723, uv_launcher
from palier.reactive import Runtime
from palier.reactive.signal import Derived, State, _same
from palier.sanitize import has_unsafe_css_constructs, sanitize_css
from palier.ui.jobs import Broker, WorkerLoop, _Loop
from palier.ui.recovery import _pack, _unpack
from palier.ui.spool import Spool

ROOT = Path(__file__).resolve().parents[1]

# Minimal valid 1x1 PNG bytes.
_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def test_deep_derived_chain_iterative_pull():
    rt = Runtime()
    nodes: list[State[int] | Derived[int]] = []
    with rt.initial_mount():
        base = State(1)
        node: State[int] | Derived[int] = base
        for _ in range(1_500):
            prev = node
            node = Derived(lambda p_node=prev: p_node() + 1)
            nodes.append(node)
    # Prime dependencies bottom-up once, then propagate & pull iteratively across 1,500 hops (> sys.getrecursionlimit).
    for item in nodes:
        item.peek()
    assert node.peek() == 1_501
    with rt.batch():
        base.set(10)
    assert node.peek() == 1_510
    rt.close()


def test_deep_derived_chain_cold_pull_and_deep_cycle():
    from palier.reactive.owner import ReactiveError

    rt = Runtime()
    with rt.initial_mount():
        base = State(1)
        node: State[int] | Derived[int] = base
        for _ in range(1_500):
            prev = node
            node = Derived(lambda p_node=prev: p_node() + 1)
    # Cold pull directly from the leaf without bottom-up priming must not hit RecursionError.
    assert node.peek() == 1_501
    with rt.batch():
        base.set(42)
    assert node.peek() == 1_542
    assert not rt._path
    rt.close()

    # Deep cycles spanning multiple trampoline chunks still report ReactiveError cleanly.
    rt_cycle = Runtime()
    holder: list[Derived[int]] = []
    with rt_cycle.initial_mount():
        head = Derived(lambda: holder[0]() + 1)
        cur: Derived[int] = head
        for _ in range(200):
            prev = cur
            cur = Derived(lambda p_node=prev: p_node() + 1)
        holder.append(cur)
    with pytest.raises(ReactiveError, match="Reactive dependency cycle"):
        cur.peek()
    assert not rt_cycle._path
    rt_cycle.close()


def test_structural_same_skips_redundant_downstream_recompute():
    assert _same(p.ALL, p.ALL)
    assert _same(p.NULL, p.NULL)
    assert not _same(p.ALL, p.NULL)
    assert _same(p.Selection(("a", "b")), p.Selection(("a", "b")))
    assert not _same(p.Selection(("a",)), p.Selection(("b",)))
    assert _same(frozenset({1, 2}), frozenset({1, 2}))
    assert _same(("x", 1), ("x", 1))
    # Lists and aliased dicts stay conservative so in-place callers are never missed;
    # distinct equal scalar-keyed dicts short-circuit downstream recomputation.
    assert not _same([1, 2], [1, 2])
    same_ref = {"a": 1}
    assert not _same(same_ref, same_ref)
    assert _same({"a": 1}, {"a": 1})
    assert not _same({1: "a"}, {True: "a"})

    runs = 0
    rt = Runtime()
    with rt.initial_mount():
        src = State(0)
        mid = Derived(lambda: p.Selection(("a",)) if src() >= 0 else p.Selection(("b",)))

        def downstream():
            nonlocal runs
            runs += 1
            return mid().keys

        leaf = Derived(downstream)
    assert leaf.peek() == ("a",)
    assert runs == 1
    with rt.batch():
        src.set(1)
    assert leaf.peek() == ("a",)
    assert runs == 1
    rt.close()


def test_recovery_packs_and_unpacks_all_and_null_and_chat_with_select(mount, causes):
    for sentinel in (p.ALL, p.NULL):
        packed = _pack(sentinel)
        assert _unpack(packed) is sentinel
    packed_nested = _pack({"region": p.ALL, "missing": p.NULL, "sel": p.Selection(("North",))})
    unpacked = _unpack(packed_nested)
    assert unpacked["region"] is p.ALL
    assert unpacked["missing"] is p.NULL
    assert unpacked["sel"] == p.Selection(("North",))

    app, ops = mount(
        """
        import palier as p

        region = p.select("Region", [p.ALL, "North", "South", p.NULL], value=p.ALL, key="region")
        bot = p.chat("Assistant")

        @bot.on_message(capture={"region": region})
        def reply(turn, region):
            return f"Region: {region!r}"
        """
    )
    app.settle()
    assert not causes
    assert not [op for op in ops if op.get("kind") == "error"]
    assert app.checkpoint() is not None


def test_css_level3_escape_sanitization():
    for payload in (
        r"body { background: \75 rl(https://evil.example/p.png); }",
        r"body { background: \000075rl(https://evil.example/p.png); }",
        r"body { background: u\72 l(https://evil.example/p.png); }",
        r"\@import 'https://evil.example/x.css';",
        r"body { background: /* bypass */url(https://evil.example/x.png); }",
        r"body { background: image-set('https://evil.example/a.png' 1x); }",
        r"body { background: -webkit-image-set('https://evil.example/a.png' 1x); }",
        r"body { background: src('https://evil.example/a.png'); }",
        r"body { color: red; }</style><script>alert(1)</script>",
    ):
        assert has_unsafe_css_constructs(payload), payload
        cleaned = sanitize_css(payload)
        assert "evil.example" not in cleaned and "</style" not in cleaned.lower(), (payload, cleaned)
        with pytest.raises((ValueError, PalierError)):
            Theme(name="bad", css=payload)

    clean = sanitize_css("/* safe note */\n:root { --pal-accent: #123456; }")
    assert "--pal-accent" in clean
    assert not has_unsafe_css_constructs(":root { --pal-accent: #123456; }")


def test_markdown_linear_time_python_and_js():
    adversarial = "[a](" + "(" * 50_000 + "!"
    t0 = time.perf_counter()
    rendered = _render_inline_md(adversarial)
    py_elapsed = time.perf_counter() - t0
    assert py_elapsed < 0.25, f"Python inline markdown took {py_elapsed:.3f}s"
    assert "[a](" in rendered

    node_script = (
        "import { inline } from './server/web/dom.js';"
        "globalThis.document = { createElement: (t) => ({ tagName: t, attrs: {}, children: [], "
        "setAttribute(k, v){ this.attrs[k]=v; }, append(...c){ this.children.push(...c); } }) };"
        "const s = '[a](' + '('.repeat(50000) + '!';"
        "const t0 = performance.now();"
        "const out = inline(s);"
        "const dt = performance.now() - t0;"
        "if (dt > 250) { console.error('too slow:', dt); process.exit(2); }"
        "console.log(JSON.stringify({ ms: dt, len: out.length }));"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", node_script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    result = json.loads(proc.stdout)
    assert result["ms"] < 250


def test_worker_loop_submit_counts_and_broker_forgets_cuts():
    worker = WorkerLoop()
    worker.attach()
    worker._loop = _Loop("test-audit-submit")
    done_ev = threading.Event()

    async def delayed():
        await asyncio.sleep(0.05)
        done_ev.set()

    assert worker.submit(delayed) is True
    # Release immediately while submitted coroutine is still running: loop must wait for _count == 0.
    worker.release()
    assert done_ev.wait(timeout=3.0)

    broker = Broker()
    broker.cuts[("scope-1", "k")] = "cut-val"
    broker.forget(("scope-1",))
    assert ("scope-1", "k") not in broker.cuts


def test_metric_currency_percent_nan_and_negative_zero(mount, tmp_path):
    source = textwrap.dedent("""\
        import palier as p

        p.metric("EUR", 12.5, format="EUR")
        p.metric("USD", 12.5, format="USD")
        p.metric("GBP", 12.5, format="GBP")
        p.metric("Share", 0.256, format="percent")
        p.metric("Missing", float("nan"), format="EUR")
        p.metric("NegZero", -0.0, format="EUR")
    """)
    app, ops = mount(source)
    app.settle()
    by_label = {op["props"]["label"]: op["props"]["value"] for op in ops if op.get("kind") == "metric"}
    assert by_label["EUR"] == "12.50 €"
    assert by_label["USD"] == "$12.50"
    assert by_label["GBP"] == "£12.50"
    assert by_label["Share"] == "25.6%"
    assert by_label["Missing"] == "—"
    assert by_label["NegZero"] == "0.00 €"

    doc, _ = export_html(source, str(tmp_path / "m.py"), strict=True)
    assert "$12.50" in doc and "£12.50" in doc and "25.6%" in doc and "-0.00" not in doc


def test_chart_order_data_and_line_string_order(mount, causes):
    pytest.importorskip("polars")
    source = """
        import palier as p
        import polars as pl

        df = p.data(pl.DataFrame({
            "month": ["Jan", "Feb", "Mar", "Apr"],
            "rev": [10, 30, 20, 40],
        }))
        p.bar(df, x="month", y="rev", order="data", key="b")
        p.line(df, x="month", y="rev", key="l")
    """
    app, ops = mount(source)
    app.settle()
    assert not causes
    charts = {op["id"]: op["props"] for op in ops if op.get("kind") == "chart"}
    assert charts["k:b"]["x"] == ["Jan", "Feb", "Mar", "Apr"]
    assert charts["k:l"]["x"] == ["Jan", "Feb", "Mar", "Apr"]


def test_chart_order_data_rejected_on_warehouse(mount, causes, tmp_path):
    pytest.importorskip("duckdb")
    pytest.importorskip("polars")
    import duckdb

    db = tmp_path / "test.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE sales (month VARCHAR, rev DOUBLE)")
    con.execute("INSERT INTO sales VALUES ('Jan', 10), ('Feb', 20)")
    con.close()

    app, _ = mount(
        f"""
        import palier as p
        wh = p.data(p.sql.duckdb("sales", database={str(db)!r}))
        p.bar(wh, x="month", y="rev", order="data")
        """
    )
    app.settle()
    assert any("order='data'" in str(err) for _, err in causes), causes


def test_histogram_extreme_bounds_and_duckdb_decimal(mount, causes, tmp_path):
    pytest.importorskip("polars")
    app, ops = mount(
        """
        import palier as p
        import polars as pl

        d = p.data(pl.DataFrame({"v": [-1e308, 0.0, 1e308]}))
        p.histogram(d, x="v", bins=4, key="h")
        """
    )
    app.settle()
    assert not causes
    chart = next(op["props"] for op in ops if op.get("id") == "k:h")
    assert sum(chart["series"][0]["values"]) == 3
    assert all(isinstance(e, (int, float)) and math.isfinite(e) for e in chart["edges"])

    duckdb = pytest.importorskip("duckdb")
    db = tmp_path / "dec.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE t (amount DECIMAL(18, 2))")
    con.execute("INSERT INTO t VALUES (10.50), (20.00), (30.75)")
    con.close()

    app2, ops2 = mount(
        f"""
        import palier as p
        wh = p.data(p.sql.duckdb("t", database={str(db)!r}))
        p.histogram(wh, x="amount", bins=3, key="hd")
        """
    )
    app2.settle()
    assert not causes
    chart2 = [op["props"] for op in ops2 if op.get("id") == "k:hd" and op.get("kind") == "chart"][-1]
    assert sum(chart2["series"][0]["values"]) == 3


def test_button_opt_in_queue_prop(mount, causes):
    app, ops = mount(
        """
        import palier as p

        @p.command
        def act():
            return "ok"

        p.button("Default", command=act, key="b1")
        p.button("Queued", command=act, queue=True, key="b2")
        """
    )
    app.settle()
    assert not causes
    buttons = {op["id"]: op["props"] for op in ops if op.get("kind") == "button"}
    assert "queue" not in buttons["k:b1"]
    assert buttons["k:b2"]["queue"] is True


def test_input_secret_contract_and_export_masking(mount, causes, tmp_path):
    source = textwrap.dedent("""\
        import palier as p

        token = p.input("API token", "super-secret-value", secret=True, key="tok")
        p.text(p.derived(lambda: f"len={len(token())}"))
    """)
    app, ops = mount(source)
    app.settle()
    assert not causes
    field = next(op for op in ops if op.get("id") == "k:tok")
    assert field["props"]["type"] == "password"
    assert field["props"]["autocomplete"] == "off"
    assert field["props"]["replayable"] is False
    # Secret field must NOT be saved in recovery checkpoints.
    assert "super-secret-value" not in json.dumps(app.checkpoint() or {})

    doc, _ = export_html(source, str(tmp_path / "secret.py"), strict=True)
    assert "super-secret-value" not in doc
    assert "••••••••" in doc

    app2, _ = mount('import palier as p\np.input("Tok", secret=True, url="tok")\n')
    app2.settle()
    assert any("secret=True" in str(err) for _, err in causes), causes


def test_new_primitives_code_progress_image_expander_live_and_export(mount, causes, tmp_path):
    img_path = tmp_path / "dot.png"
    img_path.write_bytes(_PNG_1X1)
    source = textwrap.dedent(f"""\
        import palier as p

        p.code("SELECT 1;", language="sql")
        p.progress(0.42, label="Loading")
        p.progress(None, label="Waiting")
        p.image({str(img_path)!r}, alt="One pixel", caption="Tiny PNG", width=64)
        with p.expander("More details", expanded=True):
            p.text("Inside expander")
    """)
    app, ops = mount(source)
    app.settle()
    assert not causes
    kinds = {op.get("kind") for op in ops if op.get("op") == "set"}
    assert {"code", "progress", "image", "expander", "text"} <= kinds
    assert any(op.get("op") == "asset" and op.get("mime") == "image/png" for op in ops)

    doc, stats = export_html(source, str(tmp_path / "prim.py"), strict=True)
    assert not stats["warnings"]
    assert "SELECT 1;" in doc
    assert '<progress max="1" value="0.42"' in doc
    assert "data:image/png;base64," in doc
    assert '<details class="expander pal-expander" open>' in doc

    # Refuse SVG in p.image.
    app_svg, _ = mount('import palier as p\np.image(b"<svg><script>alert(1)</script></svg>")\n')
    app_svg.settle()
    assert any("SVG is refused" in str(err) for _, err in causes), causes


def test_download_raw_bytes_and_signal(mount, causes):
    app, ops = mount(
        """
        import palier as p

        n = p.slider("N", 1, 10, 3, key="n")
        payload = p.derived(lambda: f'{{"n": {n()}}}')
        p.download("JSON", data=payload, filename="out.json", mime="application/json")
        """
    )
    app.settle()
    assert not causes
    assets = [op for op in ops if op.get("op") == "asset"]
    buttons = [op for op in ops if op.get("kind") == "download_button"]
    assert assets and assets[-1]["blob"] == b'{"n": 3}'
    assert assets[-1]["mime"] == "application/json"
    assert assets[-1]["filename"] == "out.json"
    assert buttons and buttons[-1]["props"]["filename"] == "out.json"


def test_chat_store_user_version_and_rename_validation(tmp_path):
    db_path = tmp_path / "chat.sqlite3"
    store = chat_store(db_path)
    cid = store.create("owner-1")
    with sqlite3.connect(db_path) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 1
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

    store.rename("owner-1", cid, "Clean title")
    with pytest.raises(ValueError):
        store.rename("owner-1", cid, "   ")
    with pytest.raises(ValueError):
        store.rename("owner-1", cid, "bad\x00title")
    with pytest.raises(ValueError):
        store.rename("owner-1", cid, "x" * 201)


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="POSIX non-root chmod test")
def test_pep723_readonly_parent_fallback(tmp_path):
    ro_dir = tmp_path / "readonly"
    ro_dir.mkdir()
    script = ro_dir / "app.py"
    source = (
        '# /// script\n# dependencies = ["polars"]\n# [tool.uv]\n# offline = true\n# ///\n'
        "import palier as p\n"
    )
    script.write_text(source, encoding="utf-8")
    ro_dir.chmod(0o555)
    try:
        meta = parse_pep723(source)
        with uv_launcher(script, source, meta) as launcher:
            assert launcher is not None and launcher.is_file()
            assert launcher.parent != ro_dir
    finally:
        ro_dir.chmod(0o755)


def test_local_terminal_tty_redaction(monkeypatch):
    monkeypatch.delenv("_PALIER_LOCAL_TERMINAL", raising=False)
    monkeypatch.delenv("PALIER_INSPECT", raising=False)
    assert diagnostics._terminal_inspect() is False

    monkeypatch.setenv("_PALIER_LOCAL_TERMINAL", "1")
    monkeypatch.setattr(sys, "stderr", SimpleNamespace(isatty=lambda: False))
    assert diagnostics._terminal_inspect() is False

    monkeypatch.setattr(sys, "stderr", SimpleNamespace(isatty=lambda: True))
    assert diagnostics._terminal_inspect() is True


def test_spool_release_decrements_used_on_cleanup_error():
    spool = Spool()
    spool.used = 5

    class BrokenDir:
        def cleanup(self) -> None:
            raise PermissionError("busy")

    with pytest.raises(PermissionError):
        spool._release(BrokenDir(), 5)  # type: ignore[arg-type]
    assert spool.used == 0


def test_new_knobs_validation(monkeypatch):
    monkeypatch.setenv("PALIER_MAX_PG_SNAPSHOTS", "32")
    assert knobs.env_int("PALIER_MAX_PG_SNAPSHOTS", default=16, minimum=1, maximum=1024) == 32
    monkeypatch.setenv("PALIER_MAX_PG_SNAPSHOTS", "0")
    with pytest.raises(ValueError):
        knobs.env_int("PALIER_MAX_PG_SNAPSHOTS", default=16, minimum=1, maximum=1024)
    assert {
        "PALIER_JWT_LEEWAY_S",
        "PALIER_MAX_PG_SNAPSHOTS",
        "PALIER_MAX_REMOTE_EXPORTS",
        "PALIER_MAX_REMOTE_PAGES",
        "PALIER_MAX_SESSIONS_PER_IP",
        "PALIER_MAX_TABLE_BYTES",
    } <= knobs.KNOWN_ENV_VARS


def test_live_server_deflate_xlsx_safe_formulas_and_native_excel_types(tmp_path):
    from test_server_boundaries import SERVER, _app
    from test_server_protocol import _settled
    from websockets.sync.client import connect

    if not SERVER.is_file():
        pytest.skip("build palier-server first")
    openpyxl = pytest.importorskip("openpyxl")

    source = """
        import datetime as dt
        from decimal import Decimal
        import palier as p
        import pyarrow as pa

        n = 500
        p.table(pa.table({
            "formula": pa.array(["=1+1", "+cmd", "-2+3", "@SUM(A1)", "safe"] * (n // 5), type=pa.string()),
            "date_modern": pa.array([dt.date(2026, 5, 14)] * n, type=pa.date32()),
            "date_old": pa.array([dt.date(1850, 6, 15)] * n, type=pa.date32()),
            "dec_small": pa.array([Decimal("12.50")] * n, type=pa.decimal128(10, 2)),
            "dec_wide": pa.array([Decimal("9007199254740993.07")] * n, type=pa.decimal128(38, 2)),
        }), key="t")
    """
    with _app(tmp_path, source) as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid = json.loads(ws.recv(timeout=10))["sid"]
        ref = _settled(ws)["k:t"]["props"]["ref"]

        # 1. Default XLSX is DEFLATE-compressed and valid.
        with urllib.request.urlopen(f"{url}/table/{sid}/{ref}/export?format=xlsx", timeout=10) as resp:
            xlsx_default = resp.read()
        with zipfile.ZipFile(io.BytesIO(xlsx_default)) as zf:
            assert zf.testzip() is None
            info = zf.getinfo("xl/worksheets/sheet1.xml")
            assert info.compress_type == zipfile.ZIP_DEFLATED
            assert info.compress_size < info.file_size / 4

        # 2. excel_types=native writes native Excel dates & bounded decimals.
        with urllib.request.urlopen(
            f"{url}/table/{sid}/{ref}/export?format=xlsx&excel_types=native", timeout=10
        ) as resp:
            xlsx_native = resp.read()
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_native))
        ws_xl = wb.active
        assert ws_xl["B2"].value == dt.datetime(2026, 5, 14, 0, 0)
        assert ws_xl["C2"].value == "1850-06-15"
        assert ws_xl["D2"].value == pytest.approx(12.5)
        assert ws_xl["E2"].value == "9007199254740993.07"

        # 3. CSV safe_formulas=1 prefixes formula triggers with apostrophe.
        with urllib.request.urlopen(
            f"{url}/table/{sid}/{ref}/export?format=csv&safe_formulas=1", timeout=10
        ) as resp:
            rows = list(csv.reader(io.StringIO(resp.read().decode("utf-8-sig"))))
        assert rows[1][0] == "'=1+1"
        assert rows[2][0] == "'+cmd"
        assert rows[3][0] == "'-2+3"
        assert rows[4][0] == "'@SUM(A1)"
        assert rows[5][0] == "safe"


def test_live_server_security_headers_gzip_health_exemption_and_secret_stripping(tmp_path):
    from test_server_boundaries import SERVER, _app
    from test_server_protocol import _settled
    from websockets.sync.client import connect

    if not SERVER.is_file():
        pytest.skip("build palier-server first")

    source = """
        import os
        import palier as p

        leaked = [k for k in ("PALIER_JWT_SECRET", "PALIER_PROXY_SECRET", "PALIER_METRICS_TOKEN", "PALIER_JWKS_FILE") if k in os.environ]
        p.text(",".join(leaked) if leaked else "CLEAN")
    """
    with _app(
        tmp_path,
        source,
        PALIER_PROXY_SECRET="test-secret-proxy-token-1234567890",
        PALIER_MAX_CONNECTIONS="2",
        PALIER_MAX_SESSIONS_PER_IP="2",
    ) as url:
        # 1. Security headers + gzip on /app.js
        req = urllib.request.Request(f"{url}/app.js", headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.headers.get("Referrer-Policy") == "same-origin"
            assert resp.headers.get("Cross-Origin-Resource-Policy") == "same-origin"
            assert "camera=()" in (resp.headers.get("Permissions-Policy") or "")
            assert resp.headers.get("Content-Encoding") == "gzip"
            raw = gzip.decompress(resp.read())
            assert b"function" in raw

        # 2. Secrets stripped from Python worker AND /health + /ready stay 200 when max_connections saturated!
        with connect(url.replace("http:", "ws:") + "/ws") as ws1, connect(url.replace("http:", "ws:") + "/ws") as ws2:
            snap = _settled(ws1)
            text_bodies = [el["props"]["body"] for el in snap.values() if el.get("kind") == "text"]
            assert text_bodies == ["CLEAN"]
            _settled(ws2)

            # All 2 connection permits are held by ws1 + ws2; /health and /ready MUST still answer 200!
            with urllib.request.urlopen(f"{url}/health", timeout=5) as h:
                assert h.status == 200
            with urllib.request.urlopen(f"{url}/ready", timeout=5) as r:
                assert r.status == 200

            # A 3rd WebSocket is rejected (max_connections=2 / max_sessions_per_ip=2).
            from websockets.exceptions import InvalidStatus

            with pytest.raises((InvalidStatus, TimeoutError, OSError)), connect(
                url.replace("http:", "ws:") + "/ws", open_timeout=3
            ):
                pass
