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
    site = Path(subprocess.check_output([str(py), "-c", "import site; print(site.getsitepackages()[0])"], text=True).strip())
    shutil.copytree(ROOT / "python/palier", site / "palier", ignore=shutil.ignore_patterns("__pycache__"))
    (cfg := tmp_path / "mypy.ini").write_text("[mypy]\n", encoding="utf-8")
    (valid := tmp_path / "valid.py").write_text(
        "from typing import reveal_type\nimport palier as p\n"
        "from palier.dataset import Dataset, Selection\nfrom palier.reactive import Derived, State\n"
        "from palier.ui.inputs import select\n"
        "n: p.State[int] = p.state(1)\nr: p.State[str] = p.select('R', ['a', 'b'])\n"
        "m: p.State[p.Selection[str]] = p.select('M', ['a', 'b'], multiple=True, empty='none')\n"
        "d: p.Derived[int] = p.derived(lambda: n() + 1)\np.metric('X', d, format='EUR')\n"
        "p.select('D', p.data([{'r': 'a'}]).distinct('r'))\n_r = (Dataset, Selection, Derived, State, select)\n"
        "reveal_type(n)\nreveal_type(r)\nreveal_type(m)\nreveal_type(d)\n",
        encoding="utf-8",
    )
    (invalid := tmp_path / "invalid.py").write_text(
        "import palier as p\nn = p.state(1)\nn.set('x')\nbad: p.State[str] = n\n"
        "p.metric('X', 1, formatt='EUR')\np.select('R', ['a', 'b'], empty='none')\n",
        encoding="utf-8",
    )
    common = [f"--python-executable={py}", f"--config-file={cfg}", "--no-implicit-reexport"]
    ok = _mypy([*common, str(valid)], tmp_path, tmp_path / "c1")
    assert ok.returncode == 0 and all(t in ok.stdout for t in ("State[int]", "State[str]", "Selection[str]", "Derived[int]")), ok.stdout
    bad = _mypy([*common, str(invalid)], tmp_path, tmp_path / "c2")
    assert bad.returncode != 0 and "import-untyped" not in bad.stdout
    assert all(m in bad.stdout for m in ("[arg-type]", "[assignment]", "[call-arg]", "formatt", "[call-overload]")), bad.stdout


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
