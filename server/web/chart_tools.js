// Make a portable image of the visible window, without the interactive cursor or CSS dependencies.
import { h, color, french } from "./dom.js";

const presentation = ["fill", "fill-opacity", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin",
  "stroke-dasharray", "stroke-opacity", "opacity", "font-family", "font-size", "font-weight", "text-anchor", "visibility", "paint-order"];

function chartImage(svg, props, note) {
  const view = svg.cloneNode(true), copies = view.querySelectorAll("*");
  svg.querySelectorAll("*").forEach((el, i) => {
    const css = getComputedStyle(el), clone = copies[i];
    clone.removeAttribute("style");
    for (const k of presentation) {
      const v = css.getPropertyValue(k);
      if (v && (el.localName === "text" || !k.startsWith("font-"))) clone.setAttribute(k, v);
    }
    clone.removeAttribute("class");
  });
  view.lastElementChild.remove(); // cursor
  const w = +svg.getAttribute("width"), height = +svg.getAttribute("height");
  const width = w + 48, ink = color("--text");
  const out = h("svg", {width, "font-family": "system-ui, sans-serif", "font-size": 13, fill: ink});
  let y = 22;
  const text = (x, y, value, attrs) => out.append(h("text", {x, y, ...attrs}, value));
  function line(value, size, weight) {
    if (!value) return;
    let chunk = "";
    for (const word of value.split(" ")) {
      if (chunk && (chunk + word).length * size * .58 > w) {
        text(24, y += size + 5, chunk, {"font-size": size, "font-weight": weight});
        chunk = "";
      }
      chunk += (chunk && " ") + word;
    }
    text(24, y += size + 5, chunk, {"font-size": size, "font-weight": weight});
    y += 6;
  }
  line(props.title, 17, 600);
  line(props.scope.join(" · "), 13, 500);
  if (props.showLegend) {
    let x = 24;
    y += 19;
    for (const s of props.series) {
      const space = 37 + s.name.length * 8;
      if (x + space > width && x > 24) { y += 22; x = 24; }
      out.append(h("line", {x1:x, x2:x + 17, y1:y - 5, y2:y - 5, "stroke-width":3,
        stroke:s.color || color("--s" + s.slot), "stroke-dasharray":s.reference ? "4 3" : null}));
      text(x + 24, y, s.name);
      x += space;
    }
    y += 8;
  }
  view.setAttribute("x", 24);
  view.setAttribute("y", y);
  out.append(view);
  y += height;
  line(note, 12, 400);
  out.setAttribute("height", y + 20);
  out.setAttribute("viewBox", `0 0 ${width} ${y + 20}`);
  out.prepend(h("rect", {width, height:y + 20, fill:color("--surface")}));
  return {svg:new Blob([new XMLSerializer().serializeToString(out)], {type:"image/svg+xml;charset=utf-8"}), width, height:y + 20};
}

async function raster({svg, width, height}) {
  const url = URL.createObjectURL(svg);
  try {
    const image = new Image();
    image.src = url;
    await image.decode();
    const canvas = document.createElement("canvas");
    const scale = Math.min(2, 16000 / Math.max(width, height), Math.sqrt(32000000 / (width * height)));
    canvas.width = Math.ceil(width * scale);
    canvas.height = Math.ceil(height * scale);
    canvas.getContext("2d").drawImage(image, 0, 0, canvas.width, canvas.height);
    return await new Promise((ok, fail) => canvas.toBlob(b => b ? ok(b) : fail(), "image/png"));
  } finally { URL.revokeObjectURL(url); }
}

export function chartDownload(svg, get, note) {
  const title = french() ? "Exporter le graphique" : "Export chart";
  const summary = h("summary", {title, "aria-label":title}, h("span", {"aria-hidden":"true"}));
  const status = h("span", {role:"status"});
  async function save(ext) {
    try {
      const props = get(), image = chartImage(svg, props, note.textContent);
      const blob = ext === "svg" ? image.svg : await raster(image);
      const href = URL.createObjectURL(blob);
      const name = (props.title || props.mark).replace(/[^\p{L}\d_-]+/gu, "-").slice(0, 90);
      h("a", {href, download:name + "." + ext}).click();
      setTimeout(() => URL.revokeObjectURL(href), 30000);
      menu.open = false;
      summary.focus({preventScroll:true});
    } catch { status.textContent = french() ? "Export impossible" : "Export failed"; }
  }
  const menu = h("details", {class:"chart-download"}, summary,
    h("div", {}, ...["png", "svg"].map(ext => h("button", {type:"button", onclick:() => save(ext)},
      (french() ? "Télécharger en " : "Download as ") + ext.toUpperCase())), status));
  menu.addEventListener("keydown", event => {
    if (event.key === "Escape") { menu.open = false; summary.focus(); }
  });
  menu.addEventListener("focusout", () => requestAnimationFrame(() => { if (!menu.contains(document.activeElement)) menu.open = false; }));
  return menu;
}
