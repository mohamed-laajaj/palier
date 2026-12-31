"""Contract checks for declared dependency floors, PEP 723 pyarrow guard, and CI matrix."""

from __future__ import annotations

import argparse
import re
import shutil
import tomllib
from pathlib import Path

import pytest
from palier.pep723 import (
    MIN_PYARROW_SPEC,
    ScriptMetadata,
    build_uv_command,
    parse_pep723,
    uv_launcher,
)

from tools.native import check_profiles

ROOT = Path(__file__).resolve().parents[1]


def _copy_contract_files(dst: Path) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "pyproject.toml", dst / "pyproject.toml")
    module = Path("python/palier/pep723.py")
    (dst / module.parent).mkdir(parents=True)
    shutil.copyfile(ROOT / module, dst / module)
    shutil.copytree(ROOT / "tools" / "native" / "profiles", dst / "tools" / "native" / "profiles")
    return dst


def test_dependency_contract_passes_and_rejects_drift_or_caps(tmp_path):
    info = check_profiles.check_contract(ROOT)
    assert info["pyarrow_floor"] == MIN_PYARROW_SPEC == "pyarrow>=26.0.1"

    # Mutating pyproject.toml or floor.txt must immediately break the contract check.
    for case, target, old, new in [
        ("pyarrow_regression", "pyproject.toml", "pyarrow>=26.0.1", "pyarrow>=15"),
        ("pep723_drift", "python/palier/pep723.py", 'MIN_PYARROW_SPEC = "pyarrow>=26.0.1"', 'MIN_PYARROW_SPEC = "pyarrow>=15"'),
        ("extra_runtime_dep", "pyproject.toml", '["pyarrow>=26.0.1"]', '["pyarrow>=26.0.1", "polars>=1"]'),
        ("defensive_upper_cap", "pyproject.toml", '"polars>=1"', '"polars>=1,<3"'),
        ("floor_drift", "tools/native/profiles/floor.txt", "google-cloud-bigquery==3.35.0", "google-cloud-bigquery==3.0.0"),
        ("bqstorage_drift", "tools/native/profiles/bigquery-storage-floor.txt", "==3.47.0", "==3.35.0"),
        ("bqstorage_pytest", "tools/native/profiles/bigquery-storage-floor.txt", "pytest==9.0.3", "pytest==8.0.0"),
    ]:
        work = _copy_contract_files(tmp_path / case)
        file_path = work / target
        text = file_path.read_text(encoding="utf-8")
        assert old in text, case
        file_path.write_text(text.replace(old, new, 1), encoding="utf-8")
        with pytest.raises(check_profiles.ContractError):
            check_profiles.check_contract(work)


@pytest.mark.parametrize("spec", ["pyarrow", "pyarrow==15", 'pyarrow<16; python_version < "3"'])
def test_resolve_runtime_and_user_constraints_together(spec):
    cmd = build_uv_command(Path("app.py"), ScriptMetadata(dependencies=(spec,)), argparse.Namespace(),
                           uv_bin="uv", package_root="/repo/python")
    assert [cmd[i + 1] for i, flag in enumerate(cmd) if flag == "--with"] == [spec, MIN_PYARROW_SPEC]


@pytest.mark.parametrize("declaration", ["", "dependencies=[]", '"dependencies" = [\n#   "pyarrow==15",\n# ]'])
def test_inline_uv_settings_keep_one_resolver_and_the_original_pin(tmp_path, declaration):
    source = (
        "# /// script\n# # dependencies = []\n# " + declaration
        + "\n# [tool.uv]\n# offline = true\n# [tool.uv.sources]\n# demo = { path = './local' }\n# ///\n"
    )
    meta = parse_pep723(source)
    with uv_launcher(tmp_path / "demo.py", source, meta) as launcher:
        amended = parse_pep723(launcher.read_text(encoding="utf-8"))
        assert amended.dependencies == (MIN_PYARROW_SPEC, *meta.dependencies)
        assert amended.tool_uv == meta.tool_uv
        cmd = build_uv_command(tmp_path / "demo.py", meta, argparse.Namespace(),
                               uv_bin="uv", package_root="/repo/python", launcher=launcher)
        assert "--with" not in cmd  # overlays can silently shadow an incompatible script pin
    assert not launcher.exists()


def test_ci_compatibility_matrix_preserves_release_gate_and_guards():
    ci_text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "python tools/native/check_profiles.py --check-contract" in ci_text

    # Extract compatibility job and verify its guard, matrix, and non-interference with A2.
    lines = ci_text.splitlines()
    start = next(i for i, line in enumerate(lines) if line == "  compatibility:")
    end = next(
        (i for i in range(start + 1, len(lines)) if re.match(r"^  [A-Za-z0-9_-]+:\s*$", lines[i])),
        len(lines),
    )
    compat_block = "\n".join(lines[start:end])
    assert "release_check" not in compat_block
    assert "github.event_name" not in compat_block
    assert "id-token: write" not in compat_block
    assert "upload-artifact" not in compat_block
    assert "cargo " not in compat_block
    assert "profile: floor" in compat_block and "profile: current" in compat_block
    assert "check_profiles.py --check-wheels" in compat_block
    assert "check_profiles.py --smoke" in compat_block

    # Dependency docs exist in EN and FR and are packaged in the sdist.
    assert (ROOT / "docs" / "DEPENDENCIES.md").is_file()
    assert (ROOT / "docs" / "fr" / "DEPENDENCIES.md").is_file()
    sdist_inc = set(
        tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["hatch"]["build"]["targets"][
            "sdist"
        ]["include"]
    )
    assert {"/docs/DEPENDENCIES.md", "/docs/fr/"} <= sdist_inc
