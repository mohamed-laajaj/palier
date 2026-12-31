// Shared SVG client for live views and offline snapshots.
import { analytical, analysisPlot } from "./analysis.js";
import { chartDownload } from "./chart_tools.js";
import { categoryPreview, french, h, number, numberLocale } from "./dom.js";
import { dateGrain } from "./layout.js";

const PAD = { top: 20, right: 16, bottom: 30, left: 44 };
const PALETTE_SIZE = 8;
const LETTER = 7.6; // width of an average letter, in pixels, at the chart's text size

function charUnits(ch) {
  const cp = ch.codePointAt(0);
  if (cp >= 0x1100 && (cp <= 0x115f || cp >= 0x2e80)) return 1.9;
  if (ch === "W" || ch === "M" || ch === "—") return 1.65;
  if (ch === "w" || ch === "m") return 1.45;
  if (ch >= "A" && ch <= "Z") return 1.3;
  if ("iljtfrI1.,:;!".includes(ch)) return 0.55;
  if (ch === " " || ch === "-") return 0.7;
  if (cp >= 0xc0) return 1.05;
  return 1.0;
}
function textWidth(text) {
  let u = 0;
  for (const ch of String(text)) u += charUnits(ch);
  return u * LETTER;
}
function clipToWidth(text, maxPx) {
  const full = String(text);
  if (textWidth(full) <= maxPx) return { text: full, clipped: false };
  const budget = Math.max(0, maxPx - textWidth("…"));
  let used = 0;
  let out = "";
  for (const ch of full) {
    const w = charUnits(ch) * LETTER;
    if (used + w > budget) break;
    out += ch;
    used += w;
  }
  return { text: (out || full.slice(0, 1)) + "…", clipped: true };
}
const LINE = 15; // the least distance between two labels, one above the other
const MAX_NAMED = 6; // more names than this at the end of the lines would not be read
const locale = () => document.documentElement.dataset.locale || "en";

// Link only equal, ordered domains. Replacing the data cannot silently
// reinterpret a window as an unrelated set of business identities.
const groups = new Map();
export function linkZoom(props, changed) {
  const name = JSON.stringify([props.zoom_group, props.x]);
  const group = groups.get(name) || { listeners:new Set(), from:0, to:props.x.length - 1 };
  groups.set(name, group);
  group.listeners.add(changed);
  return {
    sync() { changed(group.from, group.to); },
    set(from, to) {
      if (![from,to].every(Number.isInteger) || from < 0 || from > to || to >= props.x.length) return;
      group.from = from;
      group.to = to;
      for (const draw of group.listeners) draw(from, to);
    },
    close() {
      group.listeners.delete(changed);
      if (!group.listeners.size) groups.delete(name);
    },
  };
}

export function zoomed(props, from, to) {
  const slice = xs => xs.slice(from, to + 1);
  const breaks = props.breaks?.filter(i => i > from && i <= to).map(i => i - from);
  return {...props, ...(breaks && { breaks }), x:slice(props.x), ...(props.point_keys && {point_keys:slice(props.point_keys)}), ...(props.sizes && {sizes:slice(props.sizes)}), series:props.series.map(s => ({
    ...s, values:slice(s.values), ...(s.raw && {raw:slice(s.raw)}), ...(s.lows && {lows:slice(s.lows)}),
  }))};
}

export function sparkline({chart_data: data, chart_type: type}) {
  const values = data?.filter(Number.isFinite);
  if (!values?.length) return null;
  const bars = type === "bar";
  const baseline = bars || type === "area" ? 0 : values[0];
  let low = baseline, high = baseline;
  for (const value of values) {
    low = Math.min(low, value);
    high = Math.max(high, value);
  }
  const y = v => high === low ? 16 : 30 - 28 * (v - low) / (high - low);
  const step = 120 / (bars ? values.length : Math.max(1, values.length - 1));
  const svg = h("svg", {class: "metric-trend", viewBox: "0 0 120 32", preserveAspectRatio: "none",
    role: "img", "aria-label": values.join(", ")});
  if (bars) {
    const path = values.map((v, i) => "M" + (i + .5) * step + " " + y(0) + "V" + y(v)).join("");
    svg.append(h("path", {d:path, stroke:"currentColor", "stroke-width":step * .75}));
  } else if (values.length === 1) {
    svg.append(h("circle", {cx:60, cy:y(values[0]), r:2, fill:"currentColor"}));
  } else {
    const path = "M" + values.map((v, i) => i * step + " " + y(v)).join("L");
    if (type === "area") svg.append(h("path", {d:path + "V" + y(0) + "H0Z", fill:"currentColor", opacity:.16}));
    svg.append(h("path", {d:path, fill:"none", stroke:"currentColor", "stroke-width":2,
      "stroke-linejoin":"round", "vector-effect":"non-scaling-stroke"}));
  }
  return svg;
}

export function chart(props, ctx) {
  const title = h("span");
  const titleEl = h("div", { class: "chart-title", hidden: true }, title);
  const legend = h("div", { class: "legend" });
  const plot = h("div", { class: "plot" });
  const data = h("div", { class: "chart-data", hidden: true, tabindex: "0" });
  const labels = french() ? ["Données", "Graphique"] : ["Data", "Chart"];
  const toggle = h("button", { type: "button", class: "quiet", "aria-expanded": "false", onclick: () => flip() }, labels[0]);
  // Only offer the alternative scale when the automatic line domain omits
  // zero. It changes neither the data window nor the selected observation.
  const zero = h("input", { type: "checkbox", onchange: () => draw() });
  const origin = h("label", { class: "chart-origin", hidden: true }, zero, french() ? "Inclure zéro" : "Include zero");
  const empty = h("p", { class: "chart-empty", hidden: true }, french() ? "Aucune donnée sur ce périmètre." : "No data for these filters.");
  const note = h("figcaption", { class: "muted", hidden: true });
  const actions = h("div", {class:"chart-actions"}, h("div", { class: "chart-bar" }, origin, toggle));
  const head = h("div", {class:"chart-head"}, titleEl, actions);
  const node = h("figure", { class: "chart" }, head, legend, plot, data, empty, note);
  const slots = new Map(); // series name -> color, kept when a filter hides other series
  const hidden = new Set();
  let full = colored(props, slots), frame = full, current = full, offset = 0, zoom, controls;

  // Persistent SVG layers: patched in place on slider/filter updates (no SVG teardown).
  const gridLayer = h("g", { class: "grid-layer" });
  const axisLayer = h("g", { class: "axis-layer" });
  const marksLayer = h("g", { class: "marks-layer" });
  const cursor = h("g", { class: "cursor" });
  const tip = h("div", { class: "tip", hidden: true });
  const svg = h("svg", { role: "img" }, gridLayer, axisLayer, marksLayer, cursor);
  const download = chartDownload(svg, () => {
    // A slide can leave the dashboard. Retain the filters that explain this chart,
    // but do not capture controls, transient hover state or unapplied criteria.
    const scope = [...titleEl.querySelectorAll(".pal-scope.applied")].map(el => el.title);
    if (active()) scope.push((current.point_label || current.x_label || (french() ? "Sélection" : "Selection")) +
      (french() ? " : " : ": ") + itemName(current, selected()));
    return {...current, scope, showLegend: multi() || current.reference != null};
  }, note);
  actions.append(download);
  let geom = null;
  let choice, choiceDomainSig = null, missingFilter;
  const multi = () => !analytical(frame.mark) && frame.series.length > 1;
  const reading = () => frame.mark === "line" && frame.series.length > 0 && frame.series.length <= PALETTE_SIZE;
  function showSeries() {
    const visible = frame.series.filter(s => !hidden.has(s.name));
    if (!visible.length || !multi()) hidden.clear();
    current = hidden.size ? {...frame, series: visible} : frame;
  }
  function toggleSeries(name, isolate) {
    if (isolate) {
      const restore = current.series.length === 1 && current.series[0].name === name;
      hidden.clear();
      if (!restore) for (const s of frame.series) if (s.name !== name) hidden.add(s.name);
    } else if (hidden.has(name)) hidden.delete(name);
    else if (current.series.length === 1) hidden.clear();
    else hidden.add(name);
    showSeries();
    const focus = document.activeElement?.closest(".series-toggle");
    draw();
    if (focus) [...node.querySelectorAll(".series-toggle")].find(el => el.dataset.series === name)?.focus({preventScroll:true});
  }
  function seriesButton(s, value) {
    const hint = french() ? "Clic : masquer ou afficher · Maj + clic : isoler ou rétablir" :
      "Click to show or hide · Shift + click to isolate or restore";
    return h("button", {type:"button", class:"series-toggle" + (s.reference ? " reference" : ""),
      "data-series":s.name, "aria-pressed":String(!hidden.has(s.name)), title:hint, "aria-description":hint,
      onclick:e => toggleSeries(s.name, e.shiftKey)},
      swatch(s.slot, s.color), s.name, value);
  }
  function drawLegend() {
    const focus = legend.contains(document.activeElement) ? document.activeElement.dataset.series : null;
    legend.replaceChildren(...(multi() && !reading() ? frame.series.map(s => seriesButton(s)) : []));
    if (focus) [...legend.children].find(el => el.dataset.series === focus)?.focus({preventScroll:true});
  }
  const selected = () => (current.value?.selection?.rows?.[0] ?? -1) - offset;
  const active = () => selected() >= 0 && selected() < current.x.length;
  // Looking at a value never publishes an intent. Only a click or explicit
  // keyboard confirmation commits a filter. The received selection is authoritative.
  const reader = pointReader(select, preview, seriesButton);
  const reach = h("span", { class: "chart-reach", hidden: true });
  node.addEventListener("focusin", event => ctx.preview?.(event.target.matches(".chart-selection, .chart-data button, [role=slider], input[type=range]")));
  node.addEventListener("focusout", () => ctx.preview?.(false));
  const linked = props.horizontal && props.selection_mode ? categoryPreview(ctx.id, value => {
    const index = value == null ? -1 : current.x.indexOf(value);
    for (const item of axisLayer.querySelectorAll(".preview")) item.classList.remove("preview");
    if (index >= 0) for (const item of axisLayer.querySelectorAll(`[data-at="${index}"]`)) item.classList.add("preview");
  }) : null;
  const clear = h("button", { class: "point-clear", type: "button", hidden: true, onclick: () => select(-1) });
  plot.before(h("div", { class: "point-bar" }, reader.node, clear));
  function preview(i) {
    if (!geom || plot.hidden || !Number.isFinite(geom.position(i))) return;
    const x = geom.position(i);
    cursor.replaceChildren(h("line", { x1: x, x2: x, y1: PAD.top, y2: geom.height - PAD.bottom }),
      ...current.series.filter(s => s.values[i] != null).map(s =>
        h("circle", { class: `dot s${s.slot}`, cx: x, cy: geom.y(s.values[i]), r: 4.5,
          ...(s.color ? { style: { fill: s.color } } : {}) })));
  }
  function select(index) {
    const sent = ctx.send({ data_version: current.data_version, selection: { rows: index < 0 ? [] : [index + offset] } });
    if (sent === false) options(); // Do not display a filter the server never received.
  }
  function options() {
    missingFilter?.remove();
    missingFilter = null;
    const lineFilter = reading() && current.selection_mode && (current.value?.selection?.rows?.length || current.missing_selection != null);
    if (!lineFilter && document.activeElement === clear) reader.focus();
    clear.hidden = !lineFilter;
    if (lineFilter) {
      const key = pointName(current.missing_selection ?? full.x[current.value?.selection?.rows[0]], full);
      clear.textContent = key + (current.missing_selection != null ? (french() ? " · aucune donnée" : " · no data") : "") + " ×";
      clear.setAttribute("aria-label", (french() ? "Retirer le filtre : " : "Clear filter: ") + key);
    }
    if (!current.selection_mode || reading()) {
      choice?.closest(".chart-filter").remove();
      choice = null;
      choiceDomainSig = null;
      return;
    }
    if (!choice) {
      choice = h("select", { class: "chart-selection", "aria-label": current.point_label || current.x_label || current.label || (french() ? "Sélection" : "Selection") });
      choice.addEventListener("change", () => select(Number(choice.value)));
      node.append(h("div", { class: "chart-filter" }, h("div", { class: "select" }, choice), reach));
      choiceDomainSig = null;
    }
    const selected = (current.value?.selection?.rows?.[0] ?? -1) - offset;
    const missing = current.missing_selection;
    const outside = missing != null || ((selected < 0 || selected >= current.x.length) && current.value?.selection?.rows?.length);
    const domainSig = JSON.stringify([current.data_version, offset, current.x.length, outside ? (missing ?? "__out__") : null]);
    if (domainSig !== choiceDomainSig) {
      choiceDomainSig = domainSig;
      choice.replaceChildren(h("option", { value: -1 }, french() ? "Tout afficher" : "Show all"),
        ...current.x.map((_, i) => h("option", { value: i }, itemName(current, i))));
      if (outside) choice.append(h("option", { value:-2, disabled:true },
        missing != null ? missing + (french() ? " · aucune donnée" : " · no data")
                        : french() ? "Sélection hors champ" : "Selection outside view"));
    }
    if (missing != null) {
      missingFilter = h("button", {
        type: "button", class: "chart-missing-filter",
        "aria-label": (french() ? "Retirer le filtre : " : "Clear filter: ") + missing,
        onclick: () => select(-1),
      }, (french() ? "Filtre : " : "Filter: ") + missing + " ×");
      plot.before(missingFilter);
    }
    choice.value = String(outside ? -2 : selected >= 0 ? selected : -1);
  }

  function setup() {
    zoom?.close();
    controls?.remove();
    zoom = controls = null;
    offset = 0;
    frame = full;
    showSeries();
    if (!full.zoom_group || full.x.length < 2) { options(); return; }
    const start = h("select", {"aria-label":french() ? "Début" : "From"});
    const end = h("select", {"aria-label":french() ? "Fin" : "To"});
    for (const select of [start, end]) {
      select.replaceChildren(...full.x.map((x, i) => h("option", {value:i}, label(x, full))));
    }
    const reset = h("button", {type:"button", class:"quiet", onclick:() => zoom.set(0, full.x.length-1)},
                    french() ? "Réinitialiser" : "Reset");
    start.onchange = () => zoom.set(+start.value, Math.max(+start.value, +end.value));
    end.onchange = () => zoom.set(Math.min(+start.value, +end.value), +end.value);
    controls = h("div", {class:"chart-zoom", role:"group", "aria-label":"Zoom"},
      h("div", {class:"select"}, start), "–", h("div", {class:"select"}, end), reset);
    node.append(controls);
    zoom = linkZoom(full, (from, to) => {
      start.value = String(from);
      end.value = String(to);
      offset = from;
      frame = zoomed(full, from, to);
      showSeries();
      options();
      draw();
    });
    zoom.sync();
  }
  setup();
  function nearest(event) {
    if (!geom || !current.x.length) return -1;
    const bounds = svg.getBoundingClientRect();
    const x = (event.clientX - bounds.left) * geom.width / bounds.width;
    const y = (event.clientY - bounds.top) * geom.height / bounds.height;
    if (geom.hit) return geom.hit(x, y);
    const at = geom.horizontal ? y : x;
    let distance = Infinity, best = -1;
    for (let i = 0; i < current.x.length; i++) {
      const diff = Math.abs(geom.position(i) - at);
      if (diff < distance) { best = i; distance = diff; }
    }
    // Inside a gap there is no value to select. Leave a small hit target
    // at either end rather than silently filtering on a distant day.
    if (distance > 10 && current.breaks?.some(i => geom.position(i - 1) < at && at < geom.position(i))) return -1;
    return best;
  }
  svg.addEventListener("click", event => {
    if (!choice && !reading()) return;
    const best = nearest(event);
    if (best < 0) return;
    if (reading()) reader.move(best);
    if (current.selection_mode) select(best === selected() ? -1 : best);
  });

  svg.addEventListener("pointermove", (event) => {
    const best = nearest(event);
    if (current.selection_mode) ctx.preview?.(best >= 0);
    linked?.show(best < 0 ? null : current.x[best]);
    if (best < 0) {
      if (reading()) reader.restore();
      else { tip.hidden = true; cursor.replaceChildren(); }
      return;
    }
    if (reading()) return reader.move(best, true);
    if (geom.boxes) {
      const b = geom.boxes[best];
      cursor.replaceChildren(h("rect", {class:"focus-cell", x:b.x + 1, y:b.y + 1, width:Math.max(1,b.w - 2), height:b.h - 2, rx:2}));
      tip.replaceChildren(h("strong", {}, itemName(current, best)), ...current.series.map(s =>
        h("div", {}, s.name, h("b", {}, formatValue(s, best, current)))));
      tip.hidden = false;
      const x = event.clientX - plot.getBoundingClientRect().left;
      const left = Math.max(0, Math.min(plot.clientWidth - tip.offsetWidth, x + 12));
      const top = b.y > tip.offsetHeight + 9 ? b.y - tip.offsetHeight - 8 : Math.min(b.y + b.h + 5, geom.height - tip.offsetHeight);
      Object.assign(tip.style, {left:(left + plot.scrollLeft) + "px", top:(current.mark === "histogram" || current.mark === "waterfall" ? 0 : top) + "px"});
      return;
    }
    if (geom.horizontal) {
      if (geom.direct && linked) return; // the value is already beside its bar
      hoverHorizontal(cursor, tip, current, best, geom.position(best), geom.width, geom.padLeft);
      return;
    }
    hover(cursor, tip, current, best, geom.position(best), geom.y, geom.height, geom.width);
  });
  svg.addEventListener("pointerleave", () => {
    ctx.preview?.(false);
    linked?.show(null);
    if (reading()) reader.restore();
    else { tip.hidden = true; cursor.replaceChildren(); }
  });
  plot.append(svg, tip);

  function flip() {
    const showData = data.hidden;
    data.hidden = !showData;
    plot.hidden = showData;
    draw();
  }

  function draw() {
    title.textContent = current.title || "";
    titleEl.hidden = !current.title && !current.filter_sources?.length;
    node.dataset.mark = current.mark;
    node.classList.toggle("linked", Boolean(current.selection_mode));
    const hasData = Boolean(current.x.length);
    note.textContent = current.population && french() ?
      `Échantillon : ${number(current.x.length)} sur ${number(current.population)} ${current.mark === "scatter" ? "observations" : "positions"}.` :
      current.notice || (current.excluded ? (french() ? "Valeurs exclues : " : "Excluded values: ") + number(current.excluded) : "");
    note.hidden = !note.textContent;
    plot.classList.toggle("pan", analytical(current.mark));
    empty.hidden = hasData;
    toggle.hidden = !hasData;
    toggle.textContent = data.hidden ? labels[0] : labels[1];
    toggle.setAttribute("aria-expanded", String(!data.hidden));
    toggle.setAttribute("aria-label", toggle.textContent + " · " + (current.title || describe(current)));
    if (!hasData) data.hidden = true;
    plot.hidden = !data.hidden || !hasData;
    download.hidden = plot.hidden;
    actions.hidden = !hasData;
    if (download.hidden) download.open = false;
    download.querySelector("summary").setAttribute("aria-label", (french() ? "Exporter : " : "Export: ") + (current.title || describe(current)));
    reader.node.hidden = !reading() || plot.hidden;
    const auto = !plot.hidden && current.mark === "line" && current.y_zero == null ? yRange(current) : null;
    origin.hidden = !auto || (auto.low <= 0 && auto.high >= 0);
    const range = !origin.hidden && zero.checked ? yRange({ ...current, y_zero: true }) : auto;
    if (plot.hidden) {
      geom = null;
      drawLegend();
      if (!data.hidden) drawData(data, current, current.selection_mode ? select : null, selected());
      return;
    }
    const width = plot.clientWidth;
    if (width > 0) geom = patchPlot(svg, gridLayer, axisLayer, marksLayer, cursor, tip, width, {
      ...current, selectedBar: choice ? Number(choice.value) : current.snapshot ? selected() : -1,
    }, range);
    if (reading()) reader.sync(current, active() ? selected() : -1, frame.series);
    linked?.repaint();
    drawLegend();
  }

  let roFrame = 0;
  const observer = new ResizeObserver(() => {
    if (roFrame) return;
    roFrame = requestAnimationFrame(() => {
      roFrame = 0;
      draw();
    });
  });
  observer.observe(plot);
  return {
    node,
    scopeHost: titleEl,
    formatNumbers: draw,
    describeReach(label) {
      if (reach.textContent !== label) reach.textContent = label;
      reach.hidden = !label;
      if (choice && label) choice.setAttribute("aria-description", label);
      else choice?.removeAttribute("aria-description");
    },
    selectionName: () => full.missing_selection ?? (full.value?.selection?.rows?.length
      ? itemName(full, full.value.selection.rows[0]) : null),
    update(next) {
      ctx.preview?.(false);
      linked?.show(null);
      const sameDomain = zoom && full.zoom_group === next.zoom_group &&
        JSON.stringify(full.x) === JSON.stringify(next.x);
      full = colored(next, slots);
      for (const name of hidden) if (!full.series.some(s => s.name === name)) hidden.delete(name);
      if (sameDomain) zoom.sync();
      else { setup(); draw(); }
    },
    destroy() { ctx.preview?.(false); linked?.close(); zoom?.close(); observer.disconnect(); if (roFrame) cancelAnimationFrame(roFrame); },
  };
}

function colored(props, slots) {
  // In a comparison, colour belongs to the role, not the month that fills it.
  if (props.reference != null) {
    return { ...props, series: props.series.map((s, i) => ({
      ...s, slot: props.series.length === 1 && s.name === props.reference ? 2 : i % PALETTE_SIZE + 1,
      reference: s.name === props.reference,
    })) };
  }
  const names = new Set(props.series.map((s) => s.name));
  if (slots.size + [...names].filter((n) => !slots.has(n)).length > PALETTE_SIZE) {
    for (const name of [...slots.keys()]) if (!names.has(name)) slots.delete(name);
  }
  const free = [1, 2, 3, 4, 5, 6, 7, 8].filter((slot) => ![...slots.values()].includes(slot));
  for (const name of names) if (!slots.has(name)) slots.set(name, free.shift() ?? (slots.size % PALETTE_SIZE) + 1);
  // A chart that has only ever had one series needs no color to name it: it is drawn in ink.
  const ink = names.size === 1 && slots.size === 1;
  return { ...props, series: props.series.map((s) => ({ ...s, slot: ink ? 0 : slots.get(s.name) })) };
}

/** Names at the end of the lines replace the legend when there is room for them. */
function namesAtEnds(props, width) {
  const series = props.series;
  const longest = series.reduce((most, s) => Math.max(most, s.name.length), 0);
  const fits = props.mark === "line" && series.length > 1 && props.series.length <= MAX_NAMED && longest <= 14 && width >= 420 && props.height - PAD.top - PAD.bottom >= (series.length - 1) * LINE;
  return fits && series.every((s) => s.values.at(-1) !== null && s.values.length) ? longest * LETTER + 18 : 0;
}

const swatch = (slot, color) => h("i", { class: `swatch s${slot}`, ...(color ? { style: { background: color } } : {}) });

/** One steady readout, even under a finger. The native range exposes real dates
 * and values to assistive technology; pointer exploration is not a live region. */
function pointReader(select, preview, seriesButton) {
  const fr = french();
  const value = h("strong"), date = h("span");
  const slider = h("input", { type: "range", class: "hidden-label", min: 0, step: 1 });
  const comparison = h("span", { class: "point-series", hidden: true });
  const readout = h("div", { class: "point-value" }, value, date, comparison, slider);
  let numbers = [];
  const arrow = (direction, name) => h("button", {
    class: direction < 0 ? "point-step back" : "point-step", type: "button", "aria-label": name,
    onclick: () => { move(retained + direction); slider.focus({ preventScroll: true }); },
  });
  const prev = arrow(-1, fr ? "Point précédent" : "Previous point");
  const next = arrow(1, fr ? "Point suivant" : "Next point");
  const confirm = h("button", { class: "point-apply", type: "button", onclick: commit });
  const node = h("div", { class: "point-reader", hidden: true }, readout, prev, next, confirm);
  let chart, retained = -1, shown = -1, selection = -1;
  function move(i, transient = false) {
    if (!chart || i < 0 || i >= chart.x.length) return;
    if (!transient) retained = i;
    if (i === shown) return;
    shown = i;
    const name = pointName(chart.x[i], chart);
    const values = chart.series.map(s => formatValue(s, i, chart));
    if (numbers.length) numbers.forEach(({el, s}) => { el.textContent = chart.series.includes(s) ? " " + formatValue(s, i, chart) : ""; });
    else value.textContent = values[0];
    date.textContent = name;
    slider.value = String(i);
    const spoken = numbers.length ? values.map((v, k) => chart.series[k].name + " : " + v).join(", ") : values[0];
    slider.setAttribute("aria-valuetext", name + " · " + spoken);
    prev.disabled = i === 0;
    next.disabled = i === chart.x.length - 1;
    node.classList.toggle("on-selection", i === selection);
    confirm.textContent = i === selection ? (fr ? "Retirer" : "Clear") : (fr ? "Filtrer" : "Filter");
    const action = i === selection ? (fr ? "Retirer le filtre : " : "Clear filter: ") : confirm.textContent + " · ";
    confirm.setAttribute("aria-label", action + name);
    preview(i);
  }
  function commit() {
    if (chart?.selection_mode) select(shown === selection ? -1 : shown);
  }
  function initialPoint() {
    if (selection >= 0) return selection;
    // Start on a comparable day, but keep the unmatched 31st accessible.
    if (chart.reference != null) {
      const paired = chart.x.findLastIndex((_, i) => chart.series.every(s => s.values[i] != null));
      if (paired >= 0) return paired;
    }
    return chart.x.length - 1;
  }
  slider.addEventListener("input", () => move(Number(slider.value)));
  slider.addEventListener("keydown", event => {
    if (event.key === "Enter") { event.preventDefault(); commit(); }
    if (event.key === "Escape") move(initialPoint());
  });
  return {
    node, move, restore: () => move(retained, true), focus: () => slider.focus({ preventScroll: true }),
    sync(props, picked, available) {
      const keep = retained >= 0 && retained < props.x.length &&
        (chart === props || (selection < 0 && picked < 0 && chart?.x[retained] === props.x[retained]));
      if (chart?.series !== props.series) {
        const multi = available.length > 1 || props.reference != null;
        value.hidden = multi;
        comparison.hidden = !multi;
        numbers = multi ? available.map(s => ({s, el:h("b")})) : [];
        comparison.replaceChildren(...numbers.map(({s, el}) => available.length > 1 ? seriesButton(s, el) :
          h("span", {class:s.reference ? "reference" : null}, swatch(s.slot, s.color), s.name, el)));
      }
      chart = props;
      selection = picked;
      shown = -1;
      slider.max = String(props.x.length - 1);
      slider.setAttribute("aria-label", props.title || describe(props));
      confirm.hidden = !props.selection_mode;
      move(keep ? retained : initialPoint());
    },
  };
}

function drawData(target, props, select, picked) {
  const LIMIT = 500;
  const focusIndex = [...target.querySelectorAll("button")].indexOf(document.activeElement);
  const head = h("tr", {}, h("th", { scope: "col" }, props.point_label || props.x_label || "x"),
    ...(props.point_keys ? [h("th", {scope:"col"}, props.x_label)] : []),
    ...props.series.map((s) => h("th", { scope: "col" }, s.name)),
    props.sizes ? h("th", {scope:"col"}, props.size_label) : null);
  const body = props.x.slice(0, LIMIT).map((x, i) => {
    const name = itemName(props, i);
    const key = !select ? name : h("button", {
      type: "button", class: "quiet", "aria-pressed": String(i === picked),
      tabindex: i === (picked >= 0 && picked < LIMIT ? picked : 0) ? "0" : "-1",
      onclick: () => select(i === picked ? -1 : i),
    }, name);
    return h("tr", {}, h("th", { scope: "row" }, key),
      props.point_keys ? h("td", {}, label(x, props)) : null,
      ...props.series.map((s) => h("td", {}, formatValue(s, i, props))),
      props.sizes ? h("td", {}, fmt(props.sizes[i], {})) : null);
  });
  const more = props.x.length > LIMIT ? [h("p", { class: "muted" }, french()
    ? `${LIMIT} premiers points sur ${props.x.length}` : `First ${LIMIT} of ${props.x.length} points`)] : [];
  target.replaceChildren(h("table", {}, h("thead", {}, head), h("tbody", {}, ...body)), ...more);
  const buttons = [...target.querySelectorAll("button")];
  if (focusIndex >= 0) (buttons[focusIndex] || target).focus({ preventScroll: true });
  target.onkeydown = event => {
    const i = buttons.indexOf(event.target);
    if (i < 0) return;
    const dest = { ArrowUp: i-1, ArrowDown: i+1, Home: 0, End: buttons.length-1 }[event.key];
    if (dest === undefined) return;
    event.preventDefault();
    if (buttons[dest]) {
      buttons[i].tabIndex = -1;
      buttons[dest].tabIndex = 0;
      buttons[dest].focus();
    }
  };
}

function ticks(low, high, wanted) {
  const raw = (high - low) / Math.max(1, wanted);
  const power = 10 ** Math.floor(Math.log10(raw || 1));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * power).find((s) => s >= raw) ?? power;
  const out = [];
  // Adding a sub-ULP tick to a large offset would never advance.
  const start = Math.ceil(low / step) * step;
  for (let i = 0; i <= wanted + 1; i++) {
    const v = start + i * step;
    if (!Number.isFinite(v) || v > high + step * 1e-6) break;
    const value = Number(v.toPrecision(15));
    if (out.at(-1) !== value) out.push(value);
  }
  return { out, step };
}

function compact(value, largest, step = 0) {
  // Steps include 2.5 × 10^n. Distinct labels alone do not suffice:
  // the tick at 1 250 000 must read 1.25 M, not 1.3 M.
  const precision = unit => step > 0 ? Math.max(0, 1 + Math.ceil(Math.log10(unit) - Math.log10(step))) : 1;
  const plain = () => number(value, Math.min(12, Math.max(2, precision(1))));
  if (largest < 10_000) return plain();
  const abs = Math.abs(largest);
  const unit = abs >= 1e9 ? 1e9 : abs >= 1e6 ? 1e6 : 1e3;
  const needed = precision(unit);
  if (needed > 3) return plain();
  return new Intl.NumberFormat(numberLocale(), { notation: "compact", maximumFractionDigits: Math.max(1, needed) })
    .format(value)
    .replace(/\u202f/g, "\u00a0");
}

function fmt(value, props, largest, step = 0) {
  if (value == null) return "—";
  const axis = largest != null;
  const kind = props.y_format === "percent" ? "percent" : props.format || "";
  const fixed = kind.match(/\.([0-9])[%f]$/);
  const currency = {EUR:"€", USD:"$", GBP:"£"}[kind];
  const percent = kind === "percent" || kind.endsWith("%");
  const scaled = percent ? value * 100 : value;
  const decimals = fixed ? +fixed[1] : percent && !axis ? 1 : null;
  let text;
  // An authored precision formats readings, not an excuse to round a
  // graduation to another value (e.g. 3.75% must not label a tick as 3.8%).
  const exact = axis && fixed && Math.abs(largest) < 10000 && Math.abs(scaled - Number(scaled.toFixed(decimals))) < 1e-10;
  if (decimals != null && (!axis || exact)) text = new Intl.NumberFormat(numberLocale(),
    {minimumFractionDigits:decimals, maximumFractionDigits:decimals}).format(scaled);
  else if (axis) text = compact(scaled, largest * (percent ? 100 : 1), step * (percent ? 100 : 1));
  else text = number(scaled);
  if (percent) return text + (numberLocale()?.startsWith("fr") ? "\u00a0%" : "%");
  return text + (currency ? "\u00a0" + currency : "") + (props.unit ? "\u00a0" + props.unit : "");
}

const formatAxisY = (value, largest, props, step = 0) => fmt(value, props, largest, step);

function formatValue(series, i, props) {
  const v = series.values[i], lo = series.lows?.[i];
  if (series.raw?.[i] != null) return fmt(v, props) + " (" + fmt(series.raw[i], {...props, y_format:null}) + ")";
  return (lo == null ? "" : fmt(lo, props) + " – ") + fmt(v, props);
}

function itemName(props, i) {
  if (props.point_keys) return props.point_keys[i];
  if (props.mark !== "histogram") return label(props.x[i], props);
  const a = props.edges[i], b = props.edges[i + 1];
  if (a === b) return fmt(a, props.bin_style);
  const step = Math.abs(props.edges.at(-1) - props.edges[0]) / props.x.length;
  const digits = Math.max(2, Math.min(10, 1 - Math.floor(Math.log10(step))));
  const interval = v => props.bin_style.format ? fmt(v, props.bin_style)
    : number(v, digits) + (props.bin_style.unit ? "\u00a0" + props.bin_style.unit : "");
  const left = interval(a), right = interval(b);
  if (left === right) return props.x[i];
  return "[" + left + " ; " + right + (i === props.x.length - 1 ? "]" : "[");
}

const grains = new WeakMap(); // read once per chart, not once per label

function grain(props) {
  if (!grains.has(props.x)) grains.set(props.x, dateGrain(props.x));
  return grains.get(props.x);
}

function pointName(x, props) {
  const prefix = props.x_kind === "number" && props.x_label ? props.x_label + " " : "";
  return prefix + label(x, props);
}

function label(x, props) {
  if (x === null) return "—";
  if (props.x_kind === "number") return number(x);
  if (props.x_kind !== "time") return String(x);
  if (props.x_format === "monthdate") return new Intl.DateTimeFormat(locale(), { month: "short", day: "numeric" }).format(day(x));
  if (grain(props) === "month") return new Intl.DateTimeFormat(locale(), { month: "long", year: "numeric" }).format(day(x));
  const options = grain(props) === "day" ? { dateStyle: "medium" } : { dateStyle: "medium", timeStyle: "short" };
  return new Intl.DateTimeFormat(locale(), options).format(day(x));
}

// "2026-01-05" alone would be read as UTC and could show the day before.
const day = (x) => {
  if (x === null || x === undefined) return new Date(NaN);
  const s = String(x);
  return new Date(s.length === 10 ? `${s}T00:00:00` : s);
};

function yRange(props) {
  const series = props.series;
  const stacked = (props.mark === "bar" || props.mark === "area") && series.length > 1 && props.stacked !== false;
  const totals = stacked
    ? props.x.flatMap((_, i) => [1, -1].map((sign) => series.reduce((t, s) => t + (Math.sign(s.values[i] ?? 0) === sign ? s.values[i] : 0), 0)))
    : series.flatMap((s) => [...s.values, ...(s.lows || [])].filter((v) => v !== null && v !== undefined));
  if (Number.isFinite(props.y_ref)) totals.push(props.y_ref);
  let low = totals.reduce((a, b) => Math.min(a, b), Infinity);
  let high = totals.reduce((a, b) => Math.max(a, b), -Infinity);
  if (!Number.isFinite(low)) [low, high] = [0, 1];
  if (props.y_format === "percent") return { low: 0, high: 1 };
  if (props.mark === "area" || props.mark === "bar" || props.y_zero === true ||
      (props.y_zero !== false && (props.mark !== "line" || low < (high - low) * 0.5))) {
    [low, high] = [Math.min(0, low), Math.max(0, high)];
  }
  if (low === high) high = low + Math.max(1, Math.abs(low) * Number.EPSILON * 8);
  const { step } = ticks(low, high, 5);
  return { low: Math.floor(low / step) * step, high: Math.ceil(high / step) * step };
}

/** Patch SVG attributes in place when element count & tags match; fall back to replaceChildren. */
function patchLayer(layer, nextNodes) {
  const prev = layer.children;
  if (prev.length === nextNodes.length) {
    let compatible = true;
    for (let i = 0; i < prev.length; i++) {
      if (prev[i].tagName !== nextNodes[i].tagName) { compatible = false; break; }
    }
    if (compatible) {
      for (let i = 0; i < prev.length; i++) {
        const cur = prev[i];
        const fresh = nextNodes[i];
        // Remove stale attributes & inline style overrides when patching in place.
        if (cur.attributes) {
          for (const attr of [...cur.attributes]) {
            if (!fresh.hasAttribute?.(attr.name)) cur.removeAttribute?.(attr.name);
          }
        }
        if (cur.style) {
          cur.style.stroke = fresh.style?.stroke ?? "";
          cur.style.fill = fresh.style?.fill ?? "";
        }
        for (const attr of (fresh.attributes || [])) {
          if (cur.getAttribute?.(attr.name) !== attr.value) cur.setAttribute?.(attr.name, attr.value);
        }
        if (cur.childElementCount === 0 && fresh.childElementCount === 0) {
          if (cur.textContent !== fresh.textContent) cur.textContent = fresh.textContent;
        } else {
          cur.replaceChildren(...fresh.childNodes);
        }
      }
      return;
    }
  }
  layer.replaceChildren(...nextNodes);
}

function patchPlot(svg, gridLayer, axisLayer, marksLayer, cursor, tip, width, props, range) {
  if (analytical(props.mark)) {
    tip.hidden = true;
    cursor.replaceChildren();
    return analysisPlot(svg, gridLayer, axisLayer, marksLayer, width, props, {fmt, axisFmt:formatAxisY, ticks, describe});
  }
  if (props.mark === "bar" && props.horizontal) {
    return patchHorizontalBarPlot(svg, gridLayer, axisLayer, marksLayer, cursor, tip, width, props);
  }
  const height = props.height;
  const { low, high } = range ?? yRange(props);
  const largest = Math.max(Math.abs(low), Math.abs(high));
  const yTicks = ticks(low, high, 5);
  const yTexts = yTicks.out.map((v) => formatAxisY(v, largest, props, yTicks.step));
  const maxTickLen = yTexts.reduce((m, t) => Math.max(m, t.length), 1);
  const showYLabel = Boolean(props.y_label && (!props.title || (props.reference == null && props.y_label !== props.series[0]?.name && props.y_label !== props.title)));
  const padLeft = Math.max(PAD.left, maxTickLen * LETTER + 14 + (showYLabel ? 18 : 0));
  const named = namesAtEnds(props, width);
  const right = named || PAD.right;
  const inner = { w: Math.max(40, width - padLeft - right), h: height - PAD.top - PAD.bottom };
  const y = (v) => PAD.top + inner.h * (1 - (v - low) / (high - low));
  const band = inner.w / Math.max(1, props.x.length);
  const continuous = props.x_kind !== "category" && props.mark !== "bar";
  const position = continuous ? scaleX(props, inner.w, padLeft) : (i) => padLeft + band * (i + 0.5);

  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.setAttribute("width", width);
  svg.setAttribute("height", height);
  svg.setAttribute("aria-label", describe(props));

  const grid = yTicks.out.map((v, idx) => h("g", {},
    h("line", { class: v === 0 ? "axis" : "grid", x1: padLeft, x2: width - right, y1: y(v), y2: y(v) }),
    h("text", { x: padLeft - 10, y: y(v) + 4, "text-anchor": "end" }, yTexts[idx])));
  if (showYLabel) {
    const midY = PAD.top + inner.h / 2;
    grid.push(h("text", { class: "axis-title", x: 12, y: midY, transform: `rotate(-90 12 ${midY})`, "text-anchor": "middle" }, props.y_label));
  }
  const marks = props.mark === "bar" ? bars(props, position, y, band) : props.mark === "scatter" ? points(props, position, y) : lines(props, position, y);
  if (Number.isFinite(props.y_ref)) marks.push(...targetLine(props, padLeft, width - right, y(props.y_ref)));
  if (named) marks.push(...endNames(props, width - right, y));
  if (props.mark === "bar") marks.push(...barValues(props, position, y, band, largest));

  gridLayer.replaceChildren(...grid);
  patchLayer(axisLayer, xLabels(props, position, inner.w, height, padLeft));
  patchLayer(marksLayer, marks);
  tip.hidden = true;
  cursor.replaceChildren();
  if (props.mark !== "scatter") return { position, y, width, height };
  // Precompute visible points once per draw. Equal x is normal for observations.
  const cloud = marks.filter(m => m.classList.contains("point")).map(m =>
    [+m.getAttribute("cx"), +m.getAttribute("cy"), +m.getAttribute("r"), +m.dataset.at]);
  return { position, y, width, height, hit(px, py) {
    let best = -1, distance = Infinity;
    for (const [cx, cy, r, i] of cloud) {
      const d = (cx - px) ** 2 + (cy - py) ** 2;
      if (d < distance && d <= (r + 15) ** 2) { best = i; distance = d; }
    }
    return best;
  } };
}

function targetLine(p, left, right, at) {
  const bottom = p.height - PAD.bottom;
  const path = p.horizontal ? {x1:at, x2:at, y1:PAD.top, y2:bottom} : {x1:left, x2:right, y1:at, y2:at};
  const text = (p.ref_label || (french() ? "Objectif" : "Target")) + " · " + fmt(p.y_ref, p);
  const edge = right - 4;
  const { text: caption, clipped } = clipToWidth(text, Math.max(40, edge - left - 6));
  const x = p.horizontal ? Math.min(edge, Math.max(left + textWidth(caption), at)) : left + 3;
  return [h("line", {class:"target-line", ...path}),
    h("text", {class:"strong target-label", "text-anchor":p.horizontal ? "end" : "start", x:Math.min(edge,x), y:p.horizontal ? 13 : at - 6},
      caption, ...(clipped ? [h("title", {}, text)] : []))];

}

function patchHorizontalBarPlot(svg, gridLayer, axisLayer, marksLayer, cursor, tip, width, props) {
  const height = props.height;
  const { low, high } = yRange(props);
  const largest = Math.max(Math.abs(low), Math.abs(high));
  const xTicks = ticks(low, high, Math.max(2, Math.min(5, Math.floor(width / 90))));
  const xTexts = xTicks.out.map((v) => formatAxisY(v, largest, props, xTicks.step));
  const fullLabels = axisLabels(props);
  const maxCatPx = fullLabels.reduce((m, t) => Math.max(m, textWidth(t)), LETTER);
  const padLeft = Math.min(Math.floor(width * 0.44), Math.max(PAD.left, Math.ceil(maxCatPx) + 22));
  const direct = props.series.length === 1 && !props.series[0].lows && height >= props.x.length * 22;
  const values = direct ? props.x.map((_, i) => {
    const v = formatValue(props.series[0], i, props);
    return low < 0 && props.series[0].values[i] > 0 ? "+" + v : v.replace(/^-/, "−");
  }) : [];
  const labelWidth = values.reduce((n, v) => Math.max(n, Math.ceil(textWidth(v)) + 16), 0);
  const showValues = direct && width - labelWidth - padLeft > 68;
  const maxLabelPx = Math.max(LETTER, showValues ? padLeft - 16 : padLeft - 14);
  const yLabels = fullLabels.map((t) => clipToWidth(t, maxLabelPx));
  const right = showValues ? labelWidth : PAD.right;
  const inner = { w: Math.max(40, width - padLeft - right), h: Math.max(40, height - PAD.top - PAD.bottom) };
  const xScale = (v) => padLeft + inner.w * ((v - low) / (high - low));
  const band = inner.h / Math.max(1, props.x.length);
  const position = (i) => PAD.top + band * (i + 0.5);

  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.setAttribute("width", width);
  svg.setAttribute("height", height);
  svg.setAttribute("aria-label", describe(props));

  const grid = showValues ? [] : xTicks.out.map((v, idx) => h("g", {},
    h("line", { class: v === 0 ? "axis" : "grid", x1: xScale(v), x2: xScale(v), y1: PAD.top, y2: height - PAD.bottom }),
    h("text", { x: xScale(v), y: height - 10, "text-anchor": "middle" }, xTexts[idx])));
  const yAxis = yLabels.map(({ text, clipped }, i) =>
    h("text", { "data-at": i, x: showValues ? 2 : padLeft - 10, y: position(i) + 4, "text-anchor": showValues ? "start" : "end" },
      text, ...(clipped ? [h("title", {}, fullLabels[i])] : [])));
  if (showValues) {
    values.forEach((value, i) => {
      grid.push(h("rect", { class: "bar-track", x: padLeft, y: position(i) - 5, width: inner.w, height: 10, rx: 2 }));
      yAxis.push(h("text", { class: "strong", "data-at": i, x: width - 4, y: position(i) + 4, "text-anchor": "end" }, value));
    });
    if (low < 0) grid.push(h("line", { class: "zero-axis", x1: xScale(0), x2: xScale(0), y1: PAD.top, y2: height - PAD.bottom }));
  }

  const marks = horizontalBars(props, position, xScale, band, showValues);
  if (Number.isFinite(props.y_ref)) marks.push(...targetLine(props, padLeft, width - right, xScale(props.y_ref)));
  gridLayer.replaceChildren(...grid);
  patchLayer(axisLayer, yAxis);
  patchLayer(marksLayer, marks);
  tip.hidden = true;
  cursor.replaceChildren();
  return { horizontal: true, direct: showValues, position, xScale, width, height, padLeft };
}

function horizontalBarPath(fromX, toX, yTop, height, radius) {
  const len = Math.abs(toX - fromX);
  const r = Math.min(radius, height / 2, len);
  const d = toX >= fromX ? -r : r;
  return `M${fromX},${yTop}H${toX + d}Q${toX},${yTop} ${toX},${yTop + r}V${yTop + height - r}Q${toX},${yTop + height} ${toX + d},${yTop + height}H${fromX}Z`;
}

function barClass(props, series, index, mark = "bar") {
  const state = props.missing_selection != null ? " muted-bar" :
    props.selectedBar >= 0 ? (index === props.selectedBar ? " picked" : " muted-bar") : "";
  return `${mark} s${series.slot}${state}`;
}

function horizontalBars(props, position, xScale, band, direct) {
  const series = props.series;
  const stacked = series.length > 1 && props.stacked !== false;
  if (!stacked) {
    const n = Math.max(1, series.length);
    const groupH = direct ? 10 : n === 1 ? Math.max(1, Math.min(24, band * 0.7)) : Math.max(n, Math.min(24 * n, band * 0.85));
    const gap = n > 1 && band > 10 ? 1 : 0;
    const subH = Math.max(1, (groupH - gap * (n - 1)) / n);
    const radius = subH >= 4 && !props.selection_mode ? 4 : 0;
    return props.x.flatMap((_, i) => {
      const top = position(i) - groupH / 2;
      return series.flatMap((s, k) => {
        const v = s.values[i];
        if (v === null || v === undefined) return [];
        const lo = s.lows?.[i] ?? 0;
        if (v === lo && lo === 0) return [];
        const barStyle = s.color ? { style: { fill: s.color } } : {};
        return [h("path", { class: barClass(props, s, i), d: horizontalBarPath(xScale(lo), xScale(v), top + k * (subH + gap), subH, radius), ...barStyle })];
      });
    });
  }
  const thick = Math.max(1, Math.min(24, band * 0.7));
  return props.x.flatMap((_, i) => {
    const base = { up: 0, down: 0 };
    const last = { up: -1, down: -1 };
    series.forEach((s, k) => { if (s.values[i] > 0) last.up = k; else if (s.values[i] < 0) last.down = k; });
    return series.flatMap((s, k) => {
      const v = s.values[i];
      if (!v) return [];
      const side = v > 0 ? "up" : "down";
      const from = xScale(base[side]);
      const to = xScale(base[side] + v);
      base[side] += v;
      const gap = last[side] === k ? 0 : 2;
      const size = Math.max(0.5, Math.abs(to - from) - gap);
      const edge = v > 0 ? from + size : from - size;
      const barStyle = s.color ? { style: { fill: s.color } } : {};
      return [h("path", { class: barClass(props, s, i), d: horizontalBarPath(from, edge, position(i) - thick / 2, thick, last[side] === k ? 4 : 0), ...barStyle })];
    });
  });
}

function hoverHorizontal(cursor, tip, props, i, cy, width, padLeft) {
  const series = props.series;
  cursor.replaceChildren(h("line", { x1: padLeft, x2: width - PAD.right, y1: cy, y2: cy }));
  tip.replaceChildren(h("strong", {}, label(props.x[i], props)),
    ...series.map((s) => h("div", {}, swatch(s.slot, s.color), h("span", {}, s.name), h("b", {}, formatValue(s, i, props)))));
  tip.hidden = false;
  const top = Math.max(PAD.top, Math.min(props.height - 80, cy - 16));
  Object.assign(tip.style, { left: `${Math.min(width - 160, padLeft + 16)}px`, top: `${top}px` });
}

function describe(props) {
  const series = props.series.map((s) => s.name).join(", ");
  const x = props.x_label || "position";
  if (!french()) return `${props.mark} chart of ${series} by ${x}`;
  const kind = {bar:"Barres", line:"Courbes", area:"Aires", scatter:"Points", waterfall:"Cascade",
    heatmap:"Matrice", histogram:"Histogramme", bullet:"Réalisé et objectif"};
  return `${kind[props.mark] || "Graphique"} : ${props.y_label || series} par ${x}`;
}

function scaleX(props, width, padLeft = PAD.left) {
  const values = props.x.map((x) => {
    if (x === null || x === undefined) return NaN;
    return props.x_kind === "time" ? day(x).getTime() : Number(x);
  });
  const finite = values.filter(Number.isFinite);
  const low = finite.length ? finite.reduce((a, b) => Math.min(a, b), Infinity) : 0;
  const high = finite.length ? finite.reduce((a, b) => Math.max(a, b), -Infinity) : 1;
  const place = (value) => (Number.isFinite(value) ? padLeft + (high === low ? width / 2 : (width * (value - low)) / (high - low)) : NaN);
  return Object.assign((i) => place(values[i]), { place, low, high });
}

/** Round graduations for numbers; whole ones when the data is whole, so that a year is never cut in two. */
function numberTicks(props, { place, low, high }, width) {
  const finite = props.x.filter((x) => x !== null && x !== undefined && Number.isFinite(Number(x)));
  const whole = finite.length > 0 && finite.every((x) => Number.isInteger(x));
  if (whole && high - low === finite.length - 1 && high > low) {
    // Ordinal comparisons (days 1 … 30, for example) need visible endpoints,
    // even when a narrow viewport would leave a single round tick in the middle.
    const minGap = Math.max(34, 12 + LETTER * Math.max(number(low).length, number(high).length));
    if (width >= minGap) {
      const { out } = ticks(low, high, Math.max(2, Math.floor(width / Math.max(60, minGap))));
      const middle = out.filter(v => Number.isInteger(v) && place(v) - place(low) >= minGap && place(high) - place(v) >= minGap);
      return [low, ...middle, high].map(v => ({ text: number(v), at: place(v) }));
    }
  }
  const { out } = ticks(low, high, Math.max(2, Math.floor(width / 90)));
  return out.filter((v) => !whole || Number.isInteger(v)).map((v) => ({ text: number(v), at: place(v) }));
}

function xLabels(props, position, width, height, padLeft = PAD.left) {
  const label = (text, at) => h("text", { x: at, y: height - 10, "text-anchor": "middle" }, text);
  if (props.x_kind === "number" && position.place && position.high > position.low) {
    return numberTicks(props, position, width).map(({ text, at }) => label(text, at));
  }
  const texts = axisLabels(props);
  if (props.x_kind === "time" && texts.length > 1) {
    // With a year in view, prefer twelve regular month labels to an arbitrary
    // subset such as Jan / Mar / Apr / Jun. Keep the last reading on mobile.
    if (grain(props) === "month") {
      const last = texts.length - 1;
      const half = i => textWidth(texts[i]) / 2;
      const loc = i => Math.min(padLeft + width + PAD.right - half(i), Math.max(padLeft, position(i)));
      const candidates = [1, 2, 3, 4, 6, Math.max(1, Math.ceil(last / 2)), last];
      for (const stride of candidates) {
        const picked = [];
        for (let i = 0; i <= last; i += stride) picked.push(i);
        let ok = true;
        let edge = -Infinity;
        for (const i of picked) {
          const x = loc(i);
          if (!Number.isFinite(x) || x - half(i) < edge + 5) { ok = false; break; }
          edge = x + half(i);
        }
        if (ok) {
          if (picked.at(-1) !== last) {
            const xLast = loc(last);
            if (Number.isFinite(xLast) && xLast - half(last) >= edge + 5) picked.push(last);
          }
          return picked.map(i => label(texts[i], loc(i)));
        }
      }
      return [label(texts[0], loc(0)), label(texts[last], loc(last))];
    }
    const spacing = 100;
    const count = Math.min(texts.length, Math.max(2, Math.floor(width / spacing) + 1));
    const ticks = [];
    let end = -Infinity;
    for (let k = 0; k < count; k++) {
      const i = Math.round(k * (texts.length - 1) / (count - 1));
      const half = texts[i].length * 3.6;
      const x = Math.min(padLeft + width + PAD.right - half, Math.max(padLeft, position(i)));
      if (!Number.isFinite(x) || x - half < end + 6) continue;
      ticks.push(label(texts[i], x));
      end = x + half;
    }
    return ticks;
  }
  const longest = texts.reduce((m, t) => Math.max(m, Math.min(18, t.length)), 1);
  const every = Math.max(1, Math.ceil(texts.length / Math.max(1, Math.floor(width / (longest * 6.2 + 6)))));
  return texts.flatMap((text, i) => {
    if (i % every) return [];
    const px = position(i);
    if (!Number.isFinite(px)) return [];
    const short = text.length > 18 ? `${text.slice(0, 17)}…` : text;
    const half = short.length * 3.5;
    const x = Math.min(padLeft + width + PAD.right - half, Math.max(padLeft, px));
    return [label(short, x)];
  });
}

/** Whole months are named as such: "Mar", with the year only where it is needed. */
function axisLabels(props) {
  if (props.x_format === "monthdate") return props.x.map((x) => label(x, props));
  if (props.x_kind === "time" && grain(props) === "day") {
    const years = new Set(props.x.map(x => x?.slice(0, 4)));
    if (props.snapshot && french()) return props.x.map(x => x ? x.slice(8,10) + "/" + x.slice(5,7) +
      (years.size > 1 ? "/" + x.slice(2,4) : "") : "—");
    const fmt = new Intl.DateTimeFormat(document.documentElement.dataset.locale || "en",
      { day: "numeric", month: "short", year: years.size > 1 ? "2-digit" : undefined });
    return props.x.map(x => x == null ? "—" : fmt.format(day(x)));
  }
  if (props.x_kind !== "time" || grain(props) !== "month") return props.x.map((x) => label(x, props));
  const dates = props.x.map(day);
  const validDates = dates.filter((d) => !Number.isNaN(d.getTime()));
  const years = new Set(validDates.map((d) => d.getFullYear())).size;
  const month = new Intl.DateTimeFormat(locale(), { month: "short" });
  const dated = new Intl.DateTimeFormat(locale(), { month: "short", year: "numeric" });
  return dates.map((d) => (Number.isNaN(d.getTime()) ? "—" : (years > 1 ? dated : month).format(d)));
}

/** Names next to the last point of each line, pushed apart where lines end close together. */
function endNames(props, x, y) {
  const ends = props.series.map((s) => ({ name: s.name, at: y(s.values.at(-1)) })).sort((a, b) => a.at - b.at);
  const placed = [];
  for (const end of ends) placed.push({ ...end, to: Math.max(end.at, (placed.at(-1)?.to ?? -Infinity) + LINE) });
  // Reserve space in both directions. Translating all labels by their mean
  // displacement alone can push the entire first cluster above the viewport.
  let ceiling = props.height - PAD.bottom;
  for (let i = placed.length - 1; i >= 0; i--) {
    placed[i].to = Math.max(PAD.top + i * LINE, Math.min(placed[i].to, ceiling));
    ceiling = placed[i].to - LINE;
  }
  return placed.flatMap(({ name, at, to:level }) => {
    return [
      h("path", { class: "guide", d: `M${x + 4},${at.toFixed(1)}L${x + 10},${level.toFixed(1)}` }),
      h("text", { class: "strong", x: x + 14, y: (level + 4).toFixed(1) }, name),
    ];
  });
}

/** A single row of bars says its values itself, when they fit: above the bar, or above zero for a negative one. */
function barValues(props, position, y, band, largest) {
  if (props.series.length !== 1 || props.series[0].lows) return [];
  const texts = props.series[0].values.map((v) => (v === null ? "" : formatAxisY(v, largest, props)));
  if (texts.some((text) => text.length * LETTER + 6 > band)) return [];
  return texts.flatMap((text, i) => {
    if (!text) return [];
    const v = props.series[0].values[i];
    return [h("text", { class: "strong", x: position(i), y: y(Math.max(0, v)) - 7, "text-anchor": "middle" }, text)];
  });
}

function lines(props, position, y) {
  const stackArea = props.mark === "area" && props.series.length > 1 && props.stacked !== false;
  const basePos = new Array(props.x.length).fill(0);
  const baseNeg = new Array(props.x.length).fill(0);
  return props.series.flatMap((series) => {
    const runs = [];
    const breaks = new Set(props.breaks);
    let currentRun = [];
    series.values.forEach((v, i) => {
      if (breaks.has(i) && currentRun.length) { runs.push(currentRun); currentRun = []; }
      const px = position(i);
      if (v === null || v === undefined || !Number.isFinite(px)) {
        if (currentRun.length) { runs.push(currentRun); currentRun = []; }
        return;
      }
      let y0 = 0;
      let y1 = v;
      if (stackArea) {
        const arr = v >= 0 ? basePos : baseNeg;
        y0 = arr[i];
        y1 = y0 + v;
        arr[i] = y1;
      }
      currentRun.push({ px, top: y(y1), bot: y(y0) });
    });
    if (currentRun.length) runs.push(currentRun);
    const lineStyle = series.color ? { style: { stroke: series.color } } : {};
    const areaStyle = series.color ? { style: { fill: series.color } } : {};
    const out = [];
    if (props.mark === "area") {
      for (const run of runs) {
        if (run.length < 2) continue;
        const upper = run.map((pt, k) => `${k ? "L" : "M"}${pt.px.toFixed(1)},${pt.top.toFixed(1)}`).join("");
        const lower = [...run].reverse().map((pt) => `L${pt.px.toFixed(1)},${pt.bot.toFixed(1)}`).join("");
        out.push(h("path", { class: `area s${series.slot}`, d: `${upper}${lower}Z`, ...areaStyle }));
      }
    }
    const strokes = runs.map(run => run.map((pt, k) =>
      `${k ? "L" : "M"}${pt.px.toFixed(1)},${pt.top.toFixed(1)}`).join(""));
    out.push(h("path", { class: `line s${series.slot}`, "stroke-dasharray": series.reference ? "5 5" : null, d: strokes.join(""), ...lineStyle }));
    if ((props.points && series.values.length <= 120) || runs.some(run => run.length === 1)) {
      const fill = series.color ? { style: { fill: series.color } } : {};
      for (const run of runs) {
        if (run.length > 1 && (!props.points || series.values.length > 120)) continue;
        for (const pt of run) {
          out.push(h("circle", { class: `line-pt s${series.slot}`, cx: pt.px.toFixed(1), cy: pt.top.toFixed(1), r: 3.5, ...fill }));
        }
      }
    }
    return out;
  });
}

function points(props, position, y) {
  const sizes = Array.isArray(props.sizes) ? props.sizes : null;
  let minS = Infinity;
  let maxS = -Infinity;
  if (sizes) {
    for (const sv of sizes) {
      if (typeof sv === "number" && Number.isFinite(sv) && sv > 0) {
        if (sv < minS) minS = sv;
        if (sv > maxS) maxS = sv;
      }
    }
  }
  const scalarR = (typeof props.point_size === "number" && Number.isFinite(props.point_size) && props.point_size > 0)
    ? Math.max(1.5, Math.min(24, Math.sqrt(props.point_size)))
    : null;
  const radiusFor = (idx) => {
    if (sizes) {
      const sv = sizes[idx];
      if (typeof sv !== "number" || !Number.isFinite(sv) || sv <= 0) return 3.5;
      if (maxS > minS) return Number((3 + 11 * Math.sqrt((sv - minS) / (maxS - minS))).toFixed(2));
      return 6;
    }
    return scalarR !== null ? Number(scalarR.toFixed(2)) : 4.5;
  };
  return props.series.flatMap((series) => {
    const fill = series.color ? { style: { fill: series.color } } : {};
    return series.values.flatMap((v, i) => {
      const px = position(i);
      return (v === null || v === undefined || !Number.isFinite(px))
        ? []
        : [h("circle", { class: barClass(props, series, i, "point"), "data-at":i, cx: px.toFixed(1), cy: y(v).toFixed(1), r: radiusFor(i), ...fill })];
    });
  });
}

function bars(props, position, y, band) {
  const series = props.series;
  const stacked = series.length > 1 && props.stacked !== false;
  if (!stacked) {
    const n = Math.max(1, series.length);
    const groupW = n === 1 ? Math.max(1, Math.min(24, band * 0.7)) : Math.max(n, Math.min(24 * n, band * 0.85));
    const gap = n > 1 && band > 10 ? 1 : 0;
    const subW = Math.max(1, (groupW - gap * (n - 1)) / n);
    const radius = subW >= 4 ? 4 : 0;
    return props.x.flatMap((_, i) => {
      const left = position(i) - groupW / 2;
      return series.flatMap((s, k) => {
        const v = s.values[i];
        if (v === null || v === undefined) return [];
        const lo = s.lows?.[i] ?? 0;
        if (v === lo && lo === 0) return [];
        const from = y(lo);
        const to = y(v);
        const barStyle = s.color ? { style: { fill: s.color } } : {};
        return [h("path", { class: barClass(props, s, i), d: barPath(left + k * (subW + gap), from, to, subW, radius), ...barStyle })];
      });
    });
  }
  const thick = Math.max(1, Math.min(24, band * 0.7));
  return props.x.flatMap((_, i) => {
    const base = { up: 0, down: 0 };
    const last = { up: -1, down: -1 };
    series.forEach((s, k) => { if (s.values[i] > 0) last.up = k; else if (s.values[i] < 0) last.down = k; });
    return series.flatMap((s, k) => {
      const v = s.values[i];
      if (!v) return [];
      const side = v > 0 ? "up" : "down";
      const [from, to] = [y(base[side]), y(base[side] + v)];
      base[side] += v;
      const gap = last[side] === k ? 0 : 2; // surface shows between stacked parts
      const size = Math.max(0.5, Math.abs(to - from) - gap);
      const edge = v > 0 ? from - size : from + size;
      const barStyle = s.color ? { style: { fill: s.color } } : {};
      return [h("path", { class: barClass(props, s, i), d: barPath(position(i) - thick / 2, from, edge, thick, last[side] === k ? 4 : 0), ...barStyle })];
    });
  });
}

function barPath(x, from, to, width, radius) {
  const r = Math.min(radius, width / 2, Math.abs(to - from));
  const d = to < from ? r : -r;
  return `M${x},${from}V${to + d}Q${x},${to} ${x + r},${to}H${x + width - r}Q${x + width},${to} ${x + width},${to + d}V${from}Z`;
}

function hover(cursor, tip, props, i, x, y, height, width) {
  const scatter = props.mark === "scatter";
  const series = scatter ? props.series.filter(s => s.values[i] != null) : props.series;
  const base = [0, 0];
  const dots = props.mark === "bar" ? [] : series.flatMap(s => {
    const v = s.values[i];
    if (v == null) return [];
    const top = props.mark === "area" && props.stacked !== false ? (base[v < 0 ? 1 : 0] += v) : v;
    return [h("circle", {class:`dot s${s.slot}`, cx:x, cy:y(top), r:5, style:{fill:s.color || ""}})];
  });
  cursor.replaceChildren(...(scatter ? [] : [h("line", {x1:x, x2:x, y1:PAD.top, y2:height - PAD.bottom})]), ...dots);
  const row = (name, value, key) => h("div", {}, key, h("span", {}, name), h("b", {}, value));
  tip.replaceChildren(h("strong", {}, itemName(props, i)),
    scatter && props.point_keys ? row(props.x_label, label(props.x[i], props)) : "",
    ...series.map(s => row(s.name, formatValue(s, i, props), swatch(s.slot, s.color))),
    props.sizes ? row(props.size_label, fmt(props.sizes[i], {})) : "");
  tip.hidden = false;
  const left = x + 14 + tip.offsetWidth > width ? x - 14 - tip.offsetWidth : x + 14;
  const top = scatter && dots.length ? Math.max(0, Math.min(height - tip.offsetHeight, +dots[0].getAttribute("cy") - 24)) : PAD.top;
  Object.assign(tip.style, {left: Math.max(0, left) + "px", top: top + "px"});
}
