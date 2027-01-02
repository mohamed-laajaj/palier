"""Verify the built-in `palier demo` command and its base-install standalone app."""

from __future__ import annotations

import builtins
import sys
from pathlib import Path

import palier as p
import pytest
from palier import cli
from palier.export import export_html

DEMO_PATH = Path(p.__file__).resolve().with_name("_demo.py")


def test_demo_script_exports_strictly_without_polars(monkeypatch):
    real_import = builtins.__import__

    def block_polars(name, *args, **kwargs):
        if name == "polars" or name.startswith("polars."):
            raise ModuleNotFoundError("polars blocked for base-install test")
        return real_import(name, *args, **kwargs)

    for mod in [m for m in sys.modules if m == "polars" or m.startswith("polars.")]:
        monkeypatch.delitem(sys.modules, mod, raising=False)
    monkeypatch.setattr(builtins, "__import__", block_polars)

    source = DEMO_PATH.read_text(encoding="utf-8")
    html, stats = export_html(source, str(DEMO_PATH), strict=True)
    assert stats["version"] == p.__version__
    assert stats["tables"] == 1
    assert stats["charts"] == 2
    assert "Net revenue" in html
    assert "Standing Desk" in html


def test_demo_script_reacts_to_region_and_discount_updates(mount):
    source = DEMO_PATH.read_text(encoding="utf-8")
    session, ops = mount(source)
    session.settle()
    assert not [op for op in ops if op.get("kind") == "error"], ops

    initial_metrics = [op["props"]["value"] for op in ops if op.get("kind") == "metric"]
    assert initial_metrics

    ops.clear()
    session.update(session.prepare({"k:region": "North", "k:discount": 10}))
    session.settle()
    updated_metrics = [op["props"]["value"] for op in ops if op.get("kind") == "metric"]
    assert updated_metrics and updated_metrics != initial_metrics


def test_cli_demo_delegates_to_run_with_bundled_script(monkeypatch):
    captured = {}

    def fake_run(ns):
        captured["script"] = ns.script
        captured["host"] = ns.host
        captured["port"] = ns.port
        captured["inspect"] = ns.inspect
        captured["no_uv"] = ns.no_uv
        return 0

    monkeypatch.setattr(cli, "run", fake_run)
    with pytest.raises(SystemExit) as result:
        cli.main(["demo", "--port", "8712", "--inspect"])
    assert result.value.code == 0
    assert captured == {
        "script": DEMO_PATH,
        "host": "127.0.0.1",
        "port": 8712,
        "inspect": True,
        "no_uv": True,
    }


def test_demo_script_runs_from_read_only_package_directory(tmp_path: Path):
    """Simulate a read-only site-packages wheel install: no writes next to _demo.py."""
    ro_dir = tmp_path / "site_pkg"
    ro_dir.mkdir()
    script = ro_dir / "_demo.py"
    script.write_bytes(DEMO_PATH.read_bytes())
    ro_dir.chmod(0o555)
    try:
        source = script.read_text(encoding="utf-8")
        html, stats = export_html(source, str(script), strict=True)
        assert stats["version"] == p.__version__
        assert stats["tables"] == 1 and stats["charts"] == 2
        assert "Standing Desk" in html
        assert list(ro_dir.iterdir()) == [script]
    finally:
        ro_dir.chmod(0o755)
