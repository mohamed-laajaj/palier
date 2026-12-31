"""Accessibility primitives, baseline CSS and OKLCH contrast."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from palier.design import Theme, oklch_ramp, theme_to_payload, themes
from palier.errors import PalierError

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "server" / "web"
STYLE_CSS = WEB_DIR / "style.css"
NODE_BIN = shutil.which("node")

_OKLCH_CSS_RE = re.compile(r"^oklch\(\d+(?:\.\d+)?%\s+\d+(?:\.\d+)?\s+\d+(?:\.\d+)?\)$")


def _count_css_important(css_text: str) -> int:
    stripped = re.sub(r"/\*.*?\*/", "", css_text, flags=re.DOTALL)
    return len(re.findall(r"!important\b", stripped, flags=re.IGNORECASE))


# ---------------------------------------------------------------------------
# 1. JS ES module syntax & headless runtime harness (Node.js)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(NODE_BIN is None, reason="node not installed")
@pytest.mark.parametrize("filename", ["a11y.js", "widgets.js", "table.js", "app.js"])
def test_js_es_modules_pass_node_syntax_check(filename: str):
    path = WEB_DIR / filename
    assert path.is_file(), f"Missing {path}"
    proc = subprocess.run(
        [NODE_BIN, "--check", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node --check failed on {filename}:\n{proc.stderr}"


@pytest.mark.skipif(NODE_BIN is None, reason="node not installed")
def test_a11y_headless_primitives_unit_harness():
    a11y_url = (WEB_DIR / "a11y.js").resolve().as_uri()
    script = f"""
import assert from "node:assert/strict";
import {{ attachRovingFocus, createFocusScope, withViewTransition }} from {a11y_url!r};

const doc = {{ activeElement: null, startViewTransition: null }};
globalThis.document = doc;
globalThis.window = {{ matchMedia: () => ({{ matches: false }}) }};
globalThis.getComputedStyle = (el) => ({{
  direction: el._dir || el.dir || "ltr",
  display: el._display || "block",
  visibility: el._visibility || "visible",
}});

class MockEl {{
  constructor(tag, attrs = {{}}) {{
    this.tagName = tag.toUpperCase();
    this.ownerDocument = doc;
    this.attrs = new Map();
    this.children = [];
    this.parentNode = null;
    this.listeners = new Map();
    this.isConnected = true;
    this.disabled = Boolean(attrs.disabled);
    this.hidden = Boolean(attrs.hidden);
    this.dir = attrs.dir || "";
    this.classList = new Set((attrs.class || "").split(/\\s+/).filter(Boolean));
    for (const [k, v] of Object.entries(attrs)) {{
      if (k === "disabled" || k === "hidden" || k === "dir" || k === "class") continue;
      this.attrs.set(k, String(v));
    }}
  }}
  append(...kids) {{
    for (const k of kids) {{
      k.parentNode = this;
      this.children.push(k);
    }}
  }}
  setAttribute(k, v) {{ this.attrs.set(k, String(v)); }}
  getAttribute(k) {{ return this.attrs.has(k) ? this.attrs.get(k) : null; }}
  hasAttribute(k) {{ return this.attrs.has(k) || (k === "hidden" && this.hidden); }}
  removeAttribute(k) {{ this.attrs.delete(k); }}
  focus() {{
    doc.activeElement = this;
    this.dispatch("focusin", {{ target: this }});
  }}
  addEventListener(type, fn) {{
    if (!this.listeners.has(type)) this.listeners.set(type, new Set());
    this.listeners.get(type).add(fn);
  }}
  removeEventListener(type, fn) {{
    this.listeners.get(type)?.delete(fn);
  }}
  dispatch(type, init = {{}}) {{
    const ev = {{
      type,
      target: init.target || this,
      key: init.key || "",
      shiftKey: Boolean(init.shiftKey),
      defaultPrevented: false,
      propagationStopped: false,
      preventDefault() {{ this.defaultPrevented = true; }},
      stopPropagation() {{ this.propagationStopped = true; }},
    }};
    let cur = this;
    while (cur) {{
      for (const fn of [...(cur.listeners.get(type) || [])]) fn(ev);
      if (ev.propagationStopped) break;
      cur = cur.parentNode;
    }}
    return ev;
  }}
  matches(selector) {{
    return selector.split(",").some((raw) => {{
      const s = raw.trim();
      if (!s) return false;
      if (s === "[hidden]") return this.hidden || this.attrs.has("hidden");
      if (s.startsWith(".")) return this.classList.has(s.slice(1));
      const attrEq = s.match(/^\\[([^=\\]]+)="([^"]*)"\\]$/);
      if (attrEq) return this.getAttribute(attrEq[1]) === attrEq[2];
      if (s === "a[href]") return this.tagName === "A" && this.attrs.has("href");
      if (s === "button:not([disabled])") return this.tagName === "BUTTON" && !this.disabled;
      if (s === "input:not([disabled])") return this.tagName === "INPUT" && !this.disabled;
      if (s === "select:not([disabled])") return this.tagName === "SELECT" && !this.disabled;
      if (s === "textarea:not([disabled])") return this.tagName === "TEXTAREA" && !this.disabled;
      if (s === '[tabindex]:not([tabindex="-1"])') return this.attrs.has("tabindex") && this.getAttribute("tabindex") !== "-1";
      if (s === "button") return this.tagName === "BUTTON";
      return false;
    }});
  }}
  closest(selector) {{
    let cur = this;
    while (cur) {{
      if (cur.matches(selector)) return cur;
      cur = cur.parentNode;
    }}
    return null;
  }}
  querySelectorAll(selector) {{
    const out = [];
    const walk = (node) => {{
      for (const c of node.children) {{
        if (c.matches(selector)) out.push(c);
        walk(c);
      }}
    }};
    walk(this);
    return out;
  }}
}}

// --- 1. attachRovingFocus: ArrowRight/ArrowLeft/Home/End, skip disabled/hidden, loop ---
const bar = new MockEl("div", {{ role: "tablist" }});
const t0 = new MockEl("button", {{ role: "tab", "aria-selected": "false" }});
const t1 = new MockEl("button", {{ role: "tab", "aria-selected": "true" }});
const t2 = new MockEl("button", {{ role: "tab", disabled: true }});
const t3 = new MockEl("button", {{ role: "tab", hidden: true }});
const t4 = new MockEl("button", {{ role: "tab", "aria-disabled": "true" }});
const t5 = new MockEl("button", {{ role: "tab", "aria-selected": "false" }});
const searchInput = new MockEl("input", {{ type: "search" }});
bar.append(t0, t1, t2, t3, t4, t5, searchInput);

const moved = [];
attachRovingFocus(bar, '[role="tab"]', {{ orientation: "horizontal", onMove: (el) => moved.push(el) }});
// Idempotency: re-attaching must replace previous listener so onMove only fires once
const handle = attachRovingFocus(bar, '[role="tab"]', {{ orientation: "horizontal", onMove: (el) => moved.push(el) }});

assert.equal(t0.getAttribute("tabindex"), "-1");
assert.equal(t1.getAttribute("tabindex"), "0");
assert.equal(t2.getAttribute("tabindex"), "-1");
assert.equal(t5.getAttribute("tabindex"), "-1");

t1.focus();
// ArrowRight from t1 skips disabled t2, hidden t3, aria-disabled t4 -> lands on t5
let ev = t1.dispatch("keydown", {{ key: "ArrowRight" }});
assert.equal(ev.defaultPrevented, true);
assert.equal(doc.activeElement, t5);
assert.equal(t5.getAttribute("tabindex"), "0");
assert.equal(t1.getAttribute("tabindex"), "-1");
assert.deepEqual(moved, [t5]);

// Loop wrap: ArrowRight from t5 wraps to t0
t5.dispatch("keydown", {{ key: "ArrowRight" }});
assert.equal(doc.activeElement, t0);

// ArrowLeft wraps back to t5
t0.dispatch("keydown", {{ key: "ArrowLeft" }});
assert.equal(doc.activeElement, t5);

// Home / End
t5.dispatch("keydown", {{ key: "Home" }});
assert.equal(doc.activeElement, t0);
t0.dispatch("keydown", {{ key: "End" }});
assert.equal(doc.activeElement, t5);

// Non-item child (<input type="search">) is NEVER hijacked
searchInput.focus();
const searchEv = searchInput.dispatch("keydown", {{ key: "ArrowRight" }});
assert.equal(searchEv.defaultPrevented, false);
assert.equal(doc.activeElement, searchInput);

// RTL direction flips ArrowLeft / ArrowRight
bar.dir = "rtl";
t0.focus();
t0.dispatch("keydown", {{ key: "ArrowLeft" }});
assert.equal(doc.activeElement, t1);
t1.dispatch("keydown", {{ key: "ArrowRight" }});
assert.equal(doc.activeElement, t0);
handle.detach();

// --- 2. createFocusScope: Tab wrap, Shift+Tab wrap, Escape -> onEscape + restore focus ---
const trigger = new MockEl("button");
trigger.focus();

const dialog = new MockEl("div", {{ role: "dialog" }});
const b1 = new MockEl("button");
const b2 = new MockEl("input");
const b3 = new MockEl("button");
dialog.append(b1, b2, b3);

let escaped = 0;
const scope = createFocusScope(dialog, {{ triggerEl: trigger, onEscape: () => {{ escaped += 1; }} }});
assert.equal(doc.activeElement, b1);

// Interior Tab must not rely on native checkbox focusability.
assert.equal(b1.dispatch("keydown", {{ key: "Tab" }}).defaultPrevented, true);
assert.equal(doc.activeElement, b2);
b2.dispatch("keydown", {{ key: "Tab", shiftKey: true }});
assert.equal(doc.activeElement, b1);

// Shift+Tab from first wraps to last
const stEv = b1.dispatch("keydown", {{ key: "Tab", shiftKey: true }});
assert.equal(stEv.defaultPrevented, true);
assert.equal(doc.activeElement, b3);

// Tab from last wraps to first
const tEv = b3.dispatch("keydown", {{ key: "Tab", shiftKey: false }});
assert.equal(tEv.defaultPrevented, true);
assert.equal(doc.activeElement, b1);

// Escape triggers onEscape, releases listener, and restores focus to triggerEl
const escEv = b1.dispatch("keydown", {{ key: "Escape" }});
assert.equal(escEv.defaultPrevented, true);
assert.equal(escaped, 1);
assert.equal(doc.activeElement, trigger);

// Second Escape after release does NOT fire onEscape again
dialog.dispatch("keydown", {{ key: "Escape" }});
assert.equal(escaped, 1);
scope.release(); // idempotent

// Empty container focus scope sets tabindex="-1" and focuses container
const emptyPanel = new MockEl("div");
const emptyScope = createFocusScope(emptyPanel, {{ triggerEl: trigger }});
assert.equal(emptyPanel.getAttribute("tabindex"), "-1");
assert.equal(doc.activeElement, emptyPanel);
emptyScope.release();
assert.equal(emptyPanel.getAttribute("tabindex"), null);
assert.equal(doc.activeElement, trigger);

// --- 3. withViewTransition: respects availability and prefers-reduced-motion ---
let vtCalls = 0;
let fnCalls = 0;
doc.startViewTransition = (fn) => {{ vtCalls += 1; return fn(); }};
withViewTransition(() => {{ fnCalls += 1; }});
assert.equal(vtCalls, 1);
assert.equal(fnCalls, 1);

globalThis.window.matchMedia = () => ({{ matches: true }});
withViewTransition(() => {{ fnCalls += 1; }});
assert.equal(vtCalls, 1); // skipped under prefers-reduced-motion
assert.equal(fnCalls, 2);

console.log("a11y_harness_ok");
"""
    proc = subprocess.run(
        [NODE_BIN, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node a11y harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "a11y_harness_ok" in proc.stdout


# ---------------------------------------------------------------------------
# 2. Frontend exports & ARIA / keyboard wiring checks
# ---------------------------------------------------------------------------


def test_frontend_a11y_exports_and_wiring():
    a11y_js = (WEB_DIR / "a11y.js").read_text(encoding="utf-8")
    widgets_js = (WEB_DIR / "widgets.js").read_text(encoding="utf-8")
    table_js = (WEB_DIR / "table.js").read_text(encoding="utf-8")
    app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")

    for export_name in ("attachRovingFocus", "createFocusScope", "withViewTransition"):
        assert f"export function {export_name}" in a11y_js

    # The multiselect confines focus to its open list; tabs support arrow keys.
    assert "createFocusScope" in widgets_js

    # table.js wires toolbar role & roving focus without breaking <input type="search">
    assert 'from "./a11y.js"' in table_js
    assert 'role: "toolbar"' in table_js
    assert "attachRovingFocus" in table_js

    # app.js wires tabs (tablist/tab/tabpanel + roving)
    assert 'from "./a11y.js"' in app_js
    assert 'role: "tablist"' in app_js
    assert 'role: "tab"' in app_js
    assert '"tabpanel"' in app_js
    assert "attachRovingFocus" in app_js
    # Theme changes are immediate; check_design.py checks the first frame.
    assert 'document.getElementById("theme").addEventListener("click"' in app_js


# ---------------------------------------------------------------------------
# 3. Baseline Modern CSS (@container, @starting-style, ::view-transition, OKLCH)
# ---------------------------------------------------------------------------


def test_style_css_modern_baseline_and_ratchet_invariants():
    css = STYLE_CSS.read_text(encoding="utf-8")

    # Parallel session @property declarations preserved intact
    assert '@property --pal-span { syntax: "*"; inherits: false; }' in css
    assert '@property --pal-grid-min { syntax: "*"; inherits: false; }' in css

    # Baseline modern CSS primitives present
    assert "container-type: inline-size;" in css
    assert "container-name: pal-card;" in css
    assert "container-name: pal-cell;" in css
    assert "@container pal-cell (max-width: 260px)" in css
    assert "@container pal-card (max-width: 340px)" in css
    assert "@starting-style" in css
    assert "::view-transition-old(root)" in css
    assert "::view-transition-new(root)" in css
    assert "@supports (color: oklch(0% 0 0))" in css

    # Reduced motion disables view transitions without introducing a 4th !important
    assert "prefers-reduced-motion: reduce" in css
    assert "::view-transition-old(*)" in css
    assert _count_css_important(css) <= 3


# ---------------------------------------------------------------------------
# 4. Python Design System: oklch_ramp, Theme.oklch_tokens, Theme.to_css, WCAG
# ---------------------------------------------------------------------------


def test_oklch_ramp_valid_css_and_bounds_validation():
    ramp = oklch_ramp(45.0)
    assert list(ramp.keys()) == ["50", "200", "500", "700", "900"]
    lightnesses: list[float] = []
    for step, value in ramp.items():
        assert _OKLCH_CSS_RE.match(value), f"Step {step} invalid OKLCH CSS: {value!r}"
        l_str = value.removeprefix("oklch(").split("%", 1)[0]
        lightnesses.append(float(l_str))
    assert lightnesses == sorted(lightnesses, reverse=True)

    # Edge bounds accepted
    zero_chroma = oklch_ramp(0, 0.0)
    assert zero_chroma["500"] == "oklch(60% 0 0)"
    max_bounds = oklch_ramp(360.0, 0.4)
    assert _OKLCH_CSS_RE.match(max_bounds["500"])

    # Invalid hue/chroma rejected with ValueError
    for bad_hue in (-1.0, 360.1, float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            oklch_ramp(bad_hue)  # type: ignore[arg-type]
    for bad_chroma in (-0.01, 0.41, float("nan"), float("inf"), False):
        with pytest.raises(ValueError):
            oklch_ramp(120.0, bad_chroma)  # type: ignore[arg-type]


def test_theme_oklch_tokens_to_css_and_builtin_wcag_contrast():
    ramp = oklch_ramp(45.0, chroma=0.14)
    custom = Theme(
        name="oklch_demo",
        tokens={"--pal-accent": "#B43E28", "--pal-on-accent": "#FFFFFF"},
        oklch_tokens={
            "--pal-accent": ramp["700"],
            "--pal-series-1": ramp["500"],
        },
    )
    css = custom.to_css()
    assert css.startswith("@layer palier.theme {")
    assert "@supports (color: oklch(0% 0 0))" in css
    assert f"--pal-accent: {ramp['700']};" in css
    assert f"--pal-series-1: {ramp['500']};" in css

    payload = theme_to_payload(custom)
    assert "@supports (color: oklch(0% 0 0))" in payload["css"]
    assert set(payload.keys()) == {
        "name",
        "tokens",
        "dark_tokens",
        "css",
        "brand_title",
        "hide_chrome",
        "sidebar_mode",
    }

    # Unknown or unsafe oklch_tokens are rejected
    with pytest.raises(PalierError):
        Theme(name="bad_tok", oklch_tokens={"--unknown": ramp["500"]})
    with pytest.raises(PalierError):
        Theme(name="bad_val", oklch_tokens={"--pal-accent": "oklch(50% 0.1 45); } body { color: red"})

    # All 3 built-in themes continue to pass WCAG 2.1 in light AND dark modes
    for preset in (themes.DEFAULT, themes.CONTRAST, themes.EDITORIAL):
        assert preset.check_contrast() == [], f"{preset.name} failed contrast: {preset.check_contrast()}"
