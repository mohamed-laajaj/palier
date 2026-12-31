"""Check declared dependency floors, wheel availability, and profile smoke tests."""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROFILES_DIR = ROOT / "tools" / "native" / "profiles"
WHEEL_PLATFORMS = (
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
    "aarch64-apple-darwin",
    "x86_64-pc-windows-msvc",
)
BASE_PYTHON_VERSIONS = ("3.11", "3.12", "3.13", "3.14", "3.15")
_REQ_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*(?:\[[A-Za-z0-9._,-]+\])?)\s*(>=|==)\s*([0-9][0-9A-Za-z._-]*)\s*$")
_UPPER_CAP_RE = re.compile(r"(<=|<|~=|==|===)")


class ContractError(RuntimeError):
    """Raised when dependency metadata, PEP 723 floor, or profile pins diverge."""


def _norm_version(ver: str) -> tuple[int, ...]:
    parts = [int(p) for p in ver.split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def _parse_req(spec: str, expected_op: str) -> tuple[str, str]:
    match = _REQ_RE.match(spec)
    if not match or match.group(2) != expected_op:
        raise ContractError(f"Expected single '{expected_op}' requirement, got {spec!r}.")
    return match.group(1).lower(), match.group(3)


def _load_profile(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise ContractError(f"Missing profile file: {path}")
    pins: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, ver = _parse_req(line, "==")
        if name in pins:
            raise ContractError(f"Duplicate pin for {name!r} in {path.name}.")
        pins[name] = ver
    return pins


def check_contract(root: Path = ROOT) -> dict[str, str | int]:
    """Verify pyproject.toml, palier.pep723, and tools/native/profiles/*.txt stay aligned."""
    cfg = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    project = cfg["project"]
    deps = list(project["dependencies"])
    if len(deps) != 1:
        raise ContractError(f"Base install must declare only pyarrow, got {deps!r}.")
    base_name, base_ver = _parse_req(deps[0], ">=")
    if base_name != "pyarrow":
        raise ContractError(f"Base dependency must be pyarrow, got {deps[0]!r}.")

    pep_path = root / "python" / "palier" / "pep723.py"
    # The contract check runs before installing the package or its dependencies.
    tree = ast.parse(pep_path.read_text(encoding="utf-8"))
    min_spec = next((
        node.value.value for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "MIN_PYARROW_SPEC" and isinstance(node.value, ast.Constant)
    ), None)
    if deps[0] != min_spec:
        raise ContractError(
            f"PEP 723 floor {min_spec!r} diverges from pyproject.toml {deps[0]!r}."
        )
    declared_floors: dict[str, str] = {base_name: base_ver}
    bqstorage_floor: str | None = None
    for extra, specs in project.get("optional-dependencies", {}).items():
        for spec in specs:
            if _UPPER_CAP_RE.search(spec):
                raise ContractError(f"Defensive upper cap or exact pin forbidden in extra {extra!r}: {spec!r}.")
            name, ver = _parse_req(spec, ">=")
            if name == "google-cloud-bigquery[bqstorage]":
                bqstorage_floor = ver
                continue
            if name in declared_floors and _norm_version(declared_floors[name]) != _norm_version(ver):
                raise ContractError(
                    f"Conflicting floor for {name!r}: {declared_floors[name]!r} vs {ver!r} (extra {extra!r})."
                )
            declared_floors[name] = ver

    profiles_dir = root / "tools" / "native" / "profiles"
    floor_pins = _load_profile(profiles_dir / "floor.txt")
    if set(floor_pins) != set(declared_floors):
        raise ContractError(
            f"floor.txt packages {sorted(floor_pins)} != declared {sorted(declared_floors)}."
        )
    for name, floor_ver in declared_floors.items():
        if _norm_version(floor_pins[name]) != _norm_version(floor_ver):
            raise ContractError(
                f"floor.txt pins {name}=={floor_pins[name]}, expected declared floor {floor_ver}."
            )

    bqs_pins = _load_profile(profiles_dir / "bigquery-storage-floor.txt")
    if bqstorage_floor is None:
        raise ContractError("Missing bigquery-storage floor.")
    expected = {name: declared_floors[name] for name in ("pyarrow", "polars", "pytest", "websockets")}
    expected["google-cloud-bigquery[bqstorage]"] = bqstorage_floor
    if set(bqs_pins) != set(expected) or any(
        _norm_version(bqs_pins[name]) != _norm_version(version) for name, version in expected.items()
    ):
        raise ContractError("bigquery-storage-floor.txt does not match pyproject.toml bigquery-storage floor.")

    return {
        "pyarrow_floor": deps[0],
        "floor_packages": len(floor_pins),
        "bigquery_storage_floor": bqstorage_floor,
    }


def check_wheels(root: Path = ROOT) -> None:
    """Verify binary wheel availability for the base floor (3.11-3.15) and floor.txt (3.11) via uv."""
    info = check_contract(root)
    base_pin = str(info["pyarrow_floor"]).replace(">=", "==")
    for pyv in BASE_PYTHON_VERSIONS:
        for plat in WHEEL_PLATFORMS:
            proc = subprocess.run(
                ["uv", "pip", "compile", "-", "--only-binary=:all:", "--python-version", pyv,
                 "--python-platform", plat, "--quiet"],
                input=f"{base_pin}\n", text=True, capture_output=True, check=False,
            )
            if proc.returncode != 0:
                raise ContractError(f"No binary wheel for {base_pin} on Python {pyv} / {plat}: {proc.stderr.strip()}")
    floor_text = (root / "tools" / "native" / "profiles" / "floor.txt").read_text(encoding="utf-8")
    for plat in WHEEL_PLATFORMS:
        proc = subprocess.run(
            ["uv", "pip", "compile", "-", "--only-binary=:all:", "--python-version", "3.11",
             "--python-platform", plat, "--quiet"],
            input=floor_text, text=True, capture_output=True, check=False,
        )
        if proc.returncode != 0:
            raise ContractError(f"No binary wheels for floor.txt on Python 3.11 / {plat}: {proc.stderr.strip()}")


def run_smoke(root: Path = ROOT) -> None:
    """Run lightweight functional smoke checks in the active Python environment."""
    import pyarrow as pa
    from palier.export import export_html

    batch = pa.record_batch({"v": [1, 2, 3]})
    assert batch.num_rows == 3
    with tempfile.TemporaryDirectory(prefix="palier-profile-") as td:
        script = Path(td) / "quote.py"
        html, stats = export_html(
            'import palier as p\np.page(title="Quote")\n'
            'q = p.slider("Q", 1, 10, 7, key="n")\n'
            'p.metric("Amount", p.derived(lambda: q() * 25), format="EUR")\n',
            str(script),
            strict=True,
        )
        assert "175.00\u00a0€" in html and not stats["warnings"]
    tests = [
        "tests/test_dependency_contract.py",
        "tests/test_chat_analytics.py::test_snapshot_is_a_copy_even_for_mutable_arrow_buffers_and_typed_arguments",
        "tests/test_chart_pushdown.py::test_intervals_match_python_at_and_around_every_edge",
        "tests/test_warehouse_results.py::test_real_bigquery_sdk_queries_by_job_id_and_rest_export_no_http",
        "tests/test_warehouse_results.py::test_duckdb_budget_and_actual_ipc_guard_do_not_rescan",
        "tests/test_warehouse_projection.py",
        "tests/test_reactive_export.py",
        "tests/test_runtime_corrections.py::test_division_does_not_round_each_decimal_or_divide_by_zero",
        "tests/test_null_decimal_contract.py",
        "tests/test_release.py",
    ]
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider", *tests], cwd=root, check=False)
    if proc.returncode != 0:
        raise ContractError(f"Profile smoke pytest failed with code {proc.returncode}.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-contract", action="store_true", help="Check metadata, PEP 723, and profile pins.")
    parser.add_argument("--check-wheels", action="store_true", help="Check binary wheel resolution via uv.")
    parser.add_argument("--smoke", action="store_true", help="Run targeted functional smoke tests.")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    if not (args.check_contract or args.check_wheels or args.smoke):
        args.check_contract = True
    try:
        if args.check_contract:
            info = check_contract(args.root)
            print(f"OK contract: {info['pyarrow_floor']} ({info['floor_packages']} floor packages)")
        if args.check_wheels:
            check_wheels(args.root)
            print(f"OK wheels: {len(BASE_PYTHON_VERSIONS)} Python versions x {len(WHEEL_PLATFORMS)} platforms + floor.txt")
        if args.smoke:
            run_smoke(args.root)
            print("OK smoke")
    except ContractError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
