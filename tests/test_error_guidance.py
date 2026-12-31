"""Actionable author-facing error messages across controls, layout, export and CLI."""

from __future__ import annotations

import os
import socket
import subprocess
import sys

import pytest
from palier.cli import main
from test_server_boundaries import SERVER


@pytest.mark.parametrize(
    ("code", "expected_parts"),
    [
        (
            'p.slider("Qty", 0, 10, value=99)',
            ("ValueError:", "slider('Qty')", "99", "out of range", "[0, 10]"),
        ),
        (
            'p.number("Cap", 50, max=10)',
            ("ValueError:", "number('Cap')", "50", "out of range", "<= 10"),
        ),
        (
            'p.slider("Bad", 10, 0)',
            ("ValueError:", "slider('Bad')", "min (10)", "<= max (0)"),
        ),
        (
            'p.slider("Step", 0, 10, value=3, step=2)',
            ("ValueError:", "slider('Step')", "3", "min=0", "step=2"),
        ),
        (
            'from decimal import Decimal\np.number("Price", Decimal("5"))',
            ("ValueError:", "number('Price')", "not a number", "Decimal", "Python int or float"),
        ),
        (
            'p.scatter(p.data([{"x": 1, "y": 2}]), x="x", y="y", size=0)',
            ("PalierError:", "p.scatter() size", "positive finite number"),
        ),
        (
            'p.scatter(p.data([{"x": 1, "y": 2, "tag": "ABC"}]), x="x", y="y", size="tag")',
            ("PalierError:", "p.scatter()", 'size column "tag"', "numeric"),
        ),
        (
            'p.select("Mix", [1, "1"])',
            ("PalierError:", "select('Mix')", "'1'", "int", "str"),
        ),
        (
            'p.tabs(["A", "B"], default="Z")',
            ("ValueError:", "Unknown default tab", "'Z'", "'A'", "'B'"),
        ),
        (
            'p.navigation({"Home": lambda: None, "Detail": lambda: None}, default="Z")',
            ("ValueError:", "Unknown default page", "'Z'", "'Home'", "'Detail'"),
        ),
        (
            "with p.sidebar():\n    p.text('x')",
            ("TypeError:", "p.sidebar", "with p.sidebar:"),
        ),
    ],
)
def test_control_and_layout_errors_name_component_value_and_remedy_while_hiding_from_visitor(
    mount, error_detail, code, expected_parts
):
    _, ops = mount("import palier as p\n" + code + "\n")
    err = next(op for op in ops if op.get("kind") == "error")
    detail = error_detail(err)
    for part in expected_parts:
        assert part in detail, detail
    assert "format_func" not in detail
    assert "is not in list" not in detail
    # D1 privacy: browser visitors only receive the fixed neutral text and reference.
    assert "This content could not be loaded." in err["props"]["body"]
    assert "Reference: E-" in err["props"]["body"]
    for leak in ("out of range", "with p.sidebar:", "Unknown default", "Option labels"):
        assert leak not in err["props"]["body"]


def test_export_param_invalid_page_and_unknown_control_report_choices(tmp_path, capsys):
    script = tmp_path / "app.py"
    script.write_text(
        "import palier as p\n"
        'p.slider("N", 0, 10, key="n")\n'
        'p.navigation({"Home": lambda: p.text("home"), "Detail": lambda: p.text("detail")})\n',
        encoding="utf-8",
    )
    out = tmp_path / "out.html"

    with pytest.raises(SystemExit) as bad_page:
        main(["export", "html", str(script), "--param", "page=Nope", "-o", str(out)])
    assert bad_page.value.code == 2
    err_page = capsys.readouterr().err
    assert "unknown page 'Nope'" in err_page and "'Home'" in err_page and "'Detail'" in err_page
    assert "is not in list" not in err_page
    assert not out.exists()

    with pytest.raises(SystemExit) as bad_key:
        main(["export", "html", str(script), "--param", "missing=1", "-o", str(out)])
    assert bad_key.value.code == 2
    err_key = capsys.readouterr().err
    assert "Unknown control for --param: 'missing'" in err_key and "'page'" in err_key and "'n'" in err_key


def test_init_repeated_explains_refusal_and_keeps_exit_code_and_existing_file(tmp_path, capsys):
    target = tmp_path / "demo"
    with pytest.raises(SystemExit) as first:
        main(["init", str(target)])
    assert first.value.code == 0
    capsys.readouterr()

    app_py = target / "app.py"
    app_py.write_text("# kept\n", encoding="utf-8")

    with pytest.raises(SystemExit) as second:
        main(["init", str(target)])
    assert second.value.code == 2
    err = capsys.readouterr().err
    assert "already exists" in err and "palier run" in err and str(app_py) in err
    assert "[Errno 17]" not in err and "usage:" not in err
    assert app_py.read_text(encoding="utf-8") == "# kept\n"


@pytest.mark.skipif(not SERVER.is_file(), reason="build palier-server first")
def test_cli_run_busy_port_reports_port_and_remedy(tmp_path):
    script = tmp_path / "app.py"
    script.write_text("import palier as p\np.text('hi')\n", encoding="utf-8")
    env = os.environ.copy()
    env["PALIER_SERVER"] = str(SERVER)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        busy_port = holder.getsockname()[1]
        proc = subprocess.run(
            [sys.executable, "-m", "palier.cli", "run", "--host", "127.0.0.1", "--port", str(busy_port), str(script)],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
        )
    assert proc.returncode == 1
    assert f"port {busy_port} on 127.0.0.1 is already in use" in proc.stderr
    assert "--port" in proc.stderr
    assert proc.stderr.count("AddrInUse") == 1
    assert "Error: Os {" not in proc.stderr
