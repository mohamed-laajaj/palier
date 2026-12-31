from __future__ import annotations

import argparse
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import palier.cli as palier_cli
import pytest
from palier.cli import EXIT_OK, EXIT_USAGE
from palier.pep723 import ScriptMetadata, build_uv_command, parse_pep723

ROOT = Path(__file__).resolve().parents[1]


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "python") + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    return subprocess.run(
        [sys.executable, "-m", "palier.cli", *args],
        capture_output=True,
        text=True,
        cwd=cwd or ROOT,
        env=env,
        timeout=60,
        check=False,
    )


# ---------------------------------------------------------------------------
# 1. PEP 723 inline script metadata parser & `uv run` delegation (#8)
# ---------------------------------------------------------------------------


def test_pep723_parse_simple_multiline_and_tool_uv():
    src = textwrap.dedent(
        """\
        # /// script
        # requires-python = ">=3.11"
        # dependencies = [
        #   "polars>=1.0",
        #   "duckdb>=1.1",
        # ]
        #
        # [tool.uv]
        # exclude-newer = "2026-01-01T00:00:00Z"
        # ///

        import palier as pal
        pal.title("Hello")
        """
    )
    meta = parse_pep723(src)
    assert meta == ScriptMetadata(
        requires_python=">=3.11",
        dependencies=("polars>=1.0", "duckdb>=1.1"),
        tool_uv={"exclude-newer": "2026-01-01T00:00:00Z"},
    )


def test_pep723_returns_none_when_no_script_block():
    plain = "import palier as st\nst.title('No metadata')\n"
    assert parse_pep723(plain) is None

    other_block = textwrap.dedent(
        """\
        # /// custom-tool
        # flag = true
        # ///
        import palier as st
        """
    )
    assert parse_pep723(other_block) is None


def test_pep723_rejects_duplicate_script_blocks():
    dup_adjacent = textwrap.dedent(
        """\
        # /// script
        # dependencies = ["numpy"]
        # ///
        # /// script
        # dependencies = ["polars"]
        # ///
        """
    )
    with pytest.raises(ValueError, match="Multiple PEP 723"):
        parse_pep723(dup_adjacent)

    dup_separated = textwrap.dedent(
        """\
        # /// script
        # dependencies = ["numpy"]
        # ///

        x = 1

        # /// script
        # dependencies = ["polars"]
        # ///
        """
    )
    with pytest.raises(ValueError, match="Multiple PEP 723"):
        parse_pep723(dup_separated)


def test_pep723_rejects_malformed_toml_and_bad_dependencies_type():
    bad_toml = textwrap.dedent(
        """\
        # /// script
        # dependencies = ["polars"
        # ///
        """
    )
    with pytest.raises(ValueError, match="Invalid TOML"):
        parse_pep723(bad_toml)

    bad_deps = textwrap.dedent(
        """\
        # /// script
        # dependencies = "polars"
        # ///
        """
    )
    with pytest.raises(ValueError, match="list of strings"):
        parse_pep723(bad_deps)

    bad_dep_elem = textwrap.dedent(
        """\
        # /// script
        # dependencies = ["polars", 42]
        # ///
        """
    )
    with pytest.raises(ValueError, match="list of strings"):
        parse_pep723(bad_dep_elem)


def test_build_uv_command_preserves_flags_and_adds_no_uv():
    meta = ScriptMetadata(
        requires_python=">=3.12",
        dependencies=("polars>=1.0", "pyarrow"),
        tool_uv={},
    )
    ns = argparse.Namespace(
        host="127.0.0.1",
        port=8765,
        workers=4,
        inspect=True,
        no_uv=False,
    )
    cmd = build_uv_command(
        Path("demo.py"),
        meta,
        ns,
        uv_bin="/opt/bin/uv",
        package_root="/repo/python",
    )
    assert cmd == [
        "/opt/bin/uv",
        "run",
        "--no-project",
        "--python",
        ">=3.12",
        "--with",
        "polars>=1.0",
        "--with",
        "pyarrow",
        "--with",
        "pyarrow>=26.0.1",
        "python",
        "-m",
        "palier.cli",
        "run",
        "--no-uv",
        "--host",
        "127.0.0.1",
        "--port",
        "8765",
        "--workers",
        "4",
        "--inspect",
        "demo.py",
    ]


def test_cli_run_delegates_to_uv_and_falls_back_when_missing(tmp_path: Path, monkeypatch, capsys):
    script = tmp_path / "pep_app.py"
    script.write_text(
        textwrap.dedent(
            """\
            # /// script
            # requires-python = ">=3.11"
            # dependencies = ["polars>=1.0"]
            # ///
            import palier as pal
            pal.title("PEP 723")
            """
        ),
        encoding="utf-8",
    )

    # 1. Mocked `uv` found -> delegates via the managed runner with `--no-uv` and returns exit code
    seen: list[tuple[list[str], dict[str, str]]] = []

    def fake_call(cmd: list[str], env: dict[str, str] | None = None) -> int:
        seen.append((list(cmd), dict(env or {})))
        return 0

    monkeypatch.setattr(palier_cli.shutil, "which", lambda name: "/usr/local/bin/uv" if name == "uv" else None)
    monkeypatch.setattr(palier_cli, "_run_managed", fake_call)

    ns = argparse.Namespace(
        script=script,
        host="127.0.0.1",
        port=8610,
        workers=2,
        inspect=True,
        no_uv=False,
    )
    rc = palier_cli.run(ns)
    assert rc == EXIT_OK
    assert len(seen) == 1
    cmd, env = seen[0]
    assert cmd[0] == "/usr/local/bin/uv"
    assert cmd[1] == "run"
    assert "--no-uv" in cmd
    assert "--with" in cmd and "polars>=1.0" in cmd
    assert "--inspect" in cmd
    assert str(ROOT / "python") in env["PYTHONPATH"]

    # 2. `--no-uv` skips uv delegation and calls palier-server directly
    seen.clear()
    monkeypatch.setattr(palier_cli, "_find_server", lambda: "/fake/palier-server")
    ns_no_uv = argparse.Namespace(**{**vars(ns), "no_uv": True})
    rc_no_uv = palier_cli.run(ns_no_uv)
    assert rc_no_uv == EXIT_OK
    assert seen[0][0][0] == "/fake/palier-server"

    # 3. `uv` NOT found -> clear warning on stderr, then falls back cleanly to current Python
    seen.clear()
    monkeypatch.setattr(palier_cli.shutil, "which", lambda _name: None)
    rc_fallback = palier_cli.run(ns)
    err = capsys.readouterr().err
    assert rc_fallback == EXIT_OK
    assert "'uv' was not found" in err
    assert seen[0][0][0] == "/fake/palier-server"


def test_cli_run_broken_pep723_returns_exit_usage_2(tmp_path: Path):
    broken = tmp_path / "bad_meta.py"
    broken.write_text(
        textwrap.dedent(
            """\
            # /// script
            # dependencies = [not valid toml
            # ///
            import palier as pal
            pal.title("Broken")
            """
        ),
        encoding="utf-8",
    )
    res = _run_cli("run", str(broken))
    assert res.returncode == EXIT_USAGE
    assert "PEP 723" in res.stderr


def test_metadata_delegation_preserves_uv_settings_and_run_options(tmp_path, monkeypatch):
    script = tmp_path / "main.py"
    script.write_text('# /// script\n# dependencies = []\n# [tool.uv]\n# offline = true\n# ///\nraise RuntimeError("body")')
    monkeypatch.setattr(palier_cli.shutil, "which", lambda name: "/bin/uv")
    launchers = []

    def capture(cmd, env):
        assert "--no-project" in cmd and "--workers" not in cmd and "--no-uv" in cmd
        assert "--inspect" in cmd and "--isolate-sessions" in cmd
        for key, value in (("--run-timeout", "6"), ("--cancel-grace-ms", "0")):
            assert cmd[cmd.index(key) + 1] == value
        launcher = Path(cmd[cmd.index("--script") + 1])
        launchers.append(launcher)
        assert launcher.parent == tmp_path
        body = launcher.read_text()
        assert parse_pep723(body).tool_uv == {"offline": True}
        assert "RuntimeError" not in body and cmd[-1] == str(script)
        return 0

    monkeypatch.setattr(palier_cli, "_run_managed", capture)
    args = argparse.Namespace(script=script, host="127.0.0.1", port=8600, workers=None,
                              inspect=True, isolate_sessions=True,
                              run_timeout=6, cancel_grace_ms=0)
    assert palier_cli.run(args) == 0
    assert len(launchers) == 1 and not launchers[0].exists()
