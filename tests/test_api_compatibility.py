"""Verify 1.x public API compatibility against the checked-in 1.3.0 snapshot."""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import palier as p
from palier.dataset import Dataset
from palier.ui.warehouse import Warehouse

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_PATH = ROOT / "tests" / "api_snapshot_1.3.json"


def collect_live_api() -> dict[str, Any]:
    """Collect the public exports and structured parameter specs of all documented callables."""
    from palier import chat_adapters

    public = {name: getattr(p, name) for name in p.__all__}
    functions: dict[str, Callable[..., Any]] = {
        f"p.{name}": fn for name, fn in public.items() if inspect.isfunction(fn)
    }
    for name in ("duckdb", "postgres", "bigquery", "query"):
        functions[f"p.sql.{name}"] = getattr(p.sql, name)
    for name in (
        "where",
        "select",
        "distinct",
        "count_distinct",
        "median",
        "quantile",
        "with_columns",
        "sort",
        "limit",
        "group_by",
        "count",
        "sum",
        "mean",
        "min",
        "max",
        "aggregate",
        "to_arrow",
        "to_polars",
        "to_pandas",
    ):
        functions[f"d.{name}"] = getattr(Dataset, name)
    functions["sql_dataset.refresh"] = Warehouse.refresh
    for name in ("on_message", "block"):
        functions[f"bot.{name}"] = getattr(p.ChatView, name)
    for name in ("snapshot", "block", "status", "source", "propose"):
        functions[f"turn.{name}"] = getattr(p.ChatTurn, name)
    for name in chat_adapters.__all__:
        fn = getattr(chat_adapters, name)
        if inspect.isfunction(fn):
            functions[f"chat_adapters.{name}"] = fn

    parameters: dict[str, list[dict[str, Any]]] = {}
    for key in sorted(functions):
        sig = inspect.signature(functions[key])
        parameters[key] = [
            {
                "name": param.name,
                "kind": param.kind.name,
                "has_default": param.default is not inspect.Parameter.empty,
            }
            for param in sig.parameters.values()
        ]

    return {
        "version": p.__version__,
        "exports": sorted(public),
        "parameters": parameters,
    }


def check_signature_compatibility(
    callable_name: str,
    old_params: list[dict[str, Any]],
    new_params: list[dict[str, Any]],
) -> list[str]:
    """Return a list of backwards-incompatible parameter changes between old and new signatures."""
    errors: list[str] = []
    old_pos = [pr for pr in old_params if pr["kind"] in ("POSITIONAL_ONLY", "POSITIONAL_OR_KEYWORD")]
    new_pos = [pr for pr in new_params if pr["kind"] in ("POSITIONAL_ONLY", "POSITIONAL_OR_KEYWORD")]
    new_by_name = {pr["name"]: pr for pr in new_params}
    new_has_varargs = any(pr["kind"] == "VAR_POSITIONAL" for pr in new_params)
    new_has_varkw = any(pr["kind"] == "VAR_KEYWORD" for pr in new_params)

    # 1. Positional compatibility for every previously positional parameter.
    for idx, old_p in enumerate(old_pos):
        if idx < len(new_pos):
            candidate = new_pos[idx]
            if old_p["has_default"] and not candidate["has_default"]:
                errors.append(f"{callable_name}: positional parameter #{idx} ({old_p['name']}) lost its default")
        elif not new_has_varargs:
            errors.append(f"{callable_name}: positional parameter #{idx} ({old_p['name']}) removed")

    # 2. Keyword compatibility for every previously keyword-callable parameter.
    for old_p in old_params:
        if old_p["kind"] in ("POSITIONAL_OR_KEYWORD", "KEYWORD_ONLY"):
            match = new_by_name.get(old_p["name"])
            if match is None:
                if not new_has_varkw:
                    errors.append(f"{callable_name}: keyword parameter '{old_p['name']}' removed or renamed")
            else:
                if match["kind"] == "POSITIONAL_ONLY":
                    errors.append(f"{callable_name}: parameter '{old_p['name']}' became positional-only")
                if old_p["has_default"] and not match["has_default"]:
                    errors.append(f"{callable_name}: parameter '{old_p['name']}' lost its default")
        elif old_p["kind"] == "VAR_POSITIONAL" and not new_has_varargs:
            errors.append(f"{callable_name}: *args removed")
        elif old_p["kind"] == "VAR_KEYWORD" and not new_has_varkw:
            errors.append(f"{callable_name}: **kwargs removed")

    # 3. Any newly introduced parameter must be optional.
    old_names = {pr["name"] for pr in old_params}
    for idx, new_p in enumerate(new_params):
        if new_p["kind"] in ("VAR_POSITIONAL", "VAR_KEYWORD"):
            continue
        if new_p["name"] not in old_names and idx >= len(old_pos) and not new_p["has_default"]:
            errors.append(f"{callable_name}: new required parameter '{new_p['name']}' added without default")

    return errors


def test_public_exports_and_signatures_stay_compatible_with_1_3_0():
    snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    live = collect_live_api()

    old_exports = set(snapshot["exports"])
    live_exports = set(live["exports"])
    removed = sorted(old_exports - live_exports)
    added = sorted(live_exports - old_exports)
    assert not removed, f"Removed 1.x public exports: {removed}"
    assert not added, (
        f"New public export(s) added beyond the {len(old_exports)}-export 1.3.0 baseline: {added}. "
        "Verify the 4 questions in CONTRIBUTING.md, classify as Provisional or Stable in "
        "docs/COMPATIBILITY.md, and update tests/api_snapshot_1.3.json intentionally."
    )

    errors: list[str] = []
    for name, old_params in snapshot["parameters"].items():
        if name not in live["parameters"]:
            errors.append(f"{name}: callable removed from public API")
            continue
        errors.extend(check_signature_compatibility(name, old_params, live["parameters"][name]))
    assert not errors, "Incompatible 1.x API changes detected:\n" + "\n".join(errors)


def test_signature_checker_catches_breaking_changes_and_allows_optional_additions():
    baseline = [
        {"name": "compute", "kind": "POSITIONAL_OR_KEYWORD", "has_default": True},
    ]
    # Additive optional keyword parameter is compatible (e.g. adding equals=None).
    compatible = [
        {"name": "compute", "kind": "POSITIONAL_OR_KEYWORD", "has_default": True},
        {"name": "equals", "kind": "KEYWORD_ONLY", "has_default": True},
    ]
    assert check_signature_compatibility("p.derived", baseline, compatible) == []

    # Renaming compute -> fn breaks callers using p.derived(compute=...).
    renamed = [
        {"name": "fn", "kind": "POSITIONAL_OR_KEYWORD", "has_default": True},
    ]
    renamed_errors = check_signature_compatibility("p.derived", baseline, renamed)
    assert any("compute" in err and "renamed" in err for err in renamed_errors)

    # Dropping a default value breaks callers omitting the argument.
    required = [
        {"name": "compute", "kind": "POSITIONAL_OR_KEYWORD", "has_default": False},
    ]
    assert any("lost its default" in err for err in check_signature_compatibility("p.derived", baseline, required))

    # Adding a new required keyword parameter breaks existing callers.
    new_req = [
        {"name": "compute", "kind": "POSITIONAL_OR_KEYWORD", "has_default": True},
        {"name": "strict", "kind": "KEYWORD_ONLY", "has_default": False},
    ]
    assert any("strict" in err and "without default" in err for err in check_signature_compatibility("p.derived", baseline, new_req))
