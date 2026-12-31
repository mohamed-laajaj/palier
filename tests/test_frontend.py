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

    wanted = set(re.findall(r'(?:src|href)="(/[^"]+)"', page.decode()))
    wanted |= set(re.findall(r'url\("(/[^"]+)"\)', (WEB / "style.css").read_text()))
    wanted |= {f"/{name}" for js in WEB.glob("*.js") for name in re.findall(r'from "\./([^"]+)"', js.read_text())}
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
