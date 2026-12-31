"""Filter stylesheet declarations for page themes."""

import re

_DATA_IMAGE_RE = re.compile(r"^data:image/(png|jpeg|jpg|gif|webp);base64,[A-Za-z0-9+/=\s]+$", re.IGNORECASE)
_CTRL_RE = re.compile(r"[\x00-\x20\x7f]+")
_CSS_DANGEROUS_DECL_RE = re.compile(
    r"[^;{}]*(?:@import\b|expression\s*\(|javascript\s*:|vbscript\s*:|behavior\s*:|-moz-binding\s*:|</\s*style)[^;{}]*;?",
    re.IGNORECASE,
)
_CSS_URL_RE = re.compile(r"url\s*\(([^)]*)\)", re.IGNORECASE)


def _sanitize_css_url(match: re.Match[str]) -> str:
    inner = match.group(1).strip().strip("\"'").strip()
    norm = _CTRL_RE.sub("", inner).lower()
    if norm.startswith("#") or _DATA_IMAGE_RE.match(inner):
        return f"url({match.group(1)})"
    return "none"


def sanitize_css(css: str) -> str:
    """Remove XSS vectors and external URL exfiltration from CSS blocks or inline style attributes."""
    if not css:
        return ""
    # Strip CSS comments first so `exp/**/ression(` cannot evade regex detection
    text = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    text = _CSS_URL_RE.sub(_sanitize_css_url, text)
    text = _CSS_DANGEROUS_DECL_RE.sub("", text)
    # Escape tag openers, not the CSS child combinator. A CSS escape for
    # '>' produces an identifier token, not a combinator.
    return text.replace("<", "\\3c ")
