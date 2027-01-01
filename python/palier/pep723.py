"""PEP 723 inline script metadata parser and `uv run` command builder."""

from __future__ import annotations

import argparse
import re
import tempfile
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MIN_PYARROW_SPEC = "pyarrow>=26.0.1"
PEP723_RE = re.compile(
    r"(?m)^# /// (?P<type>[a-zA-Z0-9-]+)$\s(?P<content>(?:^#(| .*)$\s)+?)^# ///$"
)


@dataclass(frozen=True)
class ScriptMetadata:
    """Parsed PEP 723 `# /// script` metadata block."""

    requires_python: str | None = None
    dependencies: tuple[str, ...] = ()
    tool_uv: dict[str, Any] = field(default_factory=dict)


def _unprefix_content(content: str) -> str:
    lines: list[str] = []
    for line in content.splitlines(keepends=True):
        if line.startswith("# "):
            lines.append(line[2:])
        elif line.startswith("#"):
            lines.append(line[1:])
        else:
            lines.append(line)
    return "".join(lines)


def parse_pep723(source: str) -> ScriptMetadata | None:
    """Parse a PEP 723 `# /// script` metadata block from Python source text.

    Returns `None` if no `# /// script` block is present.
    Raises `ValueError` if multiple `# /// script` blocks exist, the TOML is
    malformed, or fields have invalid types.
    """
    normalized = source.replace("\r\n", "\n").replace("\r", "\n")
    script_matches = [m for m in PEP723_RE.finditer(normalized) if m.group("type") == "script"]
    if not script_matches:
        return None
    if len(script_matches) > 1:
        raise ValueError(
            f"Multiple PEP 723 '# /// script' blocks found ({len(script_matches)}); at most one is allowed."
        )

    toml_body = _unprefix_content(script_matches[0].group("content"))
    try:
        parsed = tomllib.loads(toml_body)
    except tomllib.TOMLDecodeError as err:
        raise ValueError(f"Invalid TOML in PEP 723 '# /// script' block: {err}") from err

    requires_python_raw = parsed.get("requires-python")
    if requires_python_raw is not None and (
        not isinstance(requires_python_raw, str) or not requires_python_raw.strip()
    ):
        raise ValueError("PEP 723 'requires-python' must be a non-empty string.")
    requires_python = requires_python_raw.strip() if isinstance(requires_python_raw, str) else None

    deps_raw = parsed.get("dependencies", [])
    if not isinstance(deps_raw, list) or not all(isinstance(item, str) for item in deps_raw):
        raise ValueError("PEP 723 'dependencies' must be a list of strings.")
    dependencies = tuple(item.strip() for item in deps_raw if item.strip())

    tool_raw = parsed.get("tool")
    tool_uv: dict[str, Any] = {}
    if tool_raw is not None:
        if not isinstance(tool_raw, dict):
            raise ValueError("PEP 723 'tool' table must be a TOML table.")
        uv_raw = tool_raw.get("uv")
        if uv_raw is not None:
            if not isinstance(uv_raw, dict):
                raise ValueError("PEP 723 'tool.uv' must be a TOML table.")
            tool_uv = dict(uv_raw)

    return ScriptMetadata(
        requires_python=requires_python,
        dependencies=dependencies,
        tool_uv=tool_uv,
    )


def _runtime_block(block: re.Match[str]) -> str:
    """Resolve the runtime and script together. A uv --with overlay can hide an incompatible pin."""
    body = _unprefix_content(block["content"])
    parsed = tomllib.loads(body)
    if "dependencies" not in parsed:
        return block[0].replace("# /// script", f'# /// script\n# dependencies = ["{MIN_PYARROW_SPEC}"]', 1)
    # Keep uv sources, markers and inline TOML intact. Only insert into the
    # actual top-level array, not a lookalike in a comment or another table.
    expected = [MIN_PYARROW_SPEC, *parsed["dependencies"]]
    for opening in re.finditer(r"=[ \t]*\[", body):
        pos = opening.end()
        updated = body[:pos] + f'"{MIN_PYARROW_SPEC}", ' + body[pos:]
        try:
            if tomllib.loads(updated).get("dependencies") == expected:
                return "# /// script\n" + "".join("# " + line for line in updated.splitlines(True)) + "# ///"
        except tomllib.TOMLDecodeError:
            continue
    raise ValueError("Cannot add Palier's runtime dependency to the PEP 723 script.")


@contextmanager
def uv_launcher(script: Path, source: str, meta: ScriptMetadata) -> Iterator[Path | None]:
    """Let uv interpret its settings without executing the app."""
    if not meta.tool_uv:
        yield None
        return
    # Keep path dependencies relative to the app. Copy only the metadata
    # comment, never the app body. Close the file before invoking uv on Windows.
    normalized = source.replace("\r\n", "\n").replace("\r", "\n")
    block = _runtime_block(next(m for m in PEP723_RE.finditer(normalized) if m["type"] == "script"))
    launcher = None
    try:
        content = block + "\nfrom palier.cli import main\nraise SystemExit(main())\n"
        for target_dir in (script.parent, Path(tempfile.gettempdir())):
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", prefix=".palier-", suffix=".py",
                    dir=target_dir, delete=False,
                ) as handle:
                    launcher = Path(handle.name)
                    handle.write(content)
                break
            except OSError:
                if target_dir != script.parent:
                    raise
        yield launcher
    finally:
        if launcher is not None:
            launcher.unlink(missing_ok=True)


def build_uv_command(
    script: Path,
    meta: ScriptMetadata,
    args: argparse.Namespace,
    *,
    uv_bin: str,
    package_root: str,
    launcher: Path | None = None,
) -> list[str]:
    """Build the `uv run ... python -m palier.cli run --no-uv ...` command list."""
    if not uv_bin:
        raise ValueError("uv_bin must be a non-empty executable path or name.")
    if not package_root:
        raise ValueError("package_root must be a non-empty path.")

    cmd: list[str] = [uv_bin, "run", "--no-project"]
    if launcher is None:
        if meta.tool_uv:
            raise ValueError("Inline tool.uv configuration requires a PEP 723 launcher.")
        if meta.requires_python:
            cmd.extend(["--python", meta.requires_python])
        for dep in (*meta.dependencies, MIN_PYARROW_SPEC):
            cmd.extend(["--with", dep])

    cmd.extend(["--script", str(launcher)] if launcher else ["python", "-m", "palier.cli"])
    cmd.extend(["run", "--no-uv"])
    for name in ("host", "port", "workers", "run_timeout", "cancel_grace_ms"):
        value = getattr(args, name, None)
        if value is not None:
            cmd.extend(["--" + name.replace("_", "-"), str(value)])
    for name in ("inspect", "isolate_sessions"):
        if getattr(args, name, False):
            cmd.append("--" + name.replace("_", "-"))
    cmd.append(str(script))
    return cmd


__all__ = ["PEP723_RE", "ScriptMetadata", "build_uv_command", "parse_pep723", "uv_launcher"]
