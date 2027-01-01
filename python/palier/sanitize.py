"""Filter stylesheet declarations for page themes."""

from __future__ import annotations

import re

_DATA_IMAGE_RE = re.compile(r"^data:image/(png|jpeg|jpg|gif|webp);base64,[A-Za-z0-9+/=\s]+$", re.IGNORECASE)
_CTRL_RE = re.compile(r"[\x00-\x20\x7f]+")
_CSS_HEX_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{1,6})[ \t\r\n\f]?|\\(\r\n|\n|\r|\f)|\\(.)", re.DOTALL)
_CSS_DANGEROUS_DECL_RE = re.compile(
    r"[^;{}]*(?:@import\b|expression\s*\(|javascript\s*:|vbscript\s*:|behavior\s*:|-moz-binding\s*:|</\s*style)[^;{}]*;?",
    re.IGNORECASE,
)
_CSS_RESOURCE_FN_RE = re.compile(r"\b(?:url|image-set|-webkit-image-set|src)\s*\(([^)]*)\)", re.IGNORECASE)


def strip_css_comments(css: str) -> str:
    """Strip CSS comments outside quoted strings (including unclosed trailing comments)."""
    out: list[str] = []
    i, n = 0, len(css)
    quote = ""
    while i < n:
        ch = css[i]
        if quote:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(css[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
        elif ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and css[i + 1] == "*":
            end = css.find("*/", i + 2)
            if end < 0:
                break
            i = end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def decode_css_escapes(css: str) -> str:
    """Decode CSS Syntax Level 3 backslash escapes so obfuscated directives cannot evade checks."""
    if "\\" not in css:
        return css

    def _replace(match: re.Match[str]) -> str:
        hex_digits, newline, literal = match.group(1), match.group(2), match.group(3)
        if hex_digits is not None:
            cp = int(hex_digits, 16)
            if cp == 0 or cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF:
                return "\ufffd"
            return chr(cp)
        if newline is not None:
            return ""
        return literal or ""

    return _CSS_HEX_ESCAPE_RE.sub(_replace, css)


def _is_safe_css_url(raw_arg: str) -> bool:
    decoded = decode_css_escapes(raw_arg).strip().strip("\"'").strip()
    norm = _CTRL_RE.sub("", decoded).lower()
    return norm.startswith("#") or bool(_DATA_IMAGE_RE.match(decoded))


def has_unsafe_css_constructs(css: str) -> bool:
    """Return True if raw, comment-stripped, or escape-decoded CSS contains dangerous directives or external fetches."""
    if not css:
        return False
    decommented = strip_css_comments(css)
    decoded = decode_css_escapes(decommented)
    for view in (css, decommented, decoded):
        if _CSS_DANGEROUS_DECL_RE.search(view):
            return True
        for match in _CSS_RESOURCE_FN_RE.finditer(view):
            fn = match.group(0).split("(", 1)[0].strip().lower()
            if fn != "url" or not _is_safe_css_url(match.group(1)):
                return True
    return False


def _sanitize_css_resource(match: re.Match[str]) -> str:
    fn = match.group(0).split("(", 1)[0].strip().lower()
    if fn == "url" and _is_safe_css_url(match.group(1)):
        return f"url({match.group(1)})"
    return "none"


def sanitize_css(css: str) -> str:
    """Remove XSS vectors and external URL exfiltration from CSS blocks or inline style attributes."""
    if not css:
        return ""
    # Strip comments outside strings and decode CSS escapes before pattern filtering
    # so `exp/**/ression(` and `\75 rl(https://...)` cannot bypass sanitization.
    text = strip_css_comments(css)
    if "\\" in text:
        decoded = decode_css_escapes(text)
        if _CSS_DANGEROUS_DECL_RE.search(decoded) or any(
            m.group(0).split("(", 1)[0].strip().lower() != "url" or not _is_safe_css_url(m.group(1))
            for m in _CSS_RESOURCE_FN_RE.finditer(decoded)
        ):
            text = decoded
    text = _CSS_RESOURCE_FN_RE.sub(_sanitize_css_resource, text)
    text = _CSS_DANGEROUS_DECL_RE.sub("", text)
    # Escape tag openers, not the CSS child combinator. A CSS escape for
    # '>' produces an identifier token, not a combinator.
    return text.replace("<", "\\3c ")
