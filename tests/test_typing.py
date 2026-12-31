"""PEP 561 typing contract: py.typed marker, internal cleanliness, and suspended menu encoding."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import venv
from pathlib import Path
from types import SimpleNamespace

import palier as p
import pytest

ROOT = Path(__file__).resolve().parents[1]


def _mypy(args: list[str], cwd: Path, cache: Path) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "MYPYPATH")}
    return subprocess.run(
        [sys.executable, "-m", "mypy", "--no-incremental", f"--cache-dir={cache}", *args],
        cwd=cwd, env=env, capture_output=True, text=True, check=False,
    )


def test_py_typed_marker_exports_and_internal_mypy(tmp_path: Path):
    pytest.importorskip("mypy")
    assert (ROOT / "python/palier/py.typed").is_file() and {"Derived", "State"} <= set(p.__all__)
    res = _mypy(["--ignore-missing-imports", str(ROOT / "python/palier")], ROOT, tmp_path / "c")
    assert res.returncode == 0, res.stdout + res.stderr


def test_installed_package_typing_contract_positive_and_negative(tmp_path: Path):
    pytest.importorskip("mypy")
    venv.EnvBuilder(with_pip=False).create(tmp_path / "bare")
    py = tmp_path / "bare" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    site = Path(subprocess.check_output([str(py), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True).strip())
    shutil.copytree(ROOT / "python/palier", site / "palier", ignore=shutil.ignore_patterns("__pycache__"))
    (cfg := tmp_path / "mypy.ini").write_text("[mypy]\n", encoding="utf-8")
    (valid := tmp_path / "valid.py").write_text(
        "from collections.abc import AsyncIterator\n"
        "from typing import Any, assert_type\n"
        "import palier as p\n"
        "from palier.dataset import Dataset, Selection\n"
        "from palier.reactive import Derived, State\n"
        "from palier.ui.data import Chart\n"
        "from palier.ui.inputs import select\n"
        "from palier.ui.warehouse import Warehouse\n"
        "n = p.state(1)\n"
        "assert_type(n, State[int])\n"
        "r = p.select('R', ['a', 'b'])\n"
        "assert_type(r, State[str])\n"
        "m = p.select('M', ['a', 'b'], multiple=True, empty='none')\n"
        "assert_type(m, State[Selection[str]])\n"
        "def dyn_select(many: bool) -> None:\n"
        "    assert_type(p.select('Dyn', ['a', 'b'], multiple=many), State[str] | State[Selection[str]])\n"
        "d = p.derived(lambda: n() + 1)\n"
        "assert_type(d, Derived[int])\n"
        "p.metric('X', d, format='EUR')\n"
        "rows = p.data([{'city': 'Lyon', 'month': 'm1', 'amount': 10, 'target': 12}])\n"
        "assert_type(rows, Dataset)\n"
        "orders = p.data(p.sql.duckdb('orders', database='shop.duckdb'), ttl='1m')\n"
        "assert_type(orders, Warehouse)\n"
        "orders.refresh()\n"
        "assert_type(p.data('named'), Dataset | Warehouse)\n"
        "p.select('City', rows.distinct('city'))\n"
        "raw = rows.distinct('city')\n"
        "cities: list[Any] = raw.peek() if isinstance(raw, p.Derived) else raw\n"
        "assert_type(cities, list[Any])\n"
        "assert_type(p.bar(rows, x='city', y='amount', select='city'), Chart)\n"
        "assert_type(p.line(rows, x='month', y='amount', select='month'), Chart)\n"
        "assert_type(p.area(rows, x='month', y='amount', select='month'), Chart)\n"
        "band = p.histogram(rows, x='amount', bins=2, select='amount')\n"
        "assert_type(band, Chart)\n"
        "point = p.scatter(band.filtered, x='amount', y='target', select='city')\n"
        "assert_type(point, Chart)\n"
        "p.table(point.filtered)\n"
        "assert_type(p.waterfall(rows, x='city', y='amount', select='city'), Chart)\n"
        "assert_type(p.bullet(rows, x='city', y='amount', target='target', select='city'), Chart)\n"
        "assert_type(p.heatmap(rows, x='city', y='month', value='amount', select=('city', 'month')), Chart)\n"
        "assert_type(p.area(rows, x='month', y='amount'), None)\n"
        "assert_type(p.scatter(rows, x='amount', y='target'), None)\n"
        "opt_ref: p.Derived[str | None] = p.derived(lambda: 'm1' if r() == 'a' else None)\n"
        "p.line(rows, x='month', y='amount', color='city', reference=opt_ref, title=opt_ref, y_ref=p.slider('Y', 0, 20, 10))\n"
        "@p.query\n"
        "async def q_bare() -> int:\n"
        "    return 1\n"
        "@p.query(inputs={'r': r}, scope='user', ttl='5m')\n"
        "async def q_async(r: str) -> list[int]:\n"
        "    return [1]\n"
        "@p.query(inputs={'r': r})\n"
        "def q_sync(r: str) -> str:\n"
        "    return r\n"
        "@p.stream(inputs={'r': r})\n"
        "async def q_stream(r: str) -> AsyncIterator[str]:\n"
        "    yield r\n"
        "assert_type(q_bare, p.Query[int])\n"
        "assert_type(q_async, p.Query[list[int]])\n"
        "assert_type(q_sync, p.Query[str])\n"
        "assert_type(q_stream, p.Query[str])\n"
        "assert_type(q_async.data(), list[int])\n"
        "_r = (select,)\n",
        encoding="utf-8",
    )
    invalid_cases = [
        ("n.set('x')", "[arg-type]"),
        ("bad_state: p.State[str] = n", "[assignment]"),
        ("p.metric('X', 1, formatt='EUR')", "[call-arg]"),
        ("p.select('R', ['a', 'b'], empty='none')", "[call-overload]"),
        ("p.histogram(rows, x='amount').filtered", "[attr-defined]"),
        ("p.heatmap(rows, x='city', y='month', value='amount', select='city')", "[call-overload]"),
        ("p.scatter(rows, x='amount', y='target', bind=sel)", "[call-overload]"),
        ("rows.refresh()", "[attr-defined]"),
        ("p.data([{'a': 1}], ttl='1m')", "[call-overload]"),
        ("p.line(rows, x='month', y='amount', reference=p.derived(lambda: 123))", "[arg-type]"),
        ("p.line(rows, x='month', y='amount', y_ref=p.state('bad'))", "[arg-type]"),
        ("bad_q: str = total.data()", "[assignment]"),
        ("total.data().nope()", "[attr-defined]"),
    ]
    preamble = [
        "import palier as p",
        "n = p.state(1)",
        "rows = p.data([{'city': 'Lyon', 'month': 'm1', 'amount': 10, 'target': 12}])",
        "sel: p.State[p.Selection[str]] = p.state(p.Selection())",
        "@p.query(scope='user')",
        "async def total() -> int:",
        "    return 1",
    ]
    (invalid := tmp_path / "invalid.py").write_text(
        "\n".join([*preamble, *(code for code, _ in invalid_cases)]) + "\n", encoding="utf-8",
    )
    common = [f"--python-executable={py}", f"--config-file={cfg}", "--no-implicit-reexport"]
    ok = _mypy([*common, str(valid)], tmp_path, tmp_path / "c1")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    bad = _mypy([*common, str(invalid)], tmp_path, tmp_path / "c2")
    assert bad.returncode != 0 and "import-untyped" not in bad.stdout
    for offset, (_, code) in enumerate(invalid_cases, start=len(preamble) + 1):
        assert any(f"invalid.py:{offset}:" in line and code in line for line in bad.stdout.splitlines()), (
            f"Missing {code} on line {offset}:\n{bad.stdout}"
        )


def test_suspended_live_select_url_and_checkpoint_keep_cached_value(mount, monkeypatch):
    pulls = SimpleNamespace(n=0)
    monkeypatch.setitem(sys.modules, "_k1_pulls", pulls)
    app, _ = mount(
        'import palier as p, _k1_pulls as pulls\nregion = p.select("R", ["N", "S"], key="region")\n'
        'def p1(): p.text("One")\n'
        'def p2():\n    def opts(): pulls.n += 1; return ["A"] if region() == "N" else ["B"]\n'
        '    p.select("City", opts, key="city", url="city")\n'
        'p.navigation({"One": p1, "Two": p2}, keep_alive=True, key="page")\n'
    )
    for payload in ({"k:page": 1}, {"k:page": 0}, {"k:region": "S"}):
        app.settle()
        app.update(app.prepare(payload))
    app.settle()
    assert pulls.n == 1 and app.screen.urls.params()["city"] == ["A"] and isinstance(app.checkpoint(), dict) and pulls.n == 1
