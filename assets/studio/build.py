"""Assemble the local editor from the same assets as live Studio, without a server."""

import argparse
import base64
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[1]


def asset(path: Path, mime: str) -> str:
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def build() -> str:
    fonts = PROJECT / "server/web/fonts"
    font = asset(fonts / "geist.woff2", "font/woff2")
    notice = (fonts / "OFL.txt").read_text(encoding="utf-8").replace("--", "–")
    icon = asset(PROJECT / "brand/favicon.svg", "image/svg+xml")
    css = (HERE / "studio.css").read_text(encoding="utf-8").replace("url(geist.woff2)", f'url("{font}")')
    html = (HERE / "studio.html").read_text(encoding="utf-8")
    html = html.replace("<html ", "<html data-offline ", 1).replace("data:,", icon, 1)
    html = html.replace('<link rel="stylesheet" href="studio.css">', f"<!--\n{notice}\n-->\n<style>{css}</style>")
    # Inline scripts are not deferred; run them after the controls exist.
    scripts = re.compile(r'  <script defer src="([\w.]+)"></script>\n')
    code = "\n".join(
        "<script>\n" + (HERE / name).read_text(encoding="utf-8") + "\n</script>"
        for name in scripts.findall(html)
    )
    return scripts.sub("", html).replace("</body>", code + "\n</body>")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    with parser.parse_args().output.open("x", encoding="utf-8") as file:
        file.write(build())
