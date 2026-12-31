"""HTML export must never overwrite its own source script, while allowing HTML refreshes."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from palier.cli import EXIT_OK, EXIT_USAGE, main
from palier.export import export_script_to_html

_SCRIPT_TEMPLATE = """\
from pathlib import Path
import palier as p

Path({marker!r}).write_text("mounted", encoding="utf-8")
n = p.slider("N", 1, 100, 4, key="n")
p.metric("Price", p.derived(lambda: n() * 25))
"""


def _write_probe(script: Path, marker: Path) -> str:
    source = _SCRIPT_TEMPLATE.format(marker=str(marker))
    script.write_text(source, encoding="utf-8")
    return source


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    with pytest.raises(SystemExit) as exited:
        main(argv)
    captured = capsys.readouterr()
    assert isinstance(exited.value.code, int)
    return exited.value.code, captured.out, captured.err


def _make_collision_target(tmp_path: Path, script: Path, kind: str) -> Path:
    if kind == "same_path":
        return script
    if kind == "dot_relative":
        return Path("./app.py")
    if kind == "existing_parent_alias":
        (tmp_path / "sub").mkdir()
        return Path("sub/../app.py")
    if kind == "missing_parent_alias":
        return Path("missing/../app.py")
    if kind == "case_alias":
        alias = tmp_path / "APP.PY"
        if not alias.exists() or not os.path.samefile(script, alias):
            pytest.skip("filesystem is case-sensitive")
        return Path("APP.PY")
    if kind == "symlink_to_script":
        link = tmp_path / "link.html"
        try:
            link.symlink_to(script)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")
        return link
    if kind == "chained_symlink":
        first = tmp_path / "first.html"
        second = tmp_path / "second.html"
        try:
            first.symlink_to(script.name)
            second.symlink_to(first.name)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")
        return second
    if kind == "dir_symlink":
        alias_dir = tmp_path / "dir_link"
        try:
            alias_dir.symlink_to(tmp_path, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"directory symlinks unavailable: {exc}")
        return alias_dir / script.name
    if kind == "hard_link":
        hard = tmp_path / "hard.html"
        try:
            os.link(script, hard)
        except OSError as exc:
            pytest.skip(f"hard links unavailable: {exc}")
        return hard
    if kind == "symlink_to_hard_link":
        hard = tmp_path / "hard.py"
        link = tmp_path / "sym_hard.html"
        try:
            os.link(script, hard)
            link.symlink_to(hard)
        except OSError as exc:
            pytest.skip(f"links unavailable: {exc}")
        return link
    if kind == "dangling_parent_symlink":
        link = tmp_path / "dangling_alias.html"
        try:
            link.symlink_to(Path("missing/../app.py"))
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")
        return link
    raise AssertionError(f"unknown collision kind: {kind}")


@pytest.mark.parametrize(
    "kind",
    [
        "same_path",
        "dot_relative",
        "existing_parent_alias",
        "missing_parent_alias",
        "case_alias",
        "symlink_to_script",
        "chained_symlink",
        "dir_symlink",
        "hard_link",
        "symlink_to_hard_link",
        "dangling_parent_symlink",
    ],
)
@pytest.mark.parametrize("extra_args", [[], ["--strict"], ["--strict", "--json"]])
def test_cli_refuses_source_collision_before_mount(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    extra_args: list[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "app.py"
    marker = tmp_path / "mounted.txt"
    original = _write_probe(script, marker)
    target = _make_collision_target(tmp_path, script, kind)

    code, out, err = _run_cli(["export", "html", "app.py", "-o", str(target), *extra_args], capsys)

    assert code == EXIT_USAGE
    assert out == ""
    assert "input script" in err
    assert script.read_text(encoding="utf-8") == original
    assert not marker.exists()
    assert not (tmp_path / "missing").exists()


def test_cli_refuses_default_output_when_script_is_named_html(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "report.html"
    marker = tmp_path / "mounted.txt"
    original = _write_probe(script, marker)

    code, out, err = _run_cli(["export", "html", "report.html", "--strict"], capsys)

    assert code == EXIT_USAGE
    assert out == ""
    assert "input script" in err
    assert script.read_text(encoding="utf-8") == original
    assert not marker.exists()


def test_cli_refuses_when_input_script_is_a_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    real_script = tmp_path / "real_app.py"
    link_script = tmp_path / "entry.py"
    marker = tmp_path / "mounted.txt"
    original = _write_probe(real_script, marker)
    try:
        link_script.symlink_to(real_script)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    for target in (real_script, link_script):
        code, out, err = _run_cli(["export", "html", str(link_script), "-o", str(target)], capsys)
        assert code == EXIT_USAGE
        assert out == ""
        assert "input script" in err
        assert real_script.read_text(encoding="utf-8") == original
        assert not marker.exists()


def test_api_refuses_source_collision_and_runtime_created_symlink(tmp_path: Path) -> None:
    script = tmp_path / "app.py"
    marker = tmp_path / "mounted.txt"
    original = _write_probe(script, marker)

    with pytest.raises(ValueError, match="input script"):
        export_script_to_html(script, tmp_path / "missing" / ".." / "app.py", strict=True)
    assert script.read_text(encoding="utf-8") == original
    assert not marker.exists()
    assert not (tmp_path / "missing").exists()

    # Defense in depth: even if the script links the output to itself during execution,
    # the source file must remain untouched.
    sneaky_out = tmp_path / "sneaky.html"
    sneaky_script = tmp_path / "sneaky.py"
    sneaky_source = (
        "from pathlib import Path\n"
        "import palier as p\n"
        f"Path({str(sneaky_out)!r}).symlink_to(Path({str(sneaky_script)!r}))\n"
        "p.text('ok')\n"
    )
    sneaky_script.write_text(sneaky_source, encoding="utf-8")
    try:
        probe = tmp_path / "symlink_probe"
        probe.symlink_to(sneaky_script)
        probe.unlink()
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    with pytest.raises(ValueError, match="input script"):
        export_script_to_html(sneaky_script, sneaky_out, strict=True)
    assert sneaky_script.read_text(encoding="utf-8") == sneaky_source


def test_cli_subprocess_preserves_source_and_allows_distinct_html_refresh(tmp_path: Path) -> None:
    script = tmp_path / "app.py"
    marker = tmp_path / "mounted.txt"
    original = _write_probe(script, marker)
    report = tmp_path / "report.html"
    report.write_text("OLD REPORT", encoding="utf-8")

    # Colliding output via real CLI subprocess fails with non-zero exit before mount.
    bad = subprocess.run(
        [sys.executable, "-m", "palier", "export", "html", "app.py", "-o", "./app.py", "--strict"],
        cwd=tmp_path,
        env=dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "python")),
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert bad.returncode == EXIT_USAGE
    assert "input script" in bad.stderr
    assert script.read_text(encoding="utf-8") == original
    assert not marker.exists()

    # Intentional refresh of a distinct existing HTML report succeeds.
    good = subprocess.run(
        [
            sys.executable,
            "-m",
            "palier",
            "export",
            "html",
            "app.py",
            "-o",
            "report.html",
            "--param",
            "n=7",
            "--strict",
        ],
        cwd=tmp_path,
        env=dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "python")),
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert good.returncode == EXIT_OK, good.stderr
    html = report.read_text(encoding="utf-8")
    assert "<!doctype html>" in html.lower()
    assert 'class="metric-value">175</div>' in html
    assert "OLD REPORT" not in html
    assert script.read_text(encoding="utf-8") == original
    assert marker.read_text(encoding="utf-8") == "mounted"


def test_distinct_symlink_and_distinct_subdir_output_remain_allowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "app.py"
    marker = tmp_path / "mounted.txt"
    original = _write_probe(script, marker)

    # Distinct file in a new subdirectory, even with the same basename, is allowed.
    sub_out = tmp_path / "nested" / "app.py"
    code, _, err = _run_cli(["export", "html", "app.py", "-o", str(sub_out), "--strict"], capsys)
    assert code == EXIT_OK, err
    assert "<!doctype html>" in sub_out.read_text(encoding="utf-8").lower()
    assert script.read_text(encoding="utf-8") == original

    # Symlink pointing to a distinct HTML file refreshes that target without touching the script.
    real_html = tmp_path / "latest_target.html"
    real_html.write_text("STALE", encoding="utf-8")
    link_html = tmp_path / "latest.html"
    try:
        link_html.symlink_to(real_html)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    code, _, err = _run_cli(
        ["export", "html", "app.py", "-o", str(link_html), "--param", "n=5", "--strict"], capsys
    )
    assert code == EXIT_OK, err
    assert 'class="metric-value">125</div>' in real_html.read_text(encoding="utf-8")
    assert script.read_text(encoding="utf-8") == original


def test_script_renamed_onto_output_while_mounted_keeps_its_bytes(tmp_path: Path) -> None:
    script, out = tmp_path / "app.py", tmp_path / "late.html"
    source = f"import os\nimport palier as p\nos.rename({str(script)!r}, {str(out)!r})\np.text('ok')\n"
    script.write_text(source, encoding="utf-8")

    with pytest.raises(ValueError, match="input script"):
        export_script_to_html(script, out, strict=True)
    assert out.read_text(encoding="utf-8") == source
    assert [path.name for path in tmp_path.iterdir()] == ["late.html"]
