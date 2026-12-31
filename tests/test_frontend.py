"""The web client: every asset is served by the binary, and the page arranges itself as documented."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import urllib.request
from pathlib import Path

import pytest
from test_server_e2e import live_server  # noqa: F401  (fixture)

WEB = Path(__file__).resolve().parents[1] / "server" / "web"


def _get(port: int, path: str):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}") as response:
        return response.headers, response.read()


def test_every_asset_the_page_asks_for_is_served(live_server):  # noqa: F811
    headers, page = _get(live_server, "/")
    policy = headers["Content-Security-Policy"]
    assert "font-src 'self'" in policy and "script-src 'self';" in policy

    wanted = set(re.findall(r'(?:src|href)="(/[^"]+)"', page.decode("utf-8")))
    wanted |= set(re.findall(r'url\("(/[^"]+)"\)', (WEB / "style.css").read_text(encoding="utf-8")))
    wanted |= {
        f"/{name}"
        for js in WEB.glob("*.js")
        for name in re.findall(r'from "\./([^"]+)"', js.read_text(encoding="utf-8"))
    }
    assert {"/theme.js", "/layout.js", "/fonts/geist.woff2"} <= wanted

    for path in sorted(wanted):
        headers, body = _get(live_server, path)
        assert body == (WEB / path.lstrip("/")).read_bytes(), f"{path}: the binary is older than the source"
        if path.endswith(".woff2"):
            assert headers["Content-Type"] == "font/woff2"
            assert headers["X-Content-Type-Options"] == "nosniff"


def _layout(expression: str):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = f'import * as layout from "{(WEB / "layout.js").as_uri()}"; console.log(JSON.stringify({expression}));'
    done = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=20, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize(
    ("kinds", "previous", "settled", "expected"),
    [
        (["title", "multiselect", "selectbox", "slider", "number_input"], "bar", False, "bar"),
        (["selectbox"] * 5, "bar", False, "side"),
        (["title", "card", "selectbox"], "bar", False, "side"),
        (["selectbox"] * 5, "bar", True, "bar"),  # a control that appears does not move the page
        (["selectbox"], "side", True, "side"),
        (["chart"], "bar", True, "side"),
    ],
)
def test_sidebar_is_a_bar_only_for_a_few_simple_controls(kinds, previous, settled, expected):
    assert _layout(f"layout.sidebarMode({json.dumps(kinds)}, {json.dumps(previous)}, {json.dumps(settled)})") == expected



@pytest.mark.parametrize(
    ("value", "direction", "field", "expected"),
    [
        (9, 1, {"step": 3, "min": 0, "max": 10}, 10),
        (0, -1, {"step": 1, "min": 0}, 0),
        (0.1, 1, {"step": 0.2}, 0.3),
        (1735000000000, 1, {"step": 1}, 1735000000001),
        (5, 1, {"step": None, "min": None, "max": None}, 6),
    ],
)
def test_number_steps_stay_exact_and_within_bounds(value, direction, field, expected):
    assert _layout(f"layout.stepped({value}, {direction}, {json.dumps(field)})") == expected


@pytest.mark.parametrize(
    ("dates", "expected"),
    [
        (["2026-01-01", "2026-02-01"], "month"),
        (["2026-01-01T00:00:00", "2026-02-01T00:00:00"], "month"),
        (["2026-01-01", "2026-01-08"], "day"),
        (["2026-01-01"], "day"),
        (["2026-01-01", None], "day"),
        (["2026-03-01T10:00:00", "2026-03-01T10:01:00"], "moment"),
        ([], "day"),
    ],
)
def test_dates_are_named_by_what_they_stand_for(dates, expected):
    assert _layout(f"layout.dateGrain({json.dumps(dates)})") == expected


def test_utf8_sources_and_exports_succeed_under_cp1252_and_crlf(monkeypatch, tmp_path):
    """Test helpers and source scans must specify UTF-8 explicitly rather than relying on locale."""
    import ast

    from palier.export import export_script_to_html

    root = Path(__file__).resolve().parents[1]
    examples = root / "examples" / "reactive"

    # Guard the Windows-affected test modules and Studio checks against implicit-encoding text IO.
    guarded = (
        "tests/test_billing_comparison.py",
        "tests/test_frontend.py",
        "tests/test_reactive_export.py",
        "tests/test_revenue_analysis.py",
        "tests/test_studio.py",
        "tools/studio/checks.py",
    )
    missing: list[str] = []
    for rel in guarded:
        tree = ast.parse((root / rel).read_text(encoding="utf-8"))
        for stmt in tree.body:
            if (
                rel == "tests/test_frontend.py"
                and isinstance(stmt, ast.FunctionDef)
                and stmt.name == "test_utf8_sources_and_exports_succeed_under_cp1252_and_crlf"
            ):
                continue
            for node in ast.walk(stmt):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr == "read_text":
                        enc_kw = next((kw.value for kw in node.keywords if kw.arg == "encoding"), None)
                        has_enc = len(node.args) >= 1 or (
                            enc_kw is not None and not (isinstance(enc_kw, ast.Constant) and enc_kw.value is None)
                        )
                        if not has_enc:
                            missing.append(f"{rel}:{node.lineno}:read_text")
                    elif node.func.attr == "write_text":
                        enc_kw = next((kw.value for kw in node.keywords if kw.arg == "encoding"), None)
                        has_enc = len(node.args) >= 2 or (
                            enc_kw is not None and not (isinstance(enc_kw, ast.Constant) and enc_kw.value is None)
                        )
                        if not has_enc:
                            missing.append(f"{rel}:{node.lineno}:write_text")
    assert not missing, f"Implicit locale encoding in: {missing}"

    # Materialize CRLF copies of the UTF-8 assets and example scripts that fail under cp1252.
    crlf_dir = tmp_path / "crlf"
    crlf_dir.mkdir()
    for src in (
        WEB / "dom.js",
        WEB / "native.js",
        WEB / "widgets.js",
        WEB / "style.css",
        examples / "billing_comparison.py",
        examples / "revenue_investigation.py",
        examples / "retail.py",
    ):
        raw = src.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        (crlf_dir / src.name).write_bytes(raw)
    (crlf_dir / "retail.csv").write_bytes((examples / "retail.csv").read_bytes())

    orig_read = Path.read_text
    orig_write = Path.write_text

    def cp1252_read(self, encoding=None, errors=None, **kw):
        return orig_read(self, encoding=encoding if encoding else "cp1252", errors=errors, **kw)

    def cp1252_write(self, data, encoding=None, errors=None, newline=None):
        return orig_write(self, data, encoding=encoding if encoding else "cp1252", errors=errors, newline=newline)

    monkeypatch.setattr(Path, "read_text", cp1252_read)
    monkeypatch.setattr(Path, "write_text", cp1252_write)

    # Opposite witness: implicit cp1252 decoding breaks these exact CRLF files.
    with pytest.raises(UnicodeDecodeError):
        (crlf_dir / "dom.js").read_text()
    with pytest.raises(UnicodeDecodeError):
        (crlf_dir / "revenue_investigation.py").read_text()
    assert "×" not in (crlf_dir / "billing_comparison.py").read_text()

    # Portable explicit UTF-8 reads decode every CRLF asset and preserve non-ASCII symbols.
    imports = {
        name
        for js in crlf_dir.glob("*.js")
        for name in re.findall(r'from "\./([^"]+)"', js.read_text(encoding="utf-8"))
    }
    assert "dom.js" in imports
    assert "×" in (crlf_dir / "billing_comparison.py").read_text(encoding="utf-8")
    assert "revenue_analysis" in (crlf_dir / "revenue_investigation.py").read_text(encoding="utf-8")

    # Product export on a CRLF script succeeds under cp1252 default without PYTHONUTF8=1.
    pytest.importorskip("polars")
    out = crlf_dir / "retail.html"
    meta = export_script_to_html(crlf_dir / "retail.py", out, strict=True)
    assert meta["charts"] == 2 and not meta["warnings"]
    with pytest.raises(UnicodeDecodeError):
        out.read_text()
    assert "94,943.00 €" in out.read_text(encoding="utf-8")
