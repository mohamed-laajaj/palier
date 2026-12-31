"""Exercise the actual release outside the checkout, with and without extras."""

import argparse
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from contextlib import contextmanager
from pathlib import Path

import websockets

if __package__:
    from .provenance import provenance
else:
    from provenance import provenance


async def exercise(port: int, script: Path) -> None:
    async with websockets.connect(f"ws://127.0.0.1:{port}/ws") as ws:
        async def receive():
            elements = {}
            while True:
                message = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
                if message["op"] == "snapshot":
                    elements = {item["id"]: item for item in message.get("elements", [])}
                elif message["op"] == "set":
                    assert message["kind"] != "error", message
                    elements[message["id"]] = message
                info = message.get("run") or {}
                if info.get("busy") is False:
                    return elements, info

        elements, info = await receive()
        assert info["execution"]["schema"] == "palier-reactive/v1"
        assert any(item["kind"] == "dataframe" for item in elements.values())
        stamp = info["native"]
        await ws.send(json.dumps({"k:region": "B", "__palier_event__": {
            "id": "wheel", "v": 1, "generation": stamp["generation"], "base": stamp["revision"],
        }}))
        delta, info = await receive()
        assert info["native"]["event"] == "wheel"
        assert any(e["kind"] == "metric" and e["props"]["value"] == "8" for e in delta.values())
        # The environment lives below the app root and is deliberately not called .venv.
        identity = elements["k:numpy"]["props"]["value"]
        script.write_text(script.read_text(encoding="utf-8").replace("before:", "after:"), encoding="utf-8")
        async with asyncio.timeout(30):
            while True:
                updated, _ = await receive()
                if "k:numpy" in updated:
                    assert updated["k:numpy"]["props"]["value"] == identity.replace("before:", "after:")
                    break


@contextmanager
def serve(palier: str, folder: Path, env: dict, *, studio: bool):
    with socket.socket() as vacant:
        vacant.bind(("127.0.0.1", 0))
        port = vacant.getsockname()[1]
    command = ["theme", "--no-open"] if studio else ["run", "--no-uv", "--inspect"]
    script = "charts.py" if studio else "app.py"
    url = f"http://127.0.0.1:{port}"
    with subprocess.Popen([palier, *command, "--port", str(port), script], cwd=folder, env=env) as server:
        try:
            end = time.monotonic() + 30
            while server.poll() is None and time.monotonic() < end:
                try:
                    with urllib.request.urlopen(url + ("/project" if studio else "/health"), timeout=1) as response:
                        if response.status == 200:
                            break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("The installed application did not start.")
            yield port
        finally:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(server.pid), "/T", "/F"],
                    capture_output=True,
                    check=False,
                )
            else:
                server.terminate()
            try:
                server.wait(timeout=8)
            except subprocess.TimeoutExpired:
                server.kill()


CHART = """from datetime import date, timedelta
import palier as p
p.page(theme=p.Theme("wheel", css=".pal-extension > .plot-container { --child-test: yes; }"))
rows = [dict(x=date(2020,1,1) + timedelta(days=i + (i >= 7)), v=None if i == 3 else i)
        for i in range(10)]
p.line(rows, x="x", y="v", cadence="day")
"""

PLOTS = """import plotly.graph_objects as go
for height in (620, 280):
    fig = go.Figure(go.Bar(x=["A", "B"], y=[1, 3]))
    fig.update_layout(height=height)
    p.plotly(fig)
"""


def render(folder: Path, studio: str) -> None:
    from playwright.sync_api import sync_playwright

    def charts(root, *, offline):
        line = root.locator(".chart svg path.line").first
        line.wait_for(state="visible")
        assert line.evaluate("p => p.getTotalLength()") > 0
        assert line.get_attribute("d").count("M") == 3  # One null interval, one missing day.
        if offline:
            assert root.locator("script[data-native-chart]").count() == 0
        for i in range(2):
            root.locator(".pal-extension").nth(i).locator(".barlayer path").first.wait_for(state="visible")
        plots = root.locator(".pal-extension").evaluate_all("""nodes => nodes.map(n => ({
          top:n.getBoundingClientRect().top, bottom:n.getBoundingClientRect().bottom,
          height:n.getBoundingClientRect().height,
          child:getComputedStyle(n.querySelector('.plot-container')).getPropertyValue('--child-test').trim(),
          plot:n.querySelector('.main-svg').getBoundingClientRect().height
        }))""")
        assert [p["height"] for p in plots] == [620, 280], plots
        assert [p["plot"] for p in plots] == [620, 280] and plots[0]["bottom"] <= plots[1]["top"], plots
        if offline:
            assert all(p["child"] == "yes" for p in plots), plots

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        errors = []
        page = browser.new_page()
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(studio)
        charts(page.frame_locator("#app"), offline=False)
        page.close()
        page = browser.new_page(offline=True)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto((folder / "charts.html").as_uri())
        charts(page, offline=True)
        assert not errors, errors
        browser.close()


def check(wheel: Path, folder: Path, *, browser: bool = False) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PALIER_", "PYTHONPATH", "VIRTUAL_ENV"))}
    prefix = folder / "python-tools"
    subprocess.run(["uv", "venv", "--python", sys.executable, str(prefix)], cwd=folder, env=env, check=True)
    windows = os.name == "nt"
    scripts = prefix / ("Scripts" if windows else "bin")
    python = scripts / ("python.exe" if windows else "python")
    palier = str(scripts / ("palier.exe" if windows else "palier"))
    runtime_env = {**env, "PATH": os.defpath, "PYTHONUTF8": "1"}

    def install(*packages: str) -> None:
        subprocess.run(["uv", "pip", "install", "--python", str(python), *packages],
                       cwd=folder, env=env, check=True)

    def run(*args: str) -> str:
        return subprocess.check_output([palier, *args], cwd=folder, env=runtime_env, encoding="utf-8", timeout=45)

    install(str(wheel))
    with zipfile.ZipFile(wheel) as archive:
        assert "palier/py.typed" in archive.namelist(), "Wheel is missing PEP 561 palier/py.typed marker."
    subprocess.run(
        [str(python), "-I", "-c",
         "from pathlib import Path; import palier; assert Path(palier.__file__).with_name('py.typed').is_file()"],
        cwd=folder, env=runtime_env, check=True, timeout=15,
    )
    assert "import palier as p" in run("docs", "--llm")
    guide = json.loads(run("docs", "--json"))
    assert run("--version").strip() == "Palier " + guide["version"]
    assert guide["api"] == "palier" and wheel.name.startswith("palier-" + guide["version"] + "-")
    for mode in ("first", "restart"):
        subprocess.run([str(python), "-I", str(Path(__file__).with_name("check_installed_chat.py").resolve()), mode],
                       cwd=folder, env=runtime_env, check=True, timeout=30)
    (folder / "line.py").write_text(CHART, encoding="utf-8")
    assert json.loads(run("export", "html", "line.py", "--strict", "--json"))["charts"] == 1
    install(f"palier[data,plotly] @ {wheel.as_uri()}", "numpy")
    run("init", "--template", "sales")
    script = folder / "app.py"
    assert not (folder / "palier.toml").exists()
    assert script.read_text(encoding="utf-8").strip() == guide["examples"]["sales"].strip()
    meta = json.loads(run("export", "html", "app.py", "--strict", "--json"))
    assert meta["tables"] == 1 and "pal-export-table" in (folder / "app.html").read_text(encoding="utf-8")
    with script.open("a", encoding="utf-8") as file:
        file.write('\nimport numpy as np\np.metric("Numpy", "before:" + str(id(np)), key="numpy")\n')
    with serve(palier, folder, runtime_env, studio=False) as port:
        asyncio.run(exercise(port, script))
    (folder / "charts.py").write_text(CHART + PLOTS, encoding="utf-8")
    info = json.loads(run("export", "html", "charts.py", "--strict", "--json"))
    assert info["charts"] == 3 and not info["warnings"]
    with serve(palier, folder, runtime_env, studio=True) as port:
        url = f"http://127.0.0.1:{port}/"
        for path in ("", "studio.css", "strings.js", "studio.js", "identity.js", "logo.js"):
            with urllib.request.urlopen(url + path, timeout=3) as response:
                assert response.read()
        if browser:
            render(folder, url)
    binary = subprocess.check_output([str(python), "-I", "-c", "from palier.cli import _find_server; print(_find_server())"],
                                     cwd=folder, env=runtime_env, encoding="utf-8").strip()
    assert Path(binary).resolve().is_relative_to(prefix.resolve())
    report = {"version": guide["version"], "build": provenance(Path(binary), wheel), "browser": browser,
              "minimal_install": True, "py_typed": True, "chat_restart": True, "numpy_reload": True, "studio": True,
              "strict_html_charts": info["charts"]}
    if browser:
        report.update(line_segments=3, plotly_heights=[620, 280], plots_overlap=False, css_child_selector=True)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("--browser", action="store_true", help="Render Studio and offline HTML in Chromium")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="palier-check-") as tmp:
        result = check(args.wheel.resolve(strict=True), Path(tmp), browser=args.browser)
    if args.report:
        args.report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print("OK:", result)
