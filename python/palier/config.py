"""Project-local sources and presentation defaults for the reactive runtime."""

from __future__ import annotations

import math
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path


def resolve_locale(value: object, default: str = "en") -> str:
    """Keep region subtags, using English UI strings for untranslated languages."""
    if value is None:
        return default
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", value):
        raise ValueError("Expected a locale such as 'en', 'fr' or 'fr-FR'.")
    language, sep, region = value.partition("-")
    return language.lower() + sep + region


@dataclass(frozen=True)
class Project:
    root: str
    sources: tuple[tuple[str, str], ...] = ()
    warehouses: tuple[tuple[str, tuple[tuple[str, str | int | float], ...]], ...] = ()
    theme: str | None = None
    locale: str = "en"


def load_project(path: str | Path) -> Project:
    root = Path(path).resolve().parent
    config = root / "palier.toml"
    values = tomllib.loads(config.read_text(encoding="utf-8")) if config.is_file() else {}
    if "api" in values:
        raise ValueError(f"{config}: remove 'api' and use 'import palier as p' in your script.")
    ui = values.get("ui", {})
    if not isinstance(ui, dict) or ("theme" in ui and not (isinstance(ui["theme"], str) and ui["theme"].strip())):
        raise ValueError(f"{config}: [ui].theme must be a preset name or a .css file path.")
    sources = values.get("sources", {})
    if not isinstance(sources, dict) or not all(isinstance(v, str) and v for v in sources.values()):
        raise ValueError(f"{config}: [sources] must map names to local files.")
    warehouses = values.get("warehouses", {})
    if not isinstance(warehouses, dict) or set(warehouses).intersection(sources) or not all(
        isinstance(options, dict) and "driver" in options and "table" in options
        and all(
            (type(value) is str or (type(value) in (int, float) and value >= 0 and math.isfinite(value)))
            if key in ("ttl", "swr", "stale_while_revalidate", "result_ttl") else type(value) in (str, int)
            for key, value in options.items()
        ) for options in warehouses.values()
    ):
        raise ValueError(f"{config}: declare distinct [warehouses.name] tables with driver and table.")
    return Project(
        str(root),
        tuple(sorted(sources.items())),
        tuple((name, tuple(options.items())) for name, options in warehouses.items()),
        theme=ui.get("theme"),
        locale=resolve_locale(ui.get("locale")),
    )
