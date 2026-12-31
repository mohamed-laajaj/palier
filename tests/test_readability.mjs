// Readability and contrast contract tests for Markdown colors (PAL-066).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const domSource = readFileSync(join(here, "../server/web/dom.js"), "utf8");

function parseHex(hex) {
  const d = hex.replace("#", "");
  return [0, 2, 4].map(i => parseInt(d.slice(i, i + 2), 16));
}
function parseRgba(str) {
  const m = str.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([0-9.]+))?\)/);
  assert.ok(m, `Expected rgba(): ${str}`);
  return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])];
}
function blend([fr, fg, fb, a], [br, bg, bb]) {
  return [fr * a + br * (1 - a), fg * a + bg * (1 - a), fb * a + bb * (1 - a)];
}
function lum(rgb) {
  const ch = v => {
    const s = v / 255;
    return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * ch(rgb[0]) + 0.7152 * ch(rgb[1]) + 0.0722 * ch(rgb[2]);
}
function ratio(fg, bg) {
  const [hi, lo] = [lum(fg), lum(bg)].sort((a, b) => b - a);
  return (hi + 0.05) / (lo + 0.05);
}
function lightDark(expr) {
  const m = expr.match(/light-dark\((rgba?\([^)]+\)|[^,]+),\s*(.+)\)$/);
  assert.ok(m, `Expected light-dark(): ${expr}`);
  return [m[1].trim(), m[2].trim()];
}

const fgBlock = domSource.match(/const MD_COLORS = \{([\s\S]*?)\};/)?.[1];
const bgBlock = domSource.match(/const MD_BG_COLORS = \{([\s\S]*?)\};/)?.[1];
assert.ok(fgBlock && bgBlock);

const extract = block => Object.fromEntries([...block.matchAll(/(\w+):\s*"([^"]+)"/g)].map(m => [m[1], m[2]]));
const fgMap = extract(fgBlock);
const bgMap = extract(bgBlock);
const surfaces = { light: [parseHex("#ffffff"), parseHex("#fbf9f5")], dark: [parseHex("#121a28"), parseHex("#211e1b")] };

for (const name of ["red", "orange", "yellow", "green", "blue", "violet", "gray", "grey"]) {
  const [lfg, dfg] = lightDark(fgMap[name]);
  const [lbg, dbg] = lightDark(bgMap[name]);
  for (const [mode, fgHex, bgExpr] of [["light", lfg, lbg], ["dark", dfg, dbg]]) {
    const fgRgb = parseHex(fgHex);
    for (const surface of surfaces[mode]) {
      assert.ok(ratio(fgRgb, surface) >= 4.5, `${name} ${mode} plain contrast < 4.5`);
      const badgeBg = blend(parseRgba(bgExpr), surface);
      assert.ok(ratio(fgRgb, badgeBg) >= 4.5, `${name} ${mode} badge contrast < 4.5`);
    }
  }
}

console.log("test_readability.mjs: OK");
