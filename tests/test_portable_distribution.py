"""Portable wheel: installed runtime must work outside of the checkout."""
import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest
from palier import cli

from tools.native.build_wheel import _check_sdist


def test_sdist_requires_only_the_declared_tools():
    tools = {"tools/native/third_party_notices.py", "tools/native/docker_healthcheck.py"}
    config = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    includes = config["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]
    files = {"assets/studio/build.py", "docs/REACTIVITY.txt", "docs/fr/REACTIVITY.txt",
             "docs/SIZING.md", "docs/fr/SIZING.md",
             "examples/reactive/retail.py", "examples/reactive/retail.csv", "brand/favicon.svg"}
    _check_sdist(files | tools, includes)
    for guide in ("docs/SIZING.md", "docs/fr/SIZING.md"):
        with pytest.raises(RuntimeError, match="missing " + guide):
            _check_sdist((files | tools) - {guide}, includes)
    with pytest.raises(RuntimeError, match="missing tools/native/docker_healthcheck.py"):
        _check_sdist(files | {"tools/native/third_party_notices.py"}, includes)
    for extra in ("tools/native/load.py", "tests/test_app.py", "data.sqlite3", "server/target/debug/app"):
        with pytest.raises(RuntimeError, match="Unexpected development") as error:
            _check_sdist(files | tools | {extra}, includes)
        assert extra in str(error.value)


def test_pep723_python_constraint_triggers_uv_without_declared_dependencies(monkeypatch, tmp_path):
    script = tmp_path / "main.py"
    script.write_text('# /// script\n# requires-python = ">=3.12"\n# ///\nimport palier as pal\n')
    seen = []
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/" + name)
    monkeypatch.setattr(cli, "_run_managed", lambda cmd, env: seen.append(cmd) or 0)
    args = argparse.Namespace(script=script, host="localhost", port=8600, workers=1)
    assert cli.run(args) == 0
    assert seen[0][:5] == ["/bin/uv", "run", "--no-project", "--python", ">=3.12"]
    assert "pyarrow>=26.0.1" in seen[0] and "--no-uv" in seen[0]


@pytest.mark.skipif(not shutil.which("uv"), reason="requires uv to build the isolated test wheel")
def test_wheel_installs_with_binary_api_and_theme(tmp_path):
    root = Path(__file__).parents[1]
    binary = root / "server/target/release" / cli.SERVER
    if not binary.is_file():
        pytest.skip("requires a release binary")
    source = tmp_path / "source"
    source.mkdir()
    for path in ["python/palier", "server/web", "assets/studio", "brand"]:
        shutil.copytree(root / path, source / path, ignore=shutil.ignore_patterns("__pycache__"))
    for path in ["LICENSE", "hatch_build.py", "server/Cargo.lock"]:
        shutil.copyfile(root / path, source / path)
    # No package description is needed to exercise binary installation.
    metadata = (root / "pyproject.toml").read_text()
    (source / "pyproject.toml").write_text("\n".join(l for l in metadata.splitlines() if not l.startswith("readme =")))
    env = {**os.environ, "PALIER_PREBUILT_SERVER": str(binary), "UV_OFFLINE": "1"}
    build = subprocess.run(["uv", "build", "--wheel"], cwd=source, env=env, text=True, capture_output=True, check=False)
    if build.returncode and (
        "not found in the cache" in build.stderr
        or "because the network was disabled" in build.stderr
    ):
        if importlib.util.find_spec("hatchling") is None:
            pytest.skip("offline build dependencies unavailable")
        build = subprocess.run(
            ["uv", "build", "--wheel", "--no-build-isolation", "--python", sys.executable],
            cwd=source,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
    assert build.returncode == 0, build.stderr
    wheel, = (source / "dist").glob("*.whl")
    assert "none-any" not in wheel.name
    with zipfile.ZipFile(wheel) as bundle:
        assert "palier/reference.py" in bundle.namelist()
        retired = (
            "palier/v2/", "palier/native/", "palier/edit/", "palier/profile.py",
            "palier/analysis.py", "palier/effects.py", "palier/engine.py", "palier/api.py",
        )
        assert not any(name.startswith(retired) for name in bundle.namelist())
        notice, = (name for name in bundle.namelist() if name.endswith("/licenses/server/web/fonts/OFL.txt"))
        assert bundle.read(notice) == (root / "server/web/fonts/OFL.txt").read_bytes()
        assert bundle.read("palier/web/style.css") == (root / "server/web/style.css").read_bytes()
        assert b"data-offline" in bundle.read("palier/web/theme.html")
        for asset in ("studio.html", "studio.css", "studio.js", "strings.js", "identity.js", "logo.js"):
            assert bundle.read("palier/web/" + asset) == (root / "assets/studio" / asset).read_bytes()
        assert bundle.read("palier/web/fonts/geist.woff2") == (root / "server/web/fonts/geist.woff2").read_bytes()
        assert bundle.getinfo("palier/bin/" + cli.SERVER).external_attr >> 16 & 0o111
    target = tmp_path / "installed"
    subprocess.run(["uv", "pip", "install", "--no-deps", "--target", str(target), str(wheel)], check=True, env=env)
    env.pop("PALIER_SERVER", None)
    env["PYTHONPATH"] = str(target)
    result = subprocess.run([sys.executable, "-c", """
from importlib.metadata import version
from pathlib import Path
from palier.cli import _find_server, main
from palier.export import _load_base_css
from palier.studio import _assets
import palier
import os
assert palier.__version__ == version("palier") and _load_base_css()
assert b"Palier Studio" in _assets()["/"][1]
try:
    main(["theme", "--out", "editor.html"])
except SystemExit as result:
    assert result.code == 0
assert Path("editor.html").read_bytes() == (Path(palier.__file__).parent / "web/theme.html").read_bytes()
server = Path(_find_server())
assert server.is_relative_to(Path.cwd() / 'installed') and os.access(server, os.X_OK)
"""], cwd=tmp_path, env=env, capture_output=True, text=True, check=False)
    assert not result.returncode, result.stderr


@pytest.mark.parametrize("delegate", [True, False])
def test_isolated_session_cli_environment(monkeypatch, tmp_path, delegate):
    script = tmp_path / "main.py"
    script.write_text('# /// script\n# requires-python = ">=3.12"\n# ///\nimport palier as pal\n')
    seen = []
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/" + name)
    monkeypatch.setattr(cli, "_find_server", lambda: "palier-server")
    monkeypatch.setattr(cli, "_run_managed", lambda cmd, env: seen.append(env) or 0)
    args = ["run", "--isolate-sessions", "--run-timeout", "6", "--cancel-grace-ms", "120"]
    if not delegate:
        args.append("--no-uv")
    with pytest.raises(SystemExit) as result:
        cli.main([*args, str(script)])
    assert result.value.code == 0
    assert seen[0]["PALIER_ISOLATE_SESSIONS"] == "1"
    assert seen[0]["PALIER_RUN_TIMEOUT_S"] == "6"
    assert seen[0]["PALIER_CANCEL_GRACE_MS"] == "120"
    with pytest.raises(SystemExit) as result:
        cli.main(["run", "--run-timeout", "-1", str(script)])
    assert result.value.code == cli.EXIT_USAGE
    assert len(seen) == 1
