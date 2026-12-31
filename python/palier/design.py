"""Layered Design Token Contract, validated `Theme` objects, built-in presets, and locale support."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, TypeGuard

from .errors import PalierError
from .sanitize import sanitize_css

PUBLIC_TOKENS: frozenset[str] = frozenset(
    {
        # Surface & ink
        "--pal-bg",
        "--pal-surface",
        "--pal-surface-elevated",
        "--pal-ground",
        "--pal-text",
        "--pal-text-muted",
        "--pal-border",
        "--pal-border-strong",
        # Brand & actions
        "--pal-accent",
        "--pal-accent-text",
        "--pal-accent-hover",
        "--pal-on-accent",
        # Geometry & typography
        "--pal-radius",
        "--pal-radius-card",
        "--pal-radius-button",
        "--pal-font-sans",
        "--pal-font-mono",
        "--pal-font-size",
        "--pal-space",
        "--pal-gap",
        "--pal-pad",
        "--pal-control-height",
        "--pal-shadow",
        # Shell & table chrome
        "--pal-table-head-bg",
        "--pal-header-bg",
        "--pal-header-text",
        "--pal-sidebar-bg",
        "--pal-sidebar-text",
        "--pal-sidebar-text-muted",
        "--pal-sidebar-border",
        "--pal-sidebar-surface",
        # Categorical series. Direct labels and data tables complement colour.
        "--pal-series-1",
        "--pal-series-2",
        "--pal-series-3",
        "--pal-series-4",
        "--pal-series-5",
        "--pal-series-6",
        "--pal-series-7",
        "--pal-series-8",
        # Semantic tones
        "--pal-info",
        "--pal-success",
        "--pal-warning",
        "--pal-error",
    }
)

CONTRACT_CLASSES: tuple[str, ...] = (
    ".pal-header",
    ".pal-sidebar",
    ".pal-main",
    ".pal-grid",
    ".pal-card",
    ".pal-kpi",
    ".pal-table",
    ".pal-btn",
    ".pal-badge",
    ".pal-tabs",
    ".pal-alert",
    ".pal-web-component",
)

_SIDEBAR_MODES = frozenset({"side", "bar"})
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_UNSAFE_CSS_RE = re.compile(
    r"(?:@import\b|expression\s*\(|javascript\s*:|vbscript\s*:|behavior\s*:|-moz-binding\s*:|</\s*style)",
    re.IGNORECASE,
)
_CSS_URL_RE = re.compile(r"url\s*\(([^)]*)\)", re.IGNORECASE)
_DATA_IMAGE_RE = re.compile(r"^data:image/(png|jpeg|jpg|gif|webp);base64,[A-Za-z0-9+/=\s]+$", re.IGNORECASE)
_TOKEN_FORBIDDEN_CHARS_RE = re.compile(r"[;{}<>\r\n\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HEX_COLOR_RE = re.compile(r"^#?(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")

# Base fallback palettes matching `server/web/style.css` `@layer palier.base` light-dark() defaults.
_BASE_LIGHT_TOKENS: dict[str, str] = {
    "--pal-bg": "#ffffff",
    "--pal-surface": "#ffffff",
    "--pal-surface-elevated": "#ffffff",
    "--pal-ground": "#f4f7fb",
    "--pal-border-strong": "#808da0",
    "--pal-text": "#151e30",
    "--pal-text-muted": "#58657a",
    "--pal-accent": "#2f60b2",
    "--pal-accent-hover": "#264f95",
    "--pal-on-accent": "#ffffff",
    "--pal-info": "#1967ab",
    "--pal-success": "#08743a",
    "--pal-warning": "#885b15",
    "--pal-error": "#a64440",
    "--pal-series-1": "#2f60b2",
    "--pal-series-2": "#00786b",
    "--pal-series-3": "#bf5015",
    "--pal-series-4": "#6056b4",
    "--pal-series-5": "#48677e",
    "--pal-series-6": "#a04432",
    "--pal-series-7": "#28712d",
    "--pal-series-8": "#5f5a52",
}
_BASE_DARK_TOKENS: dict[str, str] = {
    "--pal-bg": "#121a28",
    "--pal-surface": "#121a28",
    "--pal-surface-elevated": "#1b2638",
    "--pal-ground": "#1b2638",
    "--pal-border-strong": "#73849c",
    "--pal-text": "#f2f5fb",
    "--pal-text-muted": "#a7b5ca",
    "--pal-accent": "#98beff",
    "--pal-accent-hover": "#b8d2ff",
    "--pal-on-accent": "#101b2c",
    "--pal-info": "#75b5f7",
    "--pal-success": "#68c58b",
    "--pal-warning": "#daa96b",
    "--pal-error": "#f89288",
    "--pal-series-1": "#88b6ff",
    "--pal-series-2": "#4fd6be",
    "--pal-series-3": "#ff9e64",
    "--pal-series-4": "#b1a0ff",
    "--pal-series-5": "#99c3d6",
    "--pal-series-6": "#f88b82",
    "--pal-series-7": "#8dd885",
    "--pal-series-8": "#d2cbc1",
}

_CONTRAST_PAIRS: tuple[tuple[str, str, str, float], ...] = (
    ("text/bg", "--pal-text", "--pal-bg", 4.5),
    ("text/surface", "--pal-text", "--pal-surface", 4.5),
    ("muted/bg", "--pal-text-muted", "--pal-bg", 4.5),
    ("muted/surface", "--pal-text-muted", "--pal-surface", 4.5),
    ("text/elevated", "--pal-text", "--pal-surface-elevated", 4.5),
    ("muted/elevated", "--pal-text-muted", "--pal-surface-elevated", 4.5),
    ("muted/ground", "--pal-text-muted", "--pal-ground", 4.5),
    ("muted/table_head", "--pal-text-muted", "--pal-table-head-bg", 4.5),
    ("sidebar_text/sidebar_bg", "--pal-sidebar-text", "--pal-sidebar-bg", 4.5),
    ("sidebar_text/sidebar_surface", "--pal-sidebar-text", "--pal-sidebar-surface", 4.5),
    ("sidebar_muted/sidebar_bg", "--pal-sidebar-text-muted", "--pal-sidebar-bg", 4.5),
    ("sidebar_muted/sidebar_surface", "--pal-sidebar-text-muted", "--pal-sidebar-surface", 4.5),
    ("header_text/header_bg", "--pal-header-text", "--pal-header-bg", 4.5),
    ("on_accent/accent", "--pal-on-accent", "--pal-accent", 4.5),
    ("on_accent/accent_hover", "--pal-on-accent", "--pal-accent-hover", 4.5),
    ("accent/surface", "--pal-accent", "--pal-surface", 4.5),
    ("accent/bg", "--pal-accent", "--pal-bg", 4.5),
    ("accent_hover/surface", "--pal-accent-hover", "--pal-surface", 4.5),
    ("border_strong/surface", "--pal-border-strong", "--pal-surface", 3.0),
    ("border_strong/bg", "--pal-border-strong", "--pal-bg", 3.0),
    ("border_strong/sidebar_bg", "--pal-border-strong", "--pal-sidebar-bg", 3.0),
    *((f"{tone}/{role}", f"--pal-{tone}", f"--pal-{role}", 4.5)
      for tone in ("info", "success", "warning", "error") for role in ("surface", "bg", "surface-elevated")),
    *((f"series_{i}/surface", f"--pal-series-{i}", "--pal-surface", 3.0) for i in range(1, 9)),
)


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    """Parse a CSS hex color (`#RGB`, `#RRGGBB`, or `#RRGGBBAA`) into 8-bit `(r, g, b)`."""
    if not isinstance(hex_color, str):
        raise TypeError(f"Expected hex color string, got {type(hex_color).__name__}")
    raw = hex_color.strip()
    if not _HEX_COLOR_RE.match(raw):
        raise ValueError(f"Invalid hex color: {hex_color!r}")
    digits = raw.lstrip("#")
    if len(digits) == 3:
        digits = "".join(ch * 2 for ch in digits)
    return int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16)


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    """Compute WCAG 2.1 relative luminance in `[0.0, 1.0]` from 8-bit sRGB `(r, g, b)`."""
    def _lin(channel: int) -> float:
        s = channel / 255.0
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = (_lin(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    """Compute WCAG 2.1 contrast ratio in `[1.0, 21.0]` between two CSS hex colors."""
    l1 = _relative_luminance(_hex_to_rgb(fg_hex))
    l2 = _relative_luminance(_hex_to_rgb(bg_hex))
    lighter, darker = (l1, l2) if l1 >= l2 else (l2, l1)
    return (lighter + 0.05) / (darker + 0.05)


def _is_hex_color(value: str | None) -> TypeGuard[str]:
    return isinstance(value, str) and bool(_HEX_COLOR_RE.match(value.strip()))


def _has_unsafe_css_url(text: str) -> bool:
    for match in _CSS_URL_RE.finditer(text):
        inner = match.group(1).strip().strip("\"'").strip()
        norm = re.sub(r"[\x00-\x20\x7f]+", "", inner).lower()
        if not (norm.startswith("#") or _DATA_IMAGE_RE.match(inner)):
            return True
    return False


def _validate_token_map(mapping: dict[str, str], field_name: str) -> dict[str, str]:
    if not isinstance(mapping, dict):
        raise PalierError(f"Theme.{field_name} must be a dict mapping '--pal-*' token names to CSS values.")
    cleaned: dict[str, str] = {}
    for raw_key, raw_val in mapping.items():
        if not isinstance(raw_key, str) or raw_key not in PUBLIC_TOKENS:
            raise PalierError(
                f"Unknown design token {raw_key!r} in Theme.{field_name}. "
                "Only tokens in PUBLIC_TOKENS ('--pal-*') are allowed."
            )
        if not isinstance(raw_val, str) or not raw_val.strip():
            raise PalierError(f"Design token {raw_key!r} in Theme.{field_name} must be a non-empty string.")
        val = raw_val.strip()
        decommented = _CSS_COMMENT_RE.sub("", val)
        if (
            _TOKEN_FORBIDDEN_CHARS_RE.search(val)
            or _UNSAFE_CSS_RE.search(val)
            or _UNSAFE_CSS_RE.search(decommented)
            or _has_unsafe_css_url(decommented)
        ):
            raise PalierError(f"Unsafe CSS value for design token {raw_key!r}: {raw_val!r}")
        sanitized = sanitize_css(val).strip()
        if sanitized != decommented.strip() or not sanitized:
            raise PalierError(f"Unsafe CSS value for design token {raw_key!r}: {raw_val!r}")
        cleaned[raw_key] = sanitized
    return cleaned


def _validate_and_sanitize_css(raw_css: str) -> str:
    if not isinstance(raw_css, str):
        raise PalierError("Theme.css must be a string.")
    if not raw_css.strip():
        return ""
    decommented = _CSS_COMMENT_RE.sub("", raw_css)
    if _UNSAFE_CSS_RE.search(raw_css) or _UNSAFE_CSS_RE.search(decommented) or _has_unsafe_css_url(decommented):
        raise PalierError("Theme.css contains forbidden CSS constructs (@import, expression(), javascript:, external url(), or </style>).")
    return sanitize_css(raw_css).strip()


def _fmt_css_num(value: float) -> str:
    formatted = f"{round(value, 4):.4f}".rstrip("0").rstrip(".")
    return "0" if formatted in ("", "-0") else formatted


_OKLCH_RAMP_STEPS: tuple[tuple[str, int, float], ...] = (
    ("50", 96, 0.22),
    ("200", 84, 0.58),
    ("500", 60, 1.0),
    ("700", 44, 0.90),
    ("900", 26, 0.55),
)


def oklch_ramp(hue: float, chroma: float = 0.14) -> dict[str, str]:
    """Build a 5-step perceptual OKLCH ramp (`50`, `200`, `500`, `700`, `900`) in `oklch(L% C H)` CSS syntax."""
    if isinstance(hue, bool) or not isinstance(hue, (int, float)) or not math.isfinite(hue):
        raise ValueError(f"oklch_ramp() hue must be a finite number in [0, 360], got {hue!r}")
    if hue < 0.0 or hue > 360.0:
        raise ValueError(f"oklch_ramp() hue must be in [0, 360], got {hue!r}")
    if isinstance(chroma, bool) or not isinstance(chroma, (int, float)) or not math.isfinite(chroma):
        raise ValueError(f"oklch_ramp() chroma must be a finite number in [0, 0.4], got {chroma!r}")
    if chroma < 0.0 or chroma > 0.4:
        raise ValueError(f"oklch_ramp() chroma must be in [0, 0.4], got {chroma!r}")
    h_str = _fmt_css_num(float(hue))
    return {
        step: f"oklch({lightness}% {_fmt_css_num(float(chroma) * scale)} {h_str})"
        for step, lightness, scale in _OKLCH_RAMP_STEPS
    }


def _format_token_block(selector: str, tokens: dict[str, str], indent: str = "  ") -> str:
    body = "\n".join(f"{indent}  {k}: {v};" for k, v in tokens.items())
    return f"{indent}{selector} {{\n{body}\n{indent}}}"


def _format_oklch_supports_block(oklch_tokens: dict[str, str], indent: str = "  ") -> str:
    inner = _format_token_block(":root", oklch_tokens, indent=indent + "  ")
    return f"{indent}@supports (color: oklch(0% 0 0)) {{\n{inner}\n{indent}}}"


@dataclass(frozen=True)
class Theme:
    """Validated, layered design theme expressed via `--pal-*` tokens and optional `@layer palier.theme` CSS."""

    name: str
    tokens: dict[str, str] = field(default_factory=dict)
    dark_tokens: dict[str, str] = field(default_factory=dict)
    oklch_tokens: dict[str, str] = field(default_factory=dict)
    css: str = ""
    brand_title: str | None = None
    hide_chrome: bool = False
    sidebar_mode: str | None = None  # "side" | "bar" | None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise PalierError("Theme.name must be a non-empty string.")
        if self.brand_title is not None and not isinstance(self.brand_title, str):
            raise PalierError("Theme.brand_title must be a string or None.")
        if self.sidebar_mode is not None and self.sidebar_mode not in _SIDEBAR_MODES:
            raise PalierError(f"Theme.sidebar_mode must be 'side', 'bar', or None (got {self.sidebar_mode!r}).")
        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(self, "tokens", _validate_token_map(self.tokens, "tokens"))
        object.__setattr__(self, "dark_tokens", _validate_token_map(self.dark_tokens, "dark_tokens"))
        object.__setattr__(self, "oklch_tokens", _validate_token_map(self.oklch_tokens, "oklch_tokens"))
        object.__setattr__(self, "css", _validate_and_sanitize_css(self.css))
        object.__setattr__(self, "hide_chrome", bool(self.hide_chrome))

    def to_css(self) -> str:
        """Render this theme as a self-contained `@layer palier.theme` CSS block."""
        sections: list[str] = []
        if self.tokens:
            sections.append(_format_token_block(":root", self.tokens))
        if self.dark_tokens:
            sections.append(_format_token_block(':root[data-theme="dark"]', self.dark_tokens))
            media_inner = _format_token_block(':root:not([data-theme="light"])', self.dark_tokens, indent="    ")
            sections.append(f"  @media (prefers-color-scheme: dark) {{\n{media_inner}\n  }}")
        if self.oklch_tokens:
            sections.append(_format_oklch_supports_block(self.oklch_tokens))
        if self.css:
            indented = "\n".join(f"  {line}" if line else "" for line in self.css.splitlines())
            sections.append(indented)
        if not sections:
            return "@layer palier.theme {}"
        return "@layer palier.theme {\n" + "\n".join(sections) + "\n}"

    def _effective_palettes(self) -> list[tuple[str, dict[str, str]]]:
        # A partial light override also applies in dark mode. Follow the same
        # fallback chains as CSS, not hard-coded copies of the default surface.
        result = []
        for mode, base in (("light", _BASE_LIGHT_TOKENS), ("dark", _BASE_DARK_TOKENS)):
            explicit = self.tokens if mode == "light" else {**self.tokens, **self.dark_tokens}
            pal = {**base, **explicit}
            for role, fallback in (
                ("header-bg", "bg"), ("header-text", "text"),
                ("sidebar-bg", "surface"), ("sidebar-surface", "surface-elevated"),
                ("sidebar-text", "text"), ("sidebar-text-muted", "text-muted"),
            ):
                if "--pal-" + role not in explicit:
                    pal["--pal-" + role] = pal["--pal-" + fallback]
            if pal["--pal-header-bg"].lower() == "transparent":
                pal["--pal-header-bg"] = pal["--pal-bg"]
            pal["--pal-ground"] = explicit.get("--pal-ground", explicit.get("--pal-table-head-bg", base["--pal-ground"]))
            pal.setdefault("--pal-table-head-bg", pal["--pal-ground"])
            result.append((mode, pal))
        return result

    def _contrast_checks(self) -> Iterator[tuple[str, str, str, str, str, str, float, float]]:
        for mode, palette in self._effective_palettes():
            for label, foreground, background, minimum in _CONTRAST_PAIRS:
                # Inline links use dedicated ink even on hover; primary
                # buttons keep their own background and foreground.
                if foreground in ("--pal-accent", "--pal-accent-hover") and "--pal-accent-text" in palette:
                    foreground = "--pal-accent-text"
                fg, bg = palette.get(foreground), palette.get(background)
                if _is_hex_color(fg) and _is_hex_color(bg):
                    yield mode, label, foreground, background, fg, bg, minimum, contrast_ratio(fg, bg)

    def contrast_report(self) -> dict[str, float]:
        """Ratios for resolvable hex tokens. Arbitrary CSS requires a rendered check."""
        return {f"{mode}:{label}": round(ratio, 2)
                for mode, label, *_, ratio in self._contrast_checks()}

    def check_contrast(self) -> list[dict[str, Any]]:
        """Report failing token pairs, not a certificate of rendered accessibility."""
        return [
            {"mode": mode, "pair": label, "fg_token": foreground, "bg_token": background,
             "fg": fg, "bg": bg, "ratio": round(ratio, 2), "min_ratio": minimum}
            for mode, label, foreground, background, fg, bg, minimum, ratio in self._contrast_checks()
            if ratio < minimum
        ]


_CONTRAST_CSS = """
.pal-header { border-bottom: 2px solid var(--pal-accent); }
.pal-card, .pal-table { border: 1px solid var(--pal-border-strong); }
.pal-tabs > .tablist button[aria-selected=true] { box-shadow: inset 0 -3px var(--pal-accent); }
:focus-visible { outline: 3px solid var(--pal-accent); outline-offset: 3px; }
""".strip()


_EDITORIAL_CSS = """
#top, .pal-header {
  border-bottom: 1px solid var(--border);
}
h1, h2, h3, .pal-card-title {
  font-family: Georgia, "Iowan Old Style", "Times New Roman", serif;
  letter-spacing: -.015em;
}
:is(.bordered, .table, .pal-table, .expander, .pal-card):not(.borderless) {
  border: 1px solid var(--border);
}
.tablist, .pal-tabs > .tablist {
  gap: 4px;
  width: 100%;
  padding: 0;
  border-radius: 0;
  background: none;
  border-bottom: 1px solid var(--border);
}
.tablist button, .pal-tabs > .tablist button {
  border-radius: 0;
  border-bottom: 2px solid transparent;
  margin-bottom: -1px;
}
.tablist button[aria-selected=true], .pal-tabs > .tablist button[aria-selected=true] {
  background: none;
  color: var(--accent);
  border-bottom-color: var(--accent);
}
""".strip()


class _Themes:
    """Built-in curated design themes."""

    DEFAULT: Theme = Theme(name="default")

    CONTRAST: Theme = Theme(
        name="contrast",
        tokens={
            "--pal-text": "#081B26", "--pal-text-muted": "#304A54",
            "--pal-accent": "#064E67", "--pal-accent-text": "#06394C",
            "--pal-accent-hover": "#053246", "--pal-on-accent": "#FFFFFF",
            "--pal-border-strong": "#4C626C", "--pal-radius": "6px",
            "--pal-radius-card": "12px", "--pal-header-bg": "#064E67",
            "--pal-header-text": "#FFFFFF", "--pal-series-1": "#064E67",
        },
        dark_tokens={
            "--pal-text": "#F8FAFC", "--pal-text-muted": "#C2D7E2",
            "--pal-accent": "#87E9EE", "--pal-accent-text": "#B1F7FC",
            "--pal-accent-hover": "#B1F7FC", "--pal-on-accent": "#061B24",
            "--pal-border-strong": "#A0B4BA", "--pal-header-bg": "#082633",
            "--pal-header-text": "#F8FAFC", "--pal-series-1": "#87E9EE",
        },
        css=_CONTRAST_CSS,
    )

    EDITORIAL: Theme = Theme(
        name="editorial",
        tokens={
            "--pal-bg": "#FBF9F5",
            "--pal-surface": "#FFFFFF",
            "--pal-surface-elevated": "#FFFFFF",
            "--pal-text": "#1A1918",
            "--pal-text-muted": "#6B655E",
            "--pal-border": "#E6DFD3",
            "--pal-border-strong": "#887D6B",
            "--pal-accent": "#B43E28",
            "--pal-accent-hover": "#922F1D",
            "--pal-on-accent": "#FFFFFF",
            "--pal-radius": "6px",
            "--pal-radius-card": "6px",
            "--pal-radius-button": "6px",
            "--pal-font-sans": 'Geist, system-ui, -apple-system, sans-serif',
            "--pal-font-mono": '"Geist Mono", ui-monospace, monospace',
            "--pal-font-size": "15px",
            "--pal-gap": "22px",
            "--pal-pad": "24px",
            "--pal-control-height": "42px",
            "--pal-shadow": "0 1px 2px rgb(26 25 24 / .04)",
            "--pal-table-head-bg": "#F4EFE6",
            "--pal-header-bg": "#FBF9F5",
            "--pal-header-text": "#1A1918",
            "--pal-sidebar-bg": "#F4EFE6",
            "--pal-sidebar-surface": "#FFFFFF",
            "--pal-sidebar-text": "#1A1918",
            "--pal-sidebar-border": "#E2DACB",
            "--pal-series-1": "#B43E28",
            "--pal-series-2": "#2B5B84",
            "--pal-series-3": "#4A7C59",
            "--pal-series-4": "#976A18",
            "--pal-series-5": "#5854AE",
            "--pal-series-6": "#2F7D82",
            "--pal-series-7": "#A65E46",
            "--pal-series-8": "#6B655E",
            "--pal-info": "#2B5B84",
            "--pal-success": "#2F6B48",
            "--pal-warning": "#8B5500",
            "--pal-error": "#B43E28",
        },
        dark_tokens={
            "--pal-bg": "#171513",
            "--pal-surface": "#211E1B",
            "--pal-surface-elevated": "#2A2622",
            "--pal-text": "#F4EFE6",
            "--pal-text-muted": "#A89F94",
            "--pal-border": "#36302A",
            "--pal-border-strong": "#8C8276",
            "--pal-accent": "#FA8E77",
            "--pal-accent-hover": "#E67A65",
            "--pal-info": "#90BBE3",
            "--pal-success": "#81D1A5",
            "--pal-warning": "#EDB96D",
            "--pal-error": "#FA8E77",
            "--pal-series-1": "#FA8E77",
            "--pal-series-2": "#90BBE3",
            "--pal-series-3": "#81D1A5",
            "--pal-series-4": "#EDB96D",
            "--pal-series-5": "#B1A0FF",
            "--pal-series-6": "#76D2D3",
            "--pal-series-7": "#E79E7A",
            "--pal-series-8": "#D2CBC1",
            "--pal-on-accent": "#171513",
            "--pal-header-bg": "#171513",
            "--pal-header-text": "#F4EFE6",
            "--pal-table-head-bg": "#26221E",
            "--pal-sidebar-bg": "#1D1A17",
            "--pal-sidebar-surface": "#292521",
            "--pal-sidebar-text": "#F4EFE6",
            "--pal-sidebar-border": "#36302A",
        },
        css=_EDITORIAL_CSS,
    )

    _BY_NAME: ClassVar[dict[str, Theme]] = {
        "default": DEFAULT,
        "contrast": CONTRAST,
        "editorial": EDITORIAL,
    }

    def get(self, name: str) -> Theme | None:
        return self._BY_NAME.get(name.strip().lower())

    def __getitem__(self, name: str) -> Theme:
        found = self.get(name)
        if found is None:
            raise KeyError(name)
        return found

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name.strip().lower() in self._BY_NAME

    def __iter__(self):
        return iter(self._BY_NAME)


themes = _Themes()


def theme_to_payload(
    theme: Theme,
    *,
    brand_title: str | None = None,
    hide_chrome: bool | None = None,
) -> dict[str, Any]:
    """Serialize a validated `Theme` into a JSON-safe payload for the browser client."""
    if not isinstance(theme, Theme):
        raise PalierError(f"theme_to_payload() expects a Theme instance, got {type(theme).__name__}.")
    css = theme.css
    if theme.oklch_tokens:
        oklch_block = _format_oklch_supports_block(theme.oklch_tokens, indent="")
        css = f"{oklch_block}\n{css}" if css else oklch_block
    return {
        "name": theme.name,
        "tokens": dict(theme.tokens),
        "dark_tokens": dict(theme.dark_tokens),
        "css": css,
        "brand_title": theme.brand_title if brand_title is None else brand_title,
        "hide_chrome": theme.hide_chrome if hide_chrome is None else bool(hide_chrome),
        "sidebar_mode": theme.sidebar_mode,
    }


def _resolve_css_path(raw: str | Path, root: Path | None) -> Path | None:
    path = Path(raw)
    if root is not None and not path.is_absolute():
        path = root / path
    return path.resolve() if path.is_file() else None


def load_theme(spec: Theme | str | Path, *, root: Path | None = None) -> tuple[Theme, Path | None]:
    """Resolve a `Theme`, preset name (`'default'|'contrast'|'editorial'`), or external `.css` file."""
    if isinstance(spec, Theme):
        return spec, None
    if isinstance(spec, str):
        preset = themes.get(spec)
        if preset is not None:
            return preset, None
        resolved = _resolve_css_path(spec, root)
        if resolved is not None and resolved.suffix.lower() == ".css":
            clean_css = sanitize_css(resolved.read_text(encoding="utf-8")).strip()
            return Theme(name=resolved.stem, css=clean_css), resolved
        if spec.strip().lower().endswith(".css"):
            raise PalierError(f"Theme CSS file not found: {spec}")
        raise PalierError(
            f"Unknown theme {spec!r}. Expected a Theme, one of {tuple(themes._BY_NAME)}, or an existing .css file path."
        )
    if isinstance(spec, Path):
        resolved = _resolve_css_path(spec, root)
        if resolved is None:
            raise PalierError(f"Theme CSS file not found: {spec}")
        clean_css = sanitize_css(resolved.read_text(encoding="utf-8")).strip()
        return Theme(name=resolved.stem, css=clean_css), resolved
    raise PalierError(f"page(theme=...) expects a Theme, preset name, or .css Path (got {type(spec).__name__}).")
