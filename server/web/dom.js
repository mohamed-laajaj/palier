// Small DOM helpers. Text always goes through text nodes, never through HTML.

export const french = () => (document.documentElement?.dataset?.locale || "en").split("-")[0] === "fr";

// A transient reading cursor, scoped to a single chart identity. No wire event,
// no selection, and no association just because two columns have the same name.
const previews = new Map();
export function categoryPreview(id, paint) {
  const group = previews.get(id) ?? { views: new Set(), owner: null, value: null };
  previews.set(id, group);
  group.views.add(paint);
  function show(value) {
    if (value == null && group.owner !== paint) return;
    group.owner = value == null ? null : paint;
    if (group.value === value) return;
    group.value = value;
    for (const draw of group.views) draw(value);
  }
  return {
    show, repaint: () => paint(group.value),
    close() {
      group.views.delete(paint);
      show(null);
      if (!group.views.size) previews.delete(id);
    },
  };
}

export function h(tag, attrs = {}, ...children) {
  const svg = SVG_TAGS.has(tag);
  const node = svg ? document.createElementNS("http://www.w3.org/2000/svg", tag) : document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (name === "style") {
      for (const [k, v] of Object.entries(value)) {
        if (k.startsWith("--")) node.style.setProperty(k, v);
        else node.style[k] = v;
      }
    }
    else if (name === "value" || name === "checked" || name === "disabled") node[name] = value;
    else node.setAttribute(name, value === true ? "" : value);
  }
  node.append(...children.flat().filter((c) => c !== null && c !== undefined));
  return node;
}

const SVG_TAGS = new Set(["svg", "g", "path", "line", "rect", "circle", "text", "defs", "linearGradient", "stop"]);

const SHORTCODES = {
  earth_americas: "🌎", earth_africa: "🌍", earth_asia: "🌏", globe_with_meridians: "🌐",
  chart_with_upwards_trend: "📈", chart_with_downwards_trend: "📉", bar_chart: "📊",
  sparkles: "✨", rocket: "🚀", fire: "🔥", warning: "⚠️", bulb: "💡", memo: "📝",
  mag: "🔍", white_check_mark: "✅", x: "❌", info: "ℹ️", star: "⭐", sunny: "☀️",
  cloud: "☁️", rain_cloud: "🌧️", umbrella: "☔", snowflake: "❄️", thermometer: "🌡️",
};

const MD_COLORS = {
  red: "light-dark(#c4221b, #ff9b93)",
  orange: "light-dark(#a84b00, #ffaa5c)",
  yellow: "light-dark(#7d5a00, #e8c254)",
  green: "light-dark(#126b2e, #6fd68f)",
  blue: "light-dark(#155bb8, #89baff)",
  violet: "light-dark(#8a2c62, #e899c8)",
  gray: "light-dark(#59606d, #bac3d1)",
  grey: "light-dark(#59606d, #bac3d1)",
  primary: "var(--accent, light-dark(#2f60b2, #98beff))",
};
const MD_BG_COLORS = {
  red: "light-dark(rgba(217,48,37,0.14), rgba(217,48,37,0.22))",
  orange: "light-dark(rgba(241,110,0,0.14), rgba(241,110,0,0.22))",
  yellow: "light-dark(rgba(184,134,11,0.16), rgba(184,134,11,0.22))",
  green: "light-dark(rgba(24,128,56,0.14), rgba(24,128,56,0.22))",
  blue: "light-dark(rgba(26,115,232,0.14), rgba(26,115,232,0.22))",
  violet: "light-dark(rgba(138,44,98,0.14), rgba(138,44,98,0.22))",
  gray: "light-dark(rgba(107,114,128,0.16), rgba(107,114,128,0.22))",
  grey: "light-dark(rgba(107,114,128,0.16), rgba(107,114,128,0.22))",
  primary: "color-mix(in srgb, var(--accent, light-dark(#2f60b2, #98beff)) 14%, transparent)",
};

const MD_COLOR_START = /^:(red|orange|yellow|green|blue|violet|gray|grey|primary|rainbow)(-background)?\[/;
const MD_SHORTCODE = /^:[a-z0-9_+-]+:/;
const WORD_CHAR = /[A-Za-z0-9_]/;

function scanDest(text, openParen) {
  if (openParen >= text.length || text[openParen] !== "(") return -1;
  let inner = 0;
  for (let i = openParen + 1; i < text.length; i++) {
    const ch = text[i];
    if (/\s/.test(ch)) return -1;
    if (ch === "(") {
      if (inner > 0) return -1;
      inner = 1;
    } else if (ch === ")") {
      if (inner === 0) return i > openParen + 1 ? i : -1;
      inner = 0;
    }
  }
  return -1;
}

function safeLink(url) {
  try {
    return ["http:", "https:", "mailto:"].includes(new URL(url, location.href).protocol);
  } catch {
    return false;
  }
}

export function inline(text, images = true, depth = 0) {
  if (depth >= 12) return [text];
  const nested = value => inline(value, images, depth + 1);
  const out = [];
  const n = text.length;
  const noClose = new Set();
  let plainStart = 0;
  const flush = end => { if (end > plainStart) out.push(text.slice(plainStart, end)); };
  const findClose = (delim, from) => {
    if (noClose.has(delim)) return -1;
    const pos = text.indexOf(delim, from);
    if (pos < 0) noClose.add(delim);
    return pos;
  };
  for (let i = 0; i < n; ) {
    const ch = text[i];
    if (ch === "`") {
      const end = findClose("`", i + 1);
      if (end > i + 1) {
        flush(i);
        out.push(h("code", {}, text.slice(i + 1, end)));
        i = plainStart = end + 1;
        continue;
      }
    } else if (ch === "*") {
      if (text[i + 1] === "*") {
        const end = findClose("**", i + 2);
        if (end > i + 2 && !text.slice(i + 2, end).includes("*")) {
          flush(i);
          out.push(h("strong", {}, ...nested(text.slice(i + 2, end))));
          i = plainStart = end + 2;
          continue;
        }
      }
      if (i + 1 < n && text[i + 1] !== "*" && !/\s/.test(text[i + 1])) {
        const end = findClose("*", i + 1);
        if (end > i + 1) {
          flush(i);
          out.push(h("em", {}, ...nested(text.slice(i + 1, end))));
          i = plainStart = end + 1;
          continue;
        }
      }
    } else if (ch === "_") {
      if (i === 0 || !WORD_CHAR.test(text[i - 1])) {
        if (text[i + 1] === "_" && i + 2 < n && text[i + 2] !== "_" && !/\s/.test(text[i + 2])) {
          const end = findClose("__", i + 2);
          if (end > i + 2 && !text.slice(i + 2, end).includes("_") && (end + 2 === n || !WORD_CHAR.test(text[end + 2]))) {
            flush(i);
            out.push(h("strong", {}, ...nested(text.slice(i + 2, end))));
            i = plainStart = end + 2;
            continue;
          }
        }
        if (i + 1 < n && text[i + 1] !== "_" && !/\s/.test(text[i + 1])) {
          const end = findClose("_", i + 1);
          if (end > i + 1 && (end + 1 === n || !WORD_CHAR.test(text[end + 1]))) {
            flush(i);
            out.push(h("em", {}, ...nested(text.slice(i + 1, end))));
            i = plainStart = end + 1;
            continue;
          }
        }
      }
    } else if (ch === "~" && text[i + 1] === "~") {
      const end = findClose("~~", i + 2);
      if (end > i + 2 && !text.slice(i + 2, end).includes("~")) {
        flush(i);
        out.push(h("del", {}, ...nested(text.slice(i + 2, end))));
        i = plainStart = end + 2;
        continue;
      }
    } else if (ch === "!" && text[i + 1] === "[") {
      const closeB = findClose("]", i + 2);
      if (closeB >= i + 2 && text[closeB + 1] === "(") {
        const closeP = scanDest(text, closeB + 1);
        if (closeP > 0) {
          flush(i);
          const alt = text.slice(i + 2, closeB);
          const url = text.slice(closeB + 2, closeP);
          out.push(images && safeLink(url) ? h("img", { src: url, alt, class: "md-img", loading: "lazy" }) : alt);
          i = plainStart = closeP + 1;
          continue;
        }
      }
    } else if (ch === "[") {
      const closeB = findClose("]", i + 1);
      if (closeB > i + 1 && text[closeB + 1] === "(") {
        const closeP = scanDest(text, closeB + 1);
        if (closeP > 0) {
          flush(i);
          const label = text.slice(i + 1, closeB);
          const url = text.slice(closeB + 2, closeP);
          if (!images && !/^https?:\/\//i.test(url)) out.push(label);
          else if (url.startsWith("#")) out.push(h("a", { href: url }, label));
          else out.push(safeLink(url) ? h("a", { href: url, target: "_blank", rel: "noreferrer" }, label) : label);
          i = plainStart = closeP + 1;
          continue;
        }
      }
    } else if (ch === ":") {
      const tail = text.slice(i);
      const cm = MD_COLOR_START.exec(tail);
      if (cm) {
        const bodyStart = i + cm[0].length;
        const closeB = findClose("]", bodyStart);
        if (closeB > bodyStart) {
          flush(i);
          const [, cname, isBg] = cm;
          const body = text.slice(bodyStart, closeB);
          if (cname === "rainbow") {
            out.push(h("span", { class: isBg ? "md-badge md-rainbow-bg" : "md-rainbow" }, ...nested(body)));
          } else {
            const style = isBg
              ? { background: MD_BG_COLORS[cname], color: MD_COLORS[cname], padding: "0 4px", borderRadius: "4px" }
              : { color: MD_COLORS[cname] };
            out.push(h("span", { class: isBg ? "md-badge" : "md-color", style }, ...nested(body)));
          }
          i = plainStart = closeB + 1;
          continue;
        }
      }
      const sm = MD_SHORTCODE.exec(tail);
      if (sm) {
        flush(i);
        const token = sm[0];
        const glyph = SHORTCODES[token.slice(1, -1)];
        out.push(glyph ?? token);
        i = plainStart = i + token.length;
        continue;
      }
    } else if (ch === "$" && i + 1 < n && !/\s/.test(text[i + 1])) {
      const end = findClose("$", i + 1);
      if (end > i + 1 && !text.slice(i + 1, end).includes("\n") && !/\s/.test(text[end - 1])) {
        flush(i);
        out.push(h("span", { class: "md-math" }, text.slice(i + 1, end)));
        i = plainStart = end + 1;
        continue;
      }
    }
    i++;
  }
  flush(n);
  return out;
}

export function splitTableRow(line) {
  let trimmed = line.trim();
  if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
  if (trimmed.endsWith("|")) trimmed = trimmed.slice(0, -1);
  return trimmed.split("|").map((c) => c.trim());
}

export function isTableSep(line) {
  const cells = splitTableRow(line);
  return cells.length >= 1 && cells.every((c) => /^:?-{1,}:?$/.test(c));
}

export function colAlign(cell) {
  if (cell.startsWith(":") && cell.endsWith(":")) return "center";
  if (cell.endsWith(":")) return "right";
  return null;
}

/** The useful part of Markdown: headings, tables, lists, quotes, code, colors, inline marks. */
export function markdown(source) {
  const out = [];
  const lines = source.split("\n");
  for (let i = 0; i < lines.length; ) {
    const line = lines[i];
    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    const item = /^\s*(?:[-*]|(\d{1,9})\.)\s+/;
    if (!line.trim()) {
      i++;
    } else if (line.startsWith("```")) {
      const end = lines.findIndex((l, j) => j > i && l.startsWith("```"));
      const stop = end < 0 ? lines.length : end;
      out.push(h("pre", {}, h("code", {}, lines.slice(i + 1, stop).join("\n"))));
      i = stop + 1;
    } else if (heading) {
      out.push(h(`h${Math.min(6, heading[1].length)}`, {}, ...inline(heading[2])));
      i++;
    } else if (/^(-{3,}|\*{3,})$/.test(line.trim())) {
      out.push(h("hr"));
      i++;
    } else if (line.includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1])) {
      const headers = splitTableRow(line);
      const aligns = splitTableRow(lines[i + 1]).map(colAlign);
      const thead = h("thead", {}, h("tr", {}, ...headers.map((c, idx) =>
        h("th", aligns[idx] ? { scope: "col", style: { textAlign: aligns[idx] } } : { scope: "col" }, ...inline(c)))));
      const tbody = h("tbody");
      i += 2;
      for (; i < lines.length && lines[i].trim() && lines[i].includes("|"); i++) {
        const cells = splitTableRow(lines[i]);
        tbody.append(h("tr", {}, ...headers.map((_, idx) =>
          h("td", aligns[idx] ? { style: { textAlign: aligns[idx] } } : {}, ...inline(cells[idx] ?? "")))));
      }
      out.push(h("table", { class: "md-table" }, thead, tbody));
    } else if (item.test(line)) {
      const ordMatch = line.match(item)[1];
      const startNum = ordMatch ? Number(ordMatch) : null;
      const list = h(ordMatch ? "ol" : "ul", startNum && startNum !== 1 ? { start: String(startNum) } : {});
      for (; i < lines.length && item.test(lines[i]) && Boolean(lines[i].match(item)[1]) === Boolean(ordMatch); i++) {
        const text = lines[i].replace(item, "");
        const task = text.match(/^\[([ xX])\]\s+(.*)$/);
        if (task) {
          const done = task[1].toLowerCase() === "x";
          list.append(h("li", { class: "md-task" },
            h("input", {
              type: "checkbox",
              checked: done,
              disabled: true,
              "aria-label": done ? (french() ? "Terminé" : "Done") : (french() ? "À faire" : "To do"),
            }),
            " ",
            ...inline(task[2])));
        } else {
          list.append(h("li", {}, ...inline(text)));
        }
      }
      out.push(list);
    } else {
      const quote = line.startsWith(">");
      const block = [];
      for (
        ;
        i < lines.length && lines[i].trim() && lines[i].startsWith(">") === quote && !item.test(lines[i])
        && !lines[i].startsWith("```")
        && !/^(#{1,6})\s+/.test(lines[i])
        && !/^(-{3,}|\*{3,})$/.test(lines[i].trim())
        && !(lines[i].includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1]));
        i++
      ) {
        block.push(lines[i].replace(/^>\s?/, ""));
      }
      out.push(h(quote ? "blockquote" : "p", {}, ...inline(block.join("\n"))));
    }
  }
  return out;
}

export const numberLocale = () => document.documentElement.dataset.numbers || (french() ? "fr-FR" : "en-US");

// Keep every digit (including decimal trailing zeroes and integral values above
// 2**53). Authored strings, dates, IDs and explicit Python formats are opaque.
export function metricNumber({value, number_kind}, locale = numberLocale()) {
  if (!locale || !number_kind || value === "—") return value;
  const euros = number_kind === "EUR";
  const usd = number_kind === "USD";
  const gbp = number_kind === "GBP";
  const pct = number_kind === "percent";
  let raw = value;
  if (euros) raw = value.replace(/[\u202f\u00a0 ]/g, "").replace("€", "").replace(",", ".");
  else if (usd && value.startsWith("$")) raw = value.slice(1);
  else if (gbp && value.startsWith("£")) raw = value.slice(1);
  else if (pct && value.endsWith("%")) raw = value.slice(0, -1).trim();
  if (!/^-?\d+(\.\d+)?$/.test(raw)) return value;
  const [whole, fraction] = raw.split(".");
  const fr = locale === "fr-FR";
  const formatted = whole.replace(/\B(?=(\d{3})+(?!\d))/g, fr ? "\u202f" : ",") +
    (fraction ? (fr ? "," : ".") + fraction : "");
  if (euros) return formatted + "\u00a0€";
  if (usd) return "$" + formatted;
  if (gbp) return "£" + formatted;
  if (pct) return formatted + (fr ? "\u00a0%" : "%");
  return formatted;
}

// Match _delta_html: a following comparison or exponent is not part of the change.
const LEADING_DELTA = /^([-+−])?\s*(\d+(?:\s\d{3}(?!\d)|[.,:]\d+|\s*(?:d|j|h|min)\s*\d+)*)/;

export function metricDelta({ delta, delta_color }) {
  const text = delta == null ? "" : String(delta).trim();
  const match = LEADING_DELTA.exec(text);
  if (!match || !/[1-9]/.test(match[2])) return { text, tone: "neutral" };
  const falling = match[1] === "-" || match[1] === "−";
  const tone = delta_color === "off" ? "neutral" : falling === (delta_color === "inverse") ? "good" : "bad";
  return { text: `${falling ? "↓" : "↑"} ${text.replace(/^[-+−]\s*/, "")}`, tone };
}

export const number = (value, digits = 2) =>
  new Intl.NumberFormat(numberLocale(),
    { maximumFractionDigits: digits }).format(value).replace(/\u202f/g, "\u00a0");

/** The color a CSS variable stands for right now, for libraries that cannot read variables. */
export function color(variable) {
  const probe = h("i", { hidden: true, style: { color: `var(${variable})` } });
  document.body.append(probe);
  const value = getComputedStyle(probe).color;
  probe.remove();
  return value;
}
