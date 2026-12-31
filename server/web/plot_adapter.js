// Trusted Plotly runtime, supplied once by the installed Python package, live or offline.
import {color} from "./dom.js";

export function plotAdapter(node) {
  const plotly = window.Plotly;
  let latest, disposed = false, drawing = false, frame = 0, lastWidth = 0, revision = 0;
  async function redraw() {
    if (disposed || drawing || !latest || !node.clientWidth) return;
    drawing = true;
    const pending = latest;
    latest = null;
    const {figure, height} = pending;
    const layout = structuredClone(figure.layout || {});
    // A caller's explicit layout wins over Palier. A template's light defaults
    // must not pin the plot to a white canvas in an otherwise dark screen.
    layout.paper_bgcolor ??= color("--surface");
    layout.plot_bgcolor ??= color("--surface");
    layout.font = {color:color("--text"), family:getComputedStyle(node).fontFamily, ...layout.font};
    layout.uirevision ??= "ligne-" + revision;
    layout.height ??= height;
    const gridcolor = color("--border"), zerolinecolor = color("--border-strong");
    for (const key of new Set(["xaxis", "yaxis", ...Object.keys(layout).filter(k => /^[xy]axis\d+$/.test(k))])) {
      layout[key] = {gridcolor, zerolinecolor, ...layout[key]};
    }
    try {
      lastWidth = node.clientWidth;
      await plotly.react(node, structuredClone(figure.data), layout, {responsive:true, displaylogo:false});
    } finally {
      drawing = false;
      if (disposed) plotly.purge(node);
      else if (latest) await redraw();
      else if (node.clientWidth !== lastWidth) resize();
    }
  }
  let current;
  function refresh() {
    latest = current;
    redraw().catch(() => { if (!disposed) node.textContent = "Plotly — " + (document.documentElement.lang.split("-")[0] === "fr" ? "rendu indisponible" : "unavailable"); });
  }
  function resize() {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => {
      if (disposed || drawing || !node.clientWidth) return;
      if (latest) return refresh();
      if (node.clientWidth !== lastWidth && current && !current.figure.layout?.width) {
        lastWidth = node.clientWidth;
        plotly.Plots.resize(node).catch(() => { lastWidth = 0; });
      }
    });
  }
  const observer = new ResizeObserver(resize);
  observer.observe(node);
  document.addEventListener("palier-theme", refresh);
  return {
    update(p) {
      current = p;
      revision++;
      node.style.height = (p.figure.layout?.height || p.height) + "px";
      refresh();
    },
    destroy() {
      disposed = true;
      observer.disconnect();
      cancelAnimationFrame(frame);
      document.removeEventListener("palier-theme", refresh);
      if (!drawing) plotly.purge(node);
    },
  };
}
