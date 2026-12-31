// Geometry for the four business views. The same cell bounds drive ink, hover and selection.
import { h, french } from "./dom.js";

export const analytical = mark => ["waterfall", "heatmap", "bullet", "histogram"].includes(mark);

const shortName = (value, space) => {
  const name = String(value ?? "—"), n = Math.max(2, Math.floor(space / 7));
  return name.length > n ? name.slice(0, n - 1) + "…" : name;
};
const caption = (x, y, text, anchor = "middle", cls = "") =>
  h("text", {x, y, "text-anchor": anchor, class: cls}, text);
const background = (x, y, width, height, cls = "bar-track") => h("rect", {x, y, width, height, rx: 2, class: cls});

export function analysisPlot(svg, grid, axis, marks, width, p, {fmt, axisFmt, ticks, describe}) {
  const n = p.x.length, values = p.series[0].values, second = p.series[1]?.values;
  const matrix = p.mark === "heatmap", bullet = p.mark === "bullet", bridge = p.mark === "waterfall";
  // These are readings, not graduations. Keep the requested precision and
  // the same signs when the bridge turns at narrow widths.
  const amounts = bridge ? [p.start, ...values, p.end].map((v, k) =>
    (k > 0 && k <= n && v > 0 ? "+" : "") + fmt(v, p)) : [];
  const amountWidth = Math.max(0, ...amounts.map(s => s.length * 6.5 + 6));
  let height = Math.max(155, p.height);
  const boxes = [];
  grid.replaceChildren();
  axis.replaceChildren();
  marks.replaceChildren();
  function mark(i, x, y, w, h, cls, style) {
    const picked = p.selectedBar === i && i >= 0;
    const muted = i >= 0 && !picked && (p.selectedBar >= 0 || p.missing_selection != null);
    const state = picked ? " picked" : muted ? " muted-bar" : "";
    const el = background(x, y, w, h, "bar " + cls + state);
    if (style) el.style.fill = style;
    if (i >= 0) el.setAttribute("data-at", i);
    marks.append(el);
  }
  if (matrix) {
    const left = Math.min(140, Math.max(48, ...p.rows.map(r => String(r).length * 7 + 12)));
    const valid = values.filter(Number.isFinite);
    const low = Math.min(0, ...valid), high = Math.max(0, ...valid), peak = Math.max(-low, high, 1e-12);
    const text = values.map(v => axisFmt(v, peak, p));
    const cell = Math.max(40, Math.min(104, Math.max(0, ...text.map(t => t.length)) * 6.6 + 6));
    width = Math.max(width, left + cell * p.cols.length);
    height = Math.max(height, p.rows.length * 33 + 56);
    const w = (width - left) / p.cols.length, dy = (height - 56) / p.rows.length;
    p.cols.forEach((v, j) => axis.append(caption(left + (j + .5) * w, 17, shortName(v, w - 4))));
    p.cells.forEach((row, k) => {
      const y = 27 + k * dy;
      axis.append(caption(left - 10, y + dy / 2 + 4, shortName(p.rows[k], left - 10), "end"));
      row.forEach((i, j) => {
        const x = left + j * w, v = values[i];
        if (i >= 0) boxes[i] = {x, y, w, h: dy};
        if (v == null) {
          marks.append(background(x + 1, y + 1, w - 2, dy - 2, "absent-cell"), caption(x + w / 2, y + dy / 2 + 4, "—"));
          return;
        }
        const ink = v < 0 ? "--error" : "--accent";
        const tint = 4 + 39 * Math.abs(v) / peak;
        mark(i, x + 1, y + 1, w - 2, dy - 2, "matrix-cell", `color-mix(in srgb,var(${ink}) ${tint}%,var(--surface))`);
        marks.append(caption(x + w / 2, y + dy / 2 + 4, shortName(text[i], w - 4), "middle", "strong"));
      });
    });
    const scale = `${axisFmt(low, peak, p)}  →  ${axisFmt(high, peak, p)}`;
    axis.append(caption(left, height - 7, scale, "start"));
    if (p.cells.some(row => row.some(i => values[i] == null)) && width - left > scale.length * 7 + 95) {
      axis.append(caption(width - 1, height - 7, french() ? "—  Sans donnée" : "—  No data", "end"));
    }
  } else if (bullet) {
    const all = [...values, ...second].filter(Number.isFinite);
    const low = Math.min(0, ...all), high = Math.max(0, ...all) || (low < 0 ? 0 : 1);
    const max = Math.max(-low, high);
    const left = Math.min(145, width * .31, Math.max(62, ...p.x.map(k => String(k).length * 7 + 14)));
    const texts = values.map((v, i) => [v, second[i]].map(t => axisFmt(t, max, p)));
    const col = Math.min(120, Math.max(66, ...texts.flat().map(s => 7 * s.length + 14)));
    const split = width < left + 2 * col + 110;
    const right = width - (split ? col : col * 2) - 12;
    const pos = v => left + (v - low) * (right - left) / (high - low);
    height = Math.max(height, n * (split ? 51 : 36) + 32);
    const band = (height - 32) / n;
    const actual = p.series[0].name, target = p.series[1].name;
    axis.append(caption(width - 1, 15, split ? shortName(actual + " / " + target, width - 18) : shortName(target, col), "end"));
    if (!split) axis.append(caption(width - col - 1, 15, shortName(actual, col), "end"));
    if (!split && target.length * 7 + 20 < col) {
      const key = width - target.length * 7 - 10;
      axis.append(h("line", {class:"target-tick", x1:key, x2:key, y1:5, y2:17}));
    }
    values.forEach((v, i) => {
      const y = 26 + band * (i + .5), t = second[i];
      boxes[i] = {x: 0, y: y - band / 2, w: width, h: band};
      grid.append(background(left, y - 6, right - left, 12));
      axis.append(caption(0, y + 4, shortName(p.x[i], left - 10), "start"),
        caption(width - (split ? 0 : col) - 1, y + (split ? -3 : 4), texts[i][0], "end", "strong"),
        caption(width - 1, y + (split ? 12 : 4), texts[i][1], "end"));
      if (v != null) mark(i, Math.min(pos(0), pos(v)), y - 6, Math.abs(pos(v) - pos(0)), 12, "actual s0");
      if (t != null) marks.append(h("line", {class: "target-tick", x1: pos(t), x2: pos(t), y1: y - 11, y2: y + 11}));
    });
    if (low < 0) grid.append(h("line", {class: "axis", x1: pos(0), x2: pos(0), y1: 23, y2: height}));
  } else if (bridge && width < Math.max(460, Math.max(72, amountWidth) * (n + 2) + 60)) {
    // At phone widths, turn the bridge rather than cropping its closing balance.
    const levels = [p.start, ...second, p.end], names = [p.start_label, ...p.x, p.end_label];
    const low = Math.min(0, ...levels), high = Math.max(0, ...levels) || (low < 0 ? 0 : 1);
    const left = Math.min(112, width * .27);
    const right = width - Math.min(width * .48, Math.max(amountWidth, Math.min(106, width * .32)));
    const pos = v => left + (v - low) * (right - left) / (high - low);
    height = Math.max(height, levels.length * 35);
    const band = height / levels.length, bar = Math.min(23, band * .55);
    levels.forEach((v, k) => {
      const i = k - 1, total = i < 0 || i >= n, y = (k + .5) * band;
      const prev = total ? 0 : levels[k - 1];
      if (!total) boxes[i] = {x:0, y:y - band / 2, w:width, h:band};
      axis.append(caption(0, y + 4, shortName(names[k], left - 6), "start"),
        caption(width - 1, y + 4, amounts[k], "end", "strong"));
      if (k) grid.append(h("line", {class:"connector", x1:pos(levels[k-1]), x2:pos(levels[k-1]),
        y1:y - band + bar / 2, y2:y - bar / 2}));
      const cls = total ? "balance s0" : v < prev ? "decrease" : "increase";
      mark(total ? -1 : i, Math.min(pos(prev), pos(v)), y - bar / 2, Math.abs(pos(prev) - pos(v)), bar, cls);
    });
    grid.append(h("line", {class:"axis", x1:pos(0), x2:pos(0), y1:0, y2:height}));
  } else {
    const levels = bridge ? [p.start, ...second, p.end] : values;
    const low = Math.min(0, ...levels), high = Math.max(0, ...levels) || (low < 0 ? 0 : 1);
    const max = Math.max(-low, high), t = ticks(low, high, 4);
    const tickText = t.out.map(v => axisFmt(v, max, p, t.step));
    const left = Math.max(32, ...tickText.map(s => s.length * 7 + 12));
    const bottom = height - 31, top = 23;
    // A decrease is labelled *below* its endpoint, even when it hits zero
    // without crossing it. Leave a line of clearance above category names.
    const floor = bottom - (bridge && (low < 0 || values.some(v => v < 0)) ? 18 : 0);
    const pos = v => floor - (v - low) * (floor - top) / (high - low);
    const labels = bridge ? [p.start_label, ...p.x, p.end_label] : [];
    const slot = bridge ? Math.max(56, amountWidth) : 3;
    width = Math.max(width, left + slot * levels.length + 8);
    const w = (width - left - 8) / levels.length, bar = bridge ? Math.min(w * .68, 96) : Math.max(1, w - 1);
    t.out.forEach((v, k) => {
      grid.append(h("line", {class: v === 0 ? "axis" : "grid", x1: left, x2: width - 8, y1: pos(v), y2: pos(v)}),
        caption(left - 9, pos(v) + 4, tickText[k], "end"));
    });
    levels.forEach((value, k) => {
      const i = bridge ? k - 1 : k, total = i < 0 || i >= n;
      const center = left + (k + .5) * w;
      const prev = bridge && !total ? levels[k - 1] : 0;
      const a = pos(prev), b = pos(value);
      if (!total) boxes[i] = {x: center - w / 2, y: 0, w, h: bottom + 3};
      if (bridge) {
        if (k) grid.append(h("line", {class: "connector", x1: center - w + bar / 2, x2: center - bar / 2,
          y1: pos(levels[k - 1]), y2: pos(levels[k - 1])}));
        axis.append(caption(center, height - 9, shortName(labels[k], w - 6)));
        marks.append(caption(center, b + (b > a ? 15 : -7), amounts[k], "middle", "strong"));
      }
      const cls = !bridge ? "bin s0" : total ? "balance s0" : value < prev ? "decrease" : "increase";
      mark(total ? -1 : i, center - bar / 2, Math.min(a, b), bar, Math.abs(b - a), cls);
    });
    if (!bridge) {
      const names = p.edges.map(v => fmt(v, p.bin_style));
      const size = Math.max(...names.map(s => s.length * 7)) + 15;
      const stride = Math.max(1, Math.ceil(size / w));
      if (p.edges[0] === p.edges.at(-1)) axis.append(caption(left + w / 2, height - 9, names[0]));
      else names.forEach((text, i) => {
        if (i && i !== n && (i % stride || i * w < size * 1.5 || (n - i) * w < size * 1.5)) return;
        axis.append(caption(left + i * w, height - 9, text, i === 0 ? "start" : i === n ? "end" : "middle"));
      });
    }
  }
  svg.setAttribute("width", width);
  svg.setAttribute("height", height);
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.setAttribute("aria-label", describe(p));
  return {width, height, boxes, hit: (x, y) => boxes.findIndex(b => b && x >= b.x && x < b.x + b.w && y >= b.y && y < b.y + b.h)};
}
