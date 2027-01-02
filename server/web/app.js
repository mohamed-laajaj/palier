// Keeps the page equal to the list of elements the server describes.
import { attachRovingFocus } from "./a11y.js";
import { Conversations } from "./chat.js";
import { Views, filterFeedback, inspectExecution } from "./native.js";
import { plotAdapter } from "./plot_adapter.js";
import { chart, sparkline } from "./chart.js";
import { french, h, inline, markdown, metricDelta, metricNumber } from "./dom.js";
import { sidebarMode } from "./layout.js";
import { table } from "./table.js";
import { widgets } from "./widgets.js";

const roots = { main: document.getElementById("main"), sidebar: document.getElementById("sidebar") };
const elements = new Map(); // id -> { data, view: { node, body?, update?, arrange? } }
let socket = null;
let sid = null;
let replayContext = null;
let contextVerified = false;
let memoryOnly = false;
let contextEpoch = 0;
const SESSION_KEY = "palier-session:" + location.pathname;
const WIDGET_CACHE_KEY = `palier-widget-state:${location.pathname}`;
const REPLAY_CONTEXT_KEY = `palier-replay-context:${location.pathname}`;
const REPLAY_CONTEXT_RE = /^[0-9a-f]{64}$/;
try { sid = sessionStorage.getItem(SESSION_KEY); } catch { /* storage disabled */ }
try { replayContext = sessionStorage.getItem(REPLAY_CONTEXT_KEY); } catch { /* storage disabled */ }
let retry = 0;
let connectEpoch = 0;
let reconnectTimer = null;
let needsStateReplay = false;
let restoreUnsent = false;
const unsent = {};
const offlineContracts = new Map();
const REPLAYABLE = new Set(["selectbox", "multiselect", "slider", "number_input", "toggle", "text_input", "date_input", "text_area", "date_range"]);

function validReplayContext(value) {
  return typeof value === "string" && REPLAY_CONTEXT_RE.test(value);
}

function readStoredReplayContext() {
  try {
    return { ok: true, value: sessionStorage.getItem(REPLAY_CONTEXT_KEY) };
  } catch {
    return { ok: false, value: null };
  }
}

function canReplay(entry) {
  const data = entry?.data;
  return data?.widget && REPLAYABLE.has(data.kind) && data.props.replayable !== false &&
    data.props.type !== "password" &&
    !data.props.disabled && !data.props.form && !data.props.submit;
}

function savedWidgetState() {
  try {
    if (!contextVerified || sessionStorage.getItem(REPLAY_CONTEXT_KEY) !== replayContext) return {};
    const saved = JSON.parse(sessionStorage.getItem(WIDGET_CACHE_KEY) || "{}");
    return saved && typeof saved === "object" && !Array.isArray(saved) ? saved : {};
  } catch { return {}; }
}

function canRestore(entry) {
  // URL fields may be queued in memory, but must never override a link on page load.
  return canReplay(entry) && !entry.data.props.url_bound;
}

function rememberOfflineContract(id) {
  const {data} = elements.get(id);
  offlineContracts.set(id, {contract: editContract(data), url: data.props.url_bound});
}

function discardPreviousLink() {
  // An edit may also be waiting in the view queue, behind a running calculation.
  const isUrl = (id) => Boolean(offlineContracts.get(id)?.url || elements.get(id)?.data.props.url_bound);
  const discarded = new Set();
  for (const id of Object.keys(unsent)) {
    if (!isUrl(id)) continue;
    delete unsent[id];
    offlineContracts.delete(id);
    discarded.add(id);
  }
  for (const id of views.dropQueuedState(isUrl)) {
    offlineContracts.delete(id);
    discarded.add(id);
  }
  for (const id of discarded) {
    const entry = elements.get(id);
    // A link back to the committed value changes nothing on the server, so no echo would correct the field.
    entry?.view.update?.(entry.data.props, true);
  }
  // A URL-bound slider whose first tick already left may still hold a delayed
  // tick in throttled(); cancel it so it cannot override this navigation.
  for (const [id, entry] of elements) {
    if (!discarded.has(id) && entry.data.props.url_bound) entry.view.cancelPending?.();
  }
}

function preserveReplayable(values) {
  if (!contextVerified || !values) return;
  for (const [id, value] of Object.entries(values)) {
    if (canReplay(elements.get(id)) && !Object.hasOwn(unsent, id)) {
      unsent[id] = value;
      rememberOfflineContract(id);
    }
  }
}

// A reload loses the in-memory queue, but a live session must not be
// overwritten with already transmitted edits. Store only pending IDs and
// their input contracts next to the values, in the same atomic storage write.
const PENDING_EDITS = "__palier_unsent__";
function editContract({kind, props}) {
  return JSON.stringify([kind, Array.isArray(props.value), ...VALUE_CONSTRAINTS
    .filter(key => key !== "options").map(key => props[key])]);
}

function acceptsOptions(entry, value) {
  const options = entry?.data.props.options;
  return !Array.isArray(options) || [value].flat().every(item => options.includes(item));
}

function acceptsPending(entry, value, contract) {
  return canReplay(entry) && editContract(entry.data) === contract && acceptsOptions(entry, value);
}

function warnUnrestored() {
  showToast(french() ? "Certains filtres n’ont pas pu être restaurés. Vérifiez vos valeurs."
    : "Some filters could not be restored. Check your values.", "⚠");
}

function dropObsoleteEdits() {
  let dropped = false;
  for (const [id, value] of Object.entries(unsent)) {
    if (id === "__palier_popstate__") continue;
    const entry = elements.get(id);
    // A subsequent edit can intentionally override the navigation even
    // when it happens to match the old screen.
    const overridesLink = unsent.__palier_popstate__ && entry?.data.props.url_bound;
    if (!acceptsPending(entry, value, offlineContracts.get(id)?.contract)) {
      delete unsent[id];
      dropped = true;
    } else if (!overridesLink && JSON.stringify(entry.data.props.value) === JSON.stringify(value)) {
      delete unsent[id];
    }
  }
  offlineContracts.clear();
  return dropped;
}

function storeWidgetState(saved) {
  try {
    if (!contextVerified || sessionStorage.getItem(REPLAY_CONTEXT_KEY) !== replayContext) return;
    sessionStorage.setItem(WIDGET_CACHE_KEY, JSON.stringify(saved));
  } catch { /* quota or storage disabled */ }
}

function rememberWidgetValue(id, value) {
  const entry = elements.get(id);
  if (!contextVerified || !canRestore(entry)) return;
  const saved = savedWidgetState();
  saved[id] = value;
  if (Object.hasOwn(unsent, id) || Object.hasOwn(views.outgoing[0] || {}, id)) {
    saved[PENDING_EDITS] = { ...saved[PENDING_EDITS], [id]: editContract(entry.data) };
  }
  storeWidgetState(saved);
}

function markTransmitted(payload) {
  if (!contextVerified) return;
  const saved = savedWidgetState(), pending = saved[PENDING_EDITS];
  if (!pending || typeof pending !== "object") return;
  for (const id of Object.keys(payload)) delete pending[id];
  if (!Object.keys(pending).length) delete saved[PENDING_EDITS];
  storeWidgetState(saved);
}

function purgeIdentityState(nextContext = null) {
  // Advance the epoch and detach/destroy views before blurring so any
  // synchronous change event from a focused input cannot emit into the next context.
  contextEpoch++;
  contextVerified = false;
  needsStateReplay = restoreUnsent = false;
  historyIntent = null;
  offlineContracts.clear();
  for (const id of Object.keys(unsent)) delete unsent[id];
  drafts.clear();
  views.reset(null);
  feedback.reset();
  memoryOnly = false;
  // Do not associate a new identity with stale data if the store fails partway.
  try {
    sessionStorage.removeItem(REPLAY_CONTEXT_KEY);
    sessionStorage.removeItem(WIDGET_CACHE_KEY);
    if (nextContext) sessionStorage.setItem(REPLAY_CONTEXT_KEY, nextContext);
  } catch { memoryOnly = true; }
  const active = document.activeElement;
  const wasInApp = Boolean(active && (roots.main.contains(active) || roots.sidebar.contains(active)));
  for (const id of [...elements.keys()]) remove(id);
  conversations.receive({ op: "chat_snapshot", chats: {} });
  conversations.waiting = false;
  roots.main.replaceChildren();
  roots.sidebar.replaceChildren();
  roots.sidebar.hidden = fold.hidden = true;
  waitingForData.clear();
  refreshing.clear();
  applying.clear();
  trackActivity(false);
  settled = false;
  mode = "bar";
  document.getElementById("toasts")?.replaceChildren();
  document.getElementById("execution-inspector")?.remove();
  designTheme = null;
  studioTheme = null;
  applyDesignTheme();
  document.body.classList.remove("wide");
  document.title = appTitle = DEFAULT_TITLE;
  const runEl = document.getElementById("run");
  if (runEl) {
    runEl.textContent = "";
    runEl.title = "";
  }
  if (active && active !== document.body && (wasInApp || !active.isConnected)) {
    active.blur?.();
  }
  replayContext = nextContext;
  contextVerified = Boolean(nextContext);
}

// -- elements ----------------------------------------------------------------
const box = (node, body = node, more = {}) => ({ node, body, ...more });

/** Shows a value that is simply drawn again when it changes. */
const plain = (create) => (props) => {
  return {
    node: create(props),
    update(next) {
      const { node } = this;
      const fresh = create(next);
      if (node.tagName !== fresh.tagName) {
        fresh.dataset.id = node.dataset.id;
        node.replaceWith(fresh);
        this.node = fresh;
        return;
      }
      // The renderer owns data-id; create() owns every other attribute, including
      // href, aria-disabled, role, title and styles that can also disappear.
      for (const { name } of [...node.attributes]) {
        if (name !== "data-id" && !fresh.hasAttribute(name)) node.removeAttribute(name);
      }
      for (const { name, value } of fresh.attributes) {
        if (node.getAttribute(name) !== value) node.setAttribute(name, value);
      }
      node.replaceChildren(...fresh.childNodes);
    },
  };
};

function deltaView(props, prefix = "") {
  const { text, tone } = metricDelta(props);
  return text ? h("div", { class: `${prefix}delta ${tone}` }, text) : null;
}

function metric(props, ctx) {
  const interactive = typeof props.active === "boolean";
  // Keep the choice and its filter removals as sibling controls.
  const scoped = interactive && props.filter_sources?.length;
  const node = h(interactive && !scoped ? "button" : "div", { class: "metric pal-kpi" });
  const label = scoped ? h("button", {class:"metric-activate"}) : h("span");
  const scopeHost = h("span", { class: "metric-label" }, label);
  const value = h("span", { class: "metric-value" });
  const button = scoped ? label : node;
  node.append(scopeHost, value);
  if (interactive) {
    button.type = "button";
    button.onclick = () => { if (!props.active) ctx.send(true); };
  }
  const formatNumbers = () => {
    value.textContent = metricNumber(props);
    if (scoped) button.setAttribute("aria-label", label.textContent + " · " + value.textContent);
  };
  const update = next => {
    props = next;
    node.classList.toggle("bordered", Boolean(props.border));
    if (interactive) button.setAttribute("aria-pressed", String(props.active));
    if (scoped) node.classList.toggle("active", props.active);
    label.replaceChildren(...inline(props.label));
    formatNumbers();
    while (value.nextSibling) value.nextSibling.remove();
    node.append(...[deltaView(props), sparkline(props)].filter(Boolean));
  };
  update(props);
  return { node, update, scopeHost, formatNumbers };
}

function gridBox(props) {
  if (props.composition === "more") {
    const label = h("span");
    const summary = h("span", { class: "pal-criteria" });
    const body = h("div", { class: "pal-secondary" });
    const node = h("details", { class: "pal-more" }, h("summary", {}, label, summary), body);
    // Keep the native disclosure, its focus and the mounted fields on a criteria change.
    const update = (next) => {
      label.textContent = next.label;
      summary.textContent = next.summary ?? "";
    };
    update(props);
    return box(node, body, { update });
  }
  if (["filters", "analysis", "metrics"].includes(props.composition)) {
    const grid = props.composition === "metrics" ? "pal-grid " : "";
    const body = h("div", { class: grid + "pal-" + props.composition });
    return box(h("div", { class: "pal-compose" }, body), body);
  }
  const node = h("div", { class: "pal-grid" });
  const update = (next) => {
    node.style.setProperty("--pal-grid-cols", String(next.cols || 3));
    node.classList.toggle("auto-grid", Boolean(next.min_width));
    if (next.min_width) node.style.setProperty("--pal-grid-min", next.min_width);
    else node.style.removeProperty("--pal-grid-min");
    node.style.setProperty("--pal-grid-gap", GAP_SIZES[next.gap] || "var(--gap)");
    if (next.align) node.style.alignItems = next.align;
  };
  update(props);
  return box(node, node, { update });
}

function cardBox(props) {
  const head = h("div", { class: "pal-card-head", hidden: true });
  const body = h("div", { class: "pal-card-body stack" });
  const node = h("section", { class: "pal-card" }, head, body);
  const update = (next) => {
    const hasHead = Boolean(next.title || next.subtitle || next.badge);
    head.hidden = !hasHead;
    head.replaceChildren();
    if (hasHead) {
      const left = h("div", { class: "pal-card-titles" },
        next.title ? h("h3", { class: "pal-card-title" }, ...inline(next.title)) : null,
        next.subtitle ? h("div", { class: "pal-card-subtitle" }, ...inline(next.subtitle)) : null);
      head.append(left);
      if (next.badge) head.append(h("span", { class: "pal-badge pal-card-badge" }, next.badge));
    }
    if (next.accent) node.style.setProperty("--pal-card-accent", next.accent);
    else node.style.removeProperty("--pal-card-accent");
    if (next.padding) node.style.padding = next.padding;
    else node.style.removeProperty("padding");
  };
  update(props);
  return box(node, body, { update });
}

function expanderBox(props) {
  const label = h("span");
  const body = h("div", { class: "stack" });
  const node = h("details", { class: "expander pal-expander", open: Boolean(props.expanded) }, h("summary", {}, label), body);
  const update = (next) => {
    label.replaceChildren(...inline(next.label ?? ""));
  };
  update(props);
  return box(node, body, { update });
}

function codeBlock(props) {
  let bodyText = props.body ?? "";
  let timer = null;
  const lang = h("span", { class: "pal-code-lang" });
  const copy = h("button", {
    type: "button",
    class: "quiet pal-code-copy",
    onclick: async () => {
      try {
        await navigator.clipboard?.writeText(bodyText);
        copy.textContent = french() ? "Copié" : "Copied";
        clearTimeout(timer);
        timer = setTimeout(() => { copy.textContent = french() ? "Copier" : "Copy"; }, 1600);
      } catch { /* clipboard unavailable */ }
    },
  });
  const head = h("div", { class: "pal-code-head" }, lang, copy);
  const code = h("code");
  const node = h("div", { class: "pal-code" }, head, h("pre", {}, code));
  const update = (next) => {
    bodyText = next.body ?? "";
    lang.textContent = next.language || "";
    lang.hidden = !next.language;
    copy.textContent = french() ? "Copier" : "Copy";
    code.textContent = bodyText;
  };
  update(props);
  return { node, update, destroy() { clearTimeout(timer); } };
}

function progressView(props) {
  const label = h("span");
  const pct = h("span", { class: "pal-progress-pct" });
  const head = h("div", { class: "pal-progress-head" }, label, pct);
  const bar = h("progress", { max: "1" });
  const node = h("div", { class: "pal-progress" }, head, bar);
  const update = (next) => {
    const lbl = next.label || "";
    label.textContent = lbl;
    if (typeof next.value === "number" && Number.isFinite(next.value)) {
      bar.value = next.value;
      pct.textContent = `${Math.round(next.value * 100)}%`;
    } else {
      bar.removeAttribute("value");
      pct.textContent = "";
    }
    head.hidden = !lbl && !pct.textContent;
    if (lbl) bar.setAttribute("aria-label", lbl);
    else bar.removeAttribute("aria-label");
  };
  update(props);
  return { node, update };
}

function imageView(props, ctx) {
  const img = h("img", { loading: "lazy", decoding: "async" });
  const caption = h("figcaption", { hidden: true });
  const node = h("figure", { class: "pal-image" }, img, caption);
  const update = (next) => {
    const src = next.ref ? `./asset/${ctx.sid()}/${next.ref}` : (next.src || "");
    if (img.getAttribute("src") !== src) img.src = src;
    img.alt = next.alt || "";
    img.style.maxWidth = next.width ? `${next.width}px` : "";
    if (next.caption) {
      caption.hidden = false;
      caption.replaceChildren(...inline(next.caption));
    } else {
      caption.hidden = true;
      caption.replaceChildren();
    }
  };
  update(props);
  return { node, update };
}

const conversations = new Conversations(frame => {
  if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify(frame));
});
function canQueueAction(entry) {
  const data = entry?.data;
  return data?.kind === "button" && data.props.queue === true && !data.props.disabled && !data.props.pending;
}

let lastDropReason = null;
const views = new Views(
  id => id === "__palier_popstate__" || canReplay(elements.get(id)),
  id => id === "__palier_popstate__" || canReplay(elements.get(id)) || canQueueAction(elements.get(id)),
  id => elements.get(id)?.data.props.binding ?? null,
  reason => {
    lastDropReason = reason;
    if (reason === "stale_binding") {
      showToast(
        french()
          ? "Action annulée : la cible a changé avant l’exécution."
          : "Action cancelled: target changed before execution.",
        "!",
      );
    } else if (reason === "queue_full") {
      showToast(
        french()
          ? "File pleine (4 actions en attente). Attendez la fin avant de recliquer."
          : "Queue full (4 actions waiting). Wait for completion before clicking again.",
        "!",
      );
    } else if (reason === "unavailable") {
      showToast(
        french()
          ? "Action annulée : le bouton n’est plus disponible."
          : "Action cancelled: button is no longer available.",
        "!",
      );
    }
  },
);
const feedback = filterFeedback(elements, send);

function errorBox(props) {
  const where = props.line ? h("div", { class: "muted" }, `line ${props.line}`) : null;
  return h("div", { class: "alert pal-alert error", role: "alert" }, h("strong", {}, props.body), where, props.trace ? h("pre", {}, props.trace) : null);
}

// Do not announce a dozen individual spinners when a single query feeds a
// dashboard. The shell reports sustained work; each leaf keeps its own shape.
const activity = h("span", { id: "activity", role: "status", hidden: true });
document.getElementById("run").before(activity);
const waitingForData = new Set(), refreshing = new Set(), applying = new Set();
let activityDelay = 0;
function showActivity() {
  const fr = french();
  const message = applying.size ? (fr ? "Envoi en cours…" : "Submitting…")
    : refreshing.size || (settled && !waitingForData.size) ? (fr ? "Actualisation…" : "Updating…")
    : fr ? "Chargement…" : "Loading…";
  activity.hidden = false;
  if (activity.textContent !== message) activity.textContent = message;
}

function trackActivity(busy) {
  if ((!busy && !applying.size && !refreshing.size && !waitingForData.size) || document.body.classList.contains("offline")) {
    clearTimeout(activityDelay);
    activityDelay = 0;
    activity.hidden = true;
  } else if (!activity.hidden) showActivity();
  else if (!activityDelay) activityDelay = setTimeout(showActivity, 180);
}

function placeholder(p) {
  const isMetric = p.target === "metric";
  const name = p.label ? h("span", { class: isMetric ? "metric-label" : "loading-label" }, p.label) : null;
  return h("div", {
    class: isMetric ? "spinner metric pal-kpi pal-loading" : "spinner pal-loading",
    "data-target": p.target,
    "aria-busy": "true",
  }, name, h("span", { class: isMetric ? "loading-shape loading-number" : "loading-shape", "aria-hidden": "true" }),
  h("span", { class: "hidden-label" }, p.body));
}

let tabSerial = 0;
const DEFAULT_TITLE = document.title;
let appTitle = document.title, route = null;
const pageUrl = name => "#page=" + encodeURIComponent(name);

// Keep anchors, Back/Forward and shared links native. The URL names a page,
// never a filter, a row or a command. Only a committed view changes the panel.
function navigation(props, ctx) {
  const nav = h("nav", { class: "page-nav", "aria-label": french() ? "Pages de l’application" : "Application pages" });
  const body = h("div");
  const node = h("div", { class: "pal-pages" }, nav, body);
  let active = props.active_index, target = null;
  const label = index => props.page_labels?.[index] ?? props.labels[index];
  const sync = () => {
    body.setAttribute("aria-busy", String(target !== null && target !== active));
    [...nav.children].forEach((link, index) => {
      if (index === active) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
      link.classList.toggle("page-wait", target === index && index !== active);
    });
    [...body.children].forEach((panel, index) => {
      panel.hidden = index !== active;
      if (panel.hidden) panel.classList.remove("pal-arrival");
      panel.setAttribute("role", "region");
      panel.setAttribute("aria-label", label(index));
      panel.tabIndex = -1;
    });
    document.title = label(active) + " · " + appTitle;
  };
  function links() {
    nav.replaceChildren(...props.labels.map((name, i) => h("a", { href: pageUrl(name) }, label(i))));
  }
  // A slow filter or a second Back may change the intended destination.
  // Re-read the address after the transaction, never queue a stale index.
  function follow() {
    if (!node.isConnected || nativeUnavailable() || views.sent || views.pending) return;
    const hash = location.hash;
    if (hash && !hash.startsWith("#page=")) return;
    let dest = props.default_index;
    if (hash) {
      try { dest = props.labels.indexOf(decodeURIComponent(hash.slice(6))); }
      catch { dest = -1; }
      if (dest < 0) {
        history.replaceState(history.state, "", pageUrl(props.labels[active]));
        showToast(french() ? "Page introuvable. La page actuelle reste ouverte." : "Page not found. Kept the current page.");
        return;
      }
    }
    if (dest !== active && ctx.send(dest) !== false) {
      target = dest;
      sync();
    }
  }
  function settle(info) {
    if (info?.busy || !node.isConnected) return;
    if (info?.cancelled || info?.rejected) {
      if (target !== null && location.hash === pageUrl(props.labels[target])) {
        history.replaceState(history.state, "", pageUrl(props.labels[active]));
      }
      target = null;
      sync();
      return;
    }
    if (target === active) {
      target = null;
      const panel = body.children[active];
      if (panel) {
        panel.focus({ preventScroll: true });
        if (nav.getBoundingClientRect().top < 0) nav.scrollIntoView({ block: "start" });
      }
    }
    queueMicrotask(follow);
  }
  route = settle;
  window.addEventListener("hashchange", follow);
  links();
  sync();
  return box(node, body, {
    arrange: sync,
    update(next) {
      const changed = active !== next.active_index;
      const rename = JSON.stringify(props.labels) !== JSON.stringify(next.labels) ||
        JSON.stringify(props.page_labels) !== JSON.stringify(next.page_labels);
      props = next;
      active = next.active_index;
      if (rename) links();
      sync();
      if (changed) markArrival(body.children[active]);
    },
    destroy() {
      window.removeEventListener("hashchange", follow);
      if (route === settle) { route = null; document.title = appTitle; }
    },
  });
}

// Inputs and numbers update immediately. Only the newly opened surface enters.
// Keyboard navigation stays synchronous, including the first key after a click.
document.addEventListener("pointerdown", () => { document.documentElement.dataset.pointer = ""; }, true);
document.addEventListener("keydown", () => { delete document.documentElement.dataset.pointer; }, true);
function markArrival(panel) {
  if (!panel || !document.documentElement.hasAttribute("data-pointer") ||
      !matchMedia("(prefers-reduced-motion: no-preference)").matches) return;
  panel.classList.add("pal-arrival");
}

function tabs(props, ctx) {
  if (props.navigation) return navigation(props, ctx);
  const prefix = `tabs-${++tabSerial}`;
  const list = h("div", { class: "tablist", role: "tablist" });
  const body = h("div");
  let active = props.active_index ?? (Number.isInteger(props.default_index) ? Math.max(0, Math.min(props.default_index, Math.max(0, props.labels.length - 1))) : 0);
  const syncPanels = () => {
    [...list.children].forEach((btn, i) => {
      btn.setAttribute("aria-selected", String(i === active));
    });
    [...body.children].forEach((panel, i) => {
      panel.setAttribute("role", "tabpanel");
      panel.id = `${prefix}-panel-${i}`;
      panel.setAttribute("aria-labelledby", `${prefix}-tab-${i}`);
      panel.hidden = i !== active;
      if (panel.hidden) panel.classList.remove("pal-arrival");
    });
    roving.sync();
  };
  const selectTab = (i, restoreFocus = false) => {
    // Lazy panels are mounted in the same server revision as the active tab.
    if (Number.isInteger(props.active_index)) {
      if (i !== active) ctx.send(i);
      if (restoreFocus) list.children[i]?.focus();
      return;
    }
    if (active === i) return;
    active = i;
    syncPanels();
    markArrival(body.children[active]);
    if (restoreFocus) list.children[active]?.focus();
  };
  const roving = attachRovingFocus(list, '[role="tab"]', {
    orientation: "horizontal",
    onMove: (btn) => {
      const idx = [...list.children].indexOf(btn);
      if (idx >= 0 && idx !== active) selectTab(idx, true);
    },
  });
  const arrange = () => {
    const focusedIdx = [...list.children].indexOf(document.activeElement);
    list.replaceChildren(...props.labels.map((label, i) =>
      h("button", {
        type: "button",
        id: `${prefix}-tab-${i}`,
        role: "tab",
        "aria-selected": String(i === active),
        "aria-controls": `${prefix}-panel-${i}`,
        onclick: () => selectTab(i, false),
      }, ...inline(label))));
    syncPanels();
    if (focusedIdx >= 0) list.children[Math.min(focusedIdx, list.children.length - 1)]?.focus();
  };
  arrange();
  return box(h("div", { class: "tabs pal-tabs" }, list, body), body, {
    arrange,
    update(next) {
      const previous = active;
      props = next;
      active = next.active_index ?? Math.min(active, Math.max(0, next.labels.length - 1));
      arrange();
      if (active !== previous) markArrival(body.children[active]);
    },
    destroy() { roving.detach(); },
  });
}

const GAP_SIZES = { none: "0px", small: "var(--sp-3)", medium: "var(--gap)", large: "var(--sp-7)" };
function heading(p) {
  return h(`h${p.level}`, {}, ...inline(p.body));
}

// Tabs and chat slots are vertical containers. Grids own column alignment.
function stack() {
  const node = h("div", { class: "stack" });
  return box(node, node);
}

const drafts = new Map();
const scripts = new Map();
function extension(props, ctx, plot = false) {
  const node = h("div", { class: plot ? "pal-extension" : "pal-extension pal-web-component" });
  if (plot) node.style.height = props.height + "px";
  let api, dead = false;
  const src = "./asset/" + ctx.sid() + "/" + props.ref;
  async function load() {
    if (plot) {
      if (!scripts.has(props.ref)) scripts.set(props.ref, new Promise((ok, fail) => {
        const tag = h("script", { src, onload: ok, onerror: fail });
        document.head.append(tag);
      }));
      await scripts.get(props.ref);
      if (dead) return;
      api = plotAdapter(node);
      api.update(props);
    } else {
      const plugin = await import(src);
      if (!dead) api = plugin.mount(node, props.data, ctx.send);
    }
  }
  load().catch(() => { if (!dead) node.textContent = french() ? "Composant indisponible" : "Component unavailable"; });
  return { node, update(p) { props = p; api?.update?.(plot ? p : p.data); },
    destroy() { dead = true; api?.destroy?.(); } };
}

const kinds = {
  form: () => box(h("form", { class: "stack pal-form", onsubmit: event => event.preventDefault() })),
  chat: (p, ctx) => conversations.mount(p, ctx), chat_slot: stack,
  component: extension, plotly: (p, ctx) => extension(p, ctx, true),
  ...widgets, chart, dataframe: table, tabs, grid: gridBox, card: cardBox, expander: expanderBox, tab: stack,
  title: plain(heading),
  page_link: plain(p => h("a", { class: "page-link", href: pageUrl(p.target) },
    p.label, h("span", { "aria-hidden": "true" }, "→"))),
  markdown: plain((p) => h("div", { class: "markdown" }, ...markdown(p.body))),
  text: plain((p) => h("div", { class: "text" }, p.body)),
  code: codeBlock,
  progress: progressView,
  image: imageView,
  spinner: plain(placeholder),
  metric,
  error: plain(errorBox),
  callout: plain(p => h("div", { class: "alert pal-alert " + p.tone, role: p.tone === "error" ? "alert" : "status" },
    h("p", {}, ...inline(p.body)))),
  badge: plain(p => h("span", { class: "pal-badge " + p.tone }, p.body)),
};

const compare = (a, b) => {
  const n = Math.max(a.length, b.length);
  for (let i = 0; i < n; i++) {
    const d = (a[i] ?? 0) - (b[i] ?? 0);
    if (d) return d;
  }
  return 0;
};

function place(entry) {
  const { data, view } = entry;
  const parent = elements.get(data.parent);
  const host = data.kind === "chat_slot" ? parent?.view.slot?.(data.props)
    : roots[data.parent] ?? parent?.view.body;
  if (!host) return; // its container has not arrived yet, and will claim it
  view.node.dataset.id = data.id;
  const next = [...host.children].find((child) => {
    const other = elements.get(child.dataset.id);
    return other && other !== entry && compare(other.data.order, data.order) > 0;
  });
  if (view.node.parentNode !== host || view.node.nextElementSibling !== (next ?? null)) host.insertBefore(view.node, next ?? null);
  parent?.view.arrange?.();
}

/** How many columns a block takes in the p.grid around it. */
function widen({ data, view }) {
  if (data.kind === "spinner" || data.props?.loading) waitingForData.add(data.id);
  else waitingForData.delete(data.id);
  if (data.props?.pending) applying.add(data.id);
  else applying.delete(data.id);
  if (data.props?._stale || view.stale) {
    view.stale = Boolean(data.props?._stale);
    view.node.classList.toggle("pal-stale", view.stale);
    if (view.stale) {
      refreshing.add(data.id);
      view.node.setAttribute("aria-busy", "true");
      view.node.setAttribute("aria-description", french() ? "Actualisation…" : "Updating…");
    } else {
      refreshing.delete(data.id);
      view.node.removeAttribute("aria-busy");
      view.node.removeAttribute("aria-description");
    }
  }
  if (data.props?.span) view.node.style.setProperty("--pal-span", String(data.props.span));
  else view.node.style.removeProperty("--pal-span");
}

// Mount-only properties can change on a keyed widget without its identity changing.
const CONTROL_ATTRIBUTES = ["label", "help", "type", "min", "max", "step", "max_chars", "placeholder", "height", "form"];

function sameView(prev, data) {
  if (prev.kind !== data.kind) return false;
  if (data.kind === "grid") return prev.props.composition === data.props.composition;
  if (["component", "plotly"].includes(data.kind)) return prev.props.ref === data.props.ref;
  if (data.kind === "chat") return prev.props.conversation === data.props.conversation
    && prev.props.read_only === data.props.read_only && !!prev.props.history === !!data.props.history
    && ["title", "height", "placeholder", "suggestions", "max_bytes"]
      .every(key => JSON.stringify(prev.props[key]) === JSON.stringify(data.props[key]));
  if (data.kind === "upload") return prev.props.token === data.props.token;
  if (data.kind === "tabs") return prev.props.navigation === data.props.navigation;
  if (data.kind === "metric") return prev.widget === data.widget &&
    (!data.widget || !!prev.props.filter_sources === !!data.props.filter_sources);
  if (!data.widget || !Object.hasOwn(widgets, data.kind)) return true;
  if (data.kind === "slider" && Array.isArray(prev.props.value) !== Array.isArray(data.props.value)) return false;
  // Relabelling a range input while a key or pointer is down must not detach it.
  return CONTROL_ATTRIBUTES.every(key =>
    (data.kind === "slider" && ["label", "min", "max", "step"].includes(key)) ||
    JSON.stringify(prev.props[key]) === JSON.stringify(data.props[key]));
}

const VALUE_CONSTRAINTS = [
  "options", "data_version", "min", "max", "step", "max_chars", "integer",
  "type", "max_selections", "url_bound", "replayable", "form", "submit",
];
function compatibleEdit(previous, next) {
  return previous.kind === next.kind && !next.props?.disabled &&
    (next.kind !== "slider" || Array.isArray(previous.props.value) === Array.isArray(next.props.value)) &&
    VALUE_CONSTRAINTS.every(key => JSON.stringify(previous.props?.[key]) === JSON.stringify(next.props?.[key]));
}
function set(data) {
  // A remount may reuse an ID for a different submit action. Unsubmitted
  // fields belong to the previous form, not to the replacement.
  if (data.kind === "form") drafts.delete(data.id);
  const known = elements.get(data.id);
  feedback.invalidate(known?.data);
  feedback.invalidate(data);
  if (known && Object.hasOwn(unsent, data.id) && !compatibleEdit(known.data, data)) {
    delete unsent[data.id];
  }
  const props = data.props;
  if (known && sameView(known.data, data)) {
    const moved = known.data.parent !== data.parent || compare(known.data.order, data.order);
    const previous = known.data;
    known.data = data;
    if (data.kind === "slider" && !compatibleEdit(previous, data)) known.view.cancelPending();
    known.view.update?.(props);
    feedback.changed(previous, known.view, data);
    widen(known);
    if (moved) place(known);
    return;
  }
  const placeholderHeight = data.kind === "spinner" && known?.data.kind === props.target
    ? known?.view.node.offsetHeight : 0;
  refreshing.delete(data.id);
  known?.view.node.remove();
  known?.view.destroy?.();
  const create = kinds[data.kind] ?? plain((p) => h("div", { class: "alert warning" }, `Unknown element: ${data.kind}`));
  const epoch = contextEpoch;
  const stale = () => epoch !== contextEpoch;
  const ctx = {
    tableHref(id, format, opts) {
      if (stale() || views.sent || views.pending || nativeUnavailable()) return null;
      return elements.get(id)?.view.exportHref?.(format, opts);
    },
    id: data.id,
    // Uploading can outlive a view. An accepted chat intent must still
    // refer to the revision visible when Send was pressed.
    captureIntent() {
      if (stale() || nativeUnavailable() || views.sent || views.pending) return null;
      const stamp = views.current;
      return value => {
        if (stale() || nativeUnavailable() || views.current !== stamp || views.sent || views.pending) return null;
        return send(data.id, value) ? views.sent : null;
      };
    },
    preview: active => { if (!stale()) feedback.preview(data.id, active); },
    send(value) {
      if (stale()) return false;
      const mounted = elements.get(data.id);
      const current = mounted?.data;
      // A late slider tick may outlive its node, but not a change of value domain.
      if (!current || (data.kind === "slider" && (mounted !== entry || current.props.disabled))) return false;
      const {form, submit} = current.props;
      if (form) {
        drafts.set(form, {...drafts.get(form), [data.id]: value});
        return true;
      }
      if (!submit) return send(data.id, value);
      const accepted = send(data.id, drafts.get(submit) || {});
      if (accepted !== false) drafts.delete(submit);
      return accepted;
    },
    sid: () => (stale() ? null : sid),
  };
  const entry = { data, view: create(props, ctx) };
  if (placeholderHeight) entry.view.node.style.minHeight = `${placeholderHeight}px`;
  elements.set(data.id, entry);
  widen(entry);
  scheduleArrange();
  place(entry);
  if (entry.view.body) {
    for (const child of elements.values()) if (child.data.parent === data.id) place(child);
  }
}

function remove(id) {
  waitingForData.delete(id);
  refreshing.delete(id);
  applying.delete(id);
  drafts.delete(id);
  const entry = elements.get(id);
  feedback.invalidate(entry?.data);
  // A command may remove its own branch (e.g. clearing the last filter).
  // Keep the next Tab in the current page rather than restarting at the header.
  const focused = document.activeElement;
  if (entry?.view.node.contains(focused) && !document.documentElement.hasAttribute("data-pointer")) {
    const panel = focused.closest(".pal-pages > div > [role=region]");
    if (panel) queueMicrotask(() => {
      if (panel.isConnected && !panel.hidden && document.activeElement === document.body)
        panel.focus({ preventScroll: true });
    });
  }
  entry?.view.node.remove();
  entry?.view.destroy?.();
  elements.delete(id);
  scheduleArrange();
  if (entry) elements.get(entry.data.parent)?.view.arrange?.();
}

// -- arrangement --------------------------------------------------------------
const shell = document.getElementById("shell");
const fold = document.getElementById("fold");
let mode = "bar";
let settled = false; // the first complete run has been drawn
let waiting = false;

/** Only when elements come or go, and at most once per frame: value changes never pay for this. */
function scheduleArrange() {
  if (waiting) return;
  waiting = true;
  requestAnimationFrame(() => { waiting = false; arrange(); });
}

function arrange() {
  const children = new Map();
  for (const { data } of elements.values()) {
    if (!children.has(data.parent)) children.set(data.parent, []);
    children.get(data.parent).push(data);
  }
  const inside = (id) => [...(children.get(id) ?? [])].sort((a, b) => compare(a.order, b.order));

  const sideKinds = inside("sidebar").map((data) => data.kind);
  const forcedSidebar = designTheme?.sidebar_mode;
  mode = forcedSidebar === "side" || forcedSidebar === "bar"
    ? forcedSidebar
    : sidebarMode(sideKinds, mode, settled);
  shell.className = sideKinds.length ? mode : "";

}

function remember(key, value) {
  try { localStorage.setItem(key, value); } catch { /* storage refused: forget it on reload */ }
}

function recall(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}

function foldSidebar(closed) {
  roots.sidebar.classList.toggle("closed", closed);
  fold.setAttribute("aria-expanded", String(!closed));
}

fold.addEventListener("click", () => {
  const closed = !roots.sidebar.classList.contains("closed");
  foldSidebar(closed);
  remember("palier-sidebar", closed ? "closed" : "open");
});
foldSidebar(recall("palier-sidebar") === "closed");

let designTheme = null;
let appliedDesignTokens = [];
let studioTheme = null;

function studioReply(type) {
  const studio = studioTheme.studio;
  parent.postMessage({type, explicit:studio.explicit, dark:isDarkMode()}, studio.origin);
}

// Only the loopback child launched for this Studio has a configured parent.
// Neither URL parameters nor messages can opt a normal session into preview.
addEventListener("message", event => {
  if (!studioTheme || event.source !== parent || event.origin !== studioTheme.studio.origin) return;
  const {type, css, mode} = event.data || {};
  if (type !== "palier:preview" || !["light", "dark"].includes(mode)) return;
  if (css !== null && (typeof css !== "string" || !css.startsWith("/* Palier-Ligne/1 ") || css.length > 1048576)) return;
  designTheme = css === null ? studioTheme : {name:"studio", css};
  changePalette(mode);
  scheduleArrange();
});

function applyDesignTheme() {
  const root = document.documentElement;
  for (const k of appliedDesignTokens) root.style.removeProperty(k);
  appliedDesignTokens = [];
  let styleEl = document.getElementById("palier-design-theme");
  if (!designTheme) {
    styleEl?.remove();
    const brandEl = document.getElementById("brand");
    const customBrand = document.getElementById("brand-custom");
    if (brandEl) brandEl.hidden = false;
    if (customBrand) {
      customBrand.hidden = true;
      customBrand.textContent = "";
    }
    document.body.classList.remove("hide-chrome");
    delete root.dataset.designTheme;
    delete root.dataset.numbers;
    return;
  }
  const dark = isDarkMode();
  const merged = { ...(designTheme.tokens || {}), ...(dark ? (designTheme.dark_tokens || {}) : {}) };
  for (const [k, v] of Object.entries(merged)) {
    if (k.startsWith("--pal-") && typeof v === "string") {
      root.style.setProperty(k, v);
      appliedDesignTokens.push(k);
    }
  }
  if (designTheme.css) {
    if (!styleEl) {
      styleEl = document.createElement("style");
      styleEl.id = "palier-design-theme";
      document.head.append(styleEl);
    }
    const sheet = `@layer palier.theme {\n${designTheme.css}\n}`;
    if (styleEl.textContent !== sheet) styleEl.textContent = sheet;
  } else {
    styleEl?.remove();
  }
  const brandEl = document.getElementById("brand");
  const customBrand = document.getElementById("brand-custom");
  if (designTheme.brand_title && customBrand && brandEl) {
    brandEl.hidden = true;
    customBrand.hidden = false;
    customBrand.textContent = designTheme.brand_title;
  } else if (brandEl && customBrand) {
    brandEl.hidden = false;
    customBrand.hidden = true;
  }
  document.body.classList.toggle("hide-chrome", Boolean(designTheme.hide_chrome));
  root.dataset.designTheme = designTheme.name || "custom";
  const numbers = designTheme.css?.match(/--ligne-numbers:\s*(fr-FR|en-US)\s*;/)?.[1] || (french() ? "fr-FR" : "en-US");
  if (numbers !== root.dataset.numbers) {
    root.dataset.numbers = numbers;
    for (const {view} of elements.values()) view.formatNumbers?.();
  }
}

// A cross-fade between opposite palettes briefly erases the text. Commit the
// page and controls together, without animating their hover colours separately.
function changePalette(mode) {
  const root = document.documentElement;
  root.dataset.recoloring = "";
  try {
    if (mode) root.dataset.theme = mode;
    applyDesignTheme();
    // Resolve the new colours before restoring transitions, even on rapid clicks.
    void root.offsetWidth;
  } finally {
    delete root.dataset.recoloring;
  }
  document.dispatchEvent(new Event("palier-theme"));
}

const systemScheme = matchMedia("(prefers-color-scheme: dark)");
systemScheme.addEventListener("change", () => {
  if (!document.documentElement.dataset.theme) changePalette();
});

function isDarkMode() {
  const explicit = document.documentElement.dataset.theme;
  if (explicit === "dark") return true;
  if (explicit === "light") return false;
  return systemScheme.matches;
}

document.getElementById("theme").addEventListener("click", () => {
  const mode = isDarkMode() ? "light" : "dark";
  changePalette(mode);
  if (studioTheme) studioReply("palier:mode");
  else remember("palier-theme", mode);
});

function labelTools() {
  const fr = french();
  for (const [id, label] of [
    ["fold", fr ? "Afficher ou masquer la barre latérale" : "Show or hide the sidebar"],
    ["theme", fr ? "Basculer entre les modes clair et sombre" : "Switch between light and dark"],
  ]) {
    const button = document.getElementById(id);
    button.title = label;
    button.setAttribute("aria-label", label);
  }
  roots.sidebar.setAttribute("aria-label", fr ? "Commandes" : "Controls");
  const skip = document.getElementById("skip-link");
  if (skip) skip.textContent = fr ? "Aller au contenu" : "Skip to content";
}
labelTools();

// -- messages ----------------------------------------------------------------
function page(config) {
  if (!config) return;
  if (config.title) document.title = appTitle = config.title;
  document.body.classList.toggle("wide", config.layout === "wide");
  document.documentElement.dataset.locale = document.documentElement.lang = config.locale || "en";
  labelTools();
  if (config.design_theme) {
    designTheme = config.design_theme;
    studioTheme = parent !== window && designTheme.studio ? designTheme : null;
    applyDesignTheme();
    if (studioTheme) studioReply("palier:ready");
    scheduleArrange();
  }
}

function run(info) {
  if (!info) return;
  if (!info.busy) feedback.commit(info);
  route?.(info);
  trackActivity(info.busy && !info.rejected);
  if (info.rejected) {
    document.body.classList.remove("busy");
    if (info.rejected === "queue_full") {
      showToast(french() ? "Action non envoyée : doublon ou file pleine."
        : "Action not submitted: duplicate or full queue.", "!");
      return;
    }
    const invalid = info.rejected === "invalid_input";
    showToast(french() ? (invalid ? "Saisie refusée. Vérifiez la valeur." : "Vue modifiée. Vérifiez vos filtres.")
      : (invalid ? "Input rejected. Check the value." : "View changed. Check your filters."), "!");
    return;
  }
  if (!info.busy && !info.cancelled && !info.rejected) inspectExecution(info.execution, elements);
  document.body.classList.toggle("busy", info.busy);
  if (info.recovering) document.getElementById("run").textContent = french() ? "Restauration…" : "Restoring session…";
  if (info.busy) return;
  if (!settled) arrange(); // before settling: the first arrangement looks at the whole page
  settled = true;
  const details = document.getElementById("run");
  if (info.cancelled || info.restored) {
    const status = [info.forced ? (french() ? "Exécution interrompue" : "Run terminated")
        : info.cancelled ? (french() ? "Annulé" : "Cancelled") : "",
      info.restored ? (french() ? "Session restaurée" : "Session restored") : ""].filter(Boolean).join(" · ");
    details.title = status;
    details.textContent = status;
    return;
  }
  if (!info.execution) {
    // Keep diagnostics in --inspect. Don't announce a new timing on every input.
    const connected = french() ? "Connecté" : "Connected";
    if (details.textContent !== connected) details.textContent = connected;
    details.title = french() ? "Session connectée" : "Session connected";
    return;
  }
  details.title = french() ? "Entrées modifiées et calculs exécutés / nœuds actifs" : "Changed inputs and computed values / live nodes";
  details.replaceChildren(h("span", {}, `${info.ran} / ${info.total}`,
    h("span", { class: "unit" }, french() ? " nœuds" : " nodes"), ` · ${info.ms} ms`));
}

function showToast(body, icon) {
  const host = document.getElementById("toasts");
  if (!host) return;
  const key = `${icon || ""}|${body}`;
  const existing = [...host.children].find(el => el.dataset.toastKey === key);
  if (existing) {
    const count = Number(existing.dataset.toastCount || "1") + 1;
    existing.dataset.toastCount = String(count);
    existing.textContent = (icon ? `${icon} ${body}` : body) + ` (×${count})`;
    clearTimeout(Number(existing.dataset.toastTimer || "0"));
    existing.dataset.toastTimer = String(setTimeout(() => existing.remove(), 4000));
    return;
  }
  const el = h("div", { class: "toast", role: "status", "data-toast-key": key, "data-toast-count": "1" }, icon ? `${icon} ${body}` : body);
  host.append(el);
  el.dataset.toastTimer = String(setTimeout(() => el.remove(), 4000));
}

function replayWhenReady(info) {
  if (!contextVerified) return;
  if (info?.busy !== false || info.cancelled || info.rejected) return;
  const saved = savedWidgetState();
  const pending = saved[PENDING_EDITS] || {};
  const restart = needsStateReplay;
  const reload = restoreUnsent;
  needsStateReplay = restoreUnsent = false;
  // A fresh worker can start with an empty, unfinished snapshot. Validate
  // offline edits only once the real controls and their contracts are back.
  let dropped = restart ? dropObsoleteEdits() : false;
  if (!Object.keys(saved).length) {
    if (dropped) warnUnrestored();
    if (restart) flush();
    return;
  }
  for (const [id, value] of Object.entries(saved)) {
    if (id === PENDING_EDITS || Object.hasOwn(unsent, id) || Object.hasOwn(views.outgoing[0] || {}, id)) continue;
    const entry = elements.get(id);
    const queued = Object.hasOwn(pending, id);
    const compatible = acceptsOptions(entry, value) && (!queued || acceptsPending(entry, value, pending[id]));
    if ((restart || (reload && queued)) && canRestore(entry) &&
        JSON.stringify(entry.data.props.value) !== JSON.stringify(value)) {
      if (compatible) {
        unsent[id] = value;
        continue;
      }
      dropped = true;
    }
    // Never cache untouched defaults, commands, uploads, or form values.
    if (canRestore(entry)) saved[id] = entry.data.props.value;
    else if (!info.native?.pending || entry?.data.props.url_bound) delete saved[id];
    if (queued) delete pending[id];
  }
  if (!Object.keys(pending).length) delete saved[PENDING_EDITS];
  storeWidgetState(saved);
  if (dropped) warnUnrestored();
  if (restart || reload) flush();
}

let filtersReady = false, filterSearch = location.search, historyIntent = null;
function syncFilters(params, replace = false) {
  // A commit still in flight when Back was pressed no longer owns the address.
  if (!params || unsent.__palier_popstate__ || views.outgoing[0]?.__palier_popstate__) return;
  // The browser already selected this entry. Echoing a default from a
  // later-mounted filter would truncate Forward. A new edit owns its own URL.
  if (historyIntent && historyIntent === views.sent) return;
  const url = new URL(location.href);
  for (const [name, values] of Object.entries(params)) {
    url.searchParams.delete(name);
    for (const value of values) url.searchParams.append(name, value);
  }
  if (url.href !== location.href) history[replace || !filtersReady ? "replaceState" : "pushState"](history.state, "", url);
  filterSearch = location.search;
  filtersReady = true;
}
function followLocation() {
  // Changing just the page fragment must not send a second, competing filter transaction.
  if (!filtersReady || filterSearch === location.search) return;
  filterSearch = location.search;
  discardPreviousLink();
  if (socket?.readyState !== WebSocket.OPEN) return; // connect() reads the address
  const params = new URLSearchParams(location.search);
  const fields = Object.fromEntries([...params.keys()].map(k => [k, params.getAll(k)]));
  // The handshake used the old link. Keep this explicit navigation until
  // the first complete view, alongside any unrelated offline edits.
  if (needsStateReplay || !views.current) unsent.__palier_popstate__ = fields;
  else send("__palier_popstate__", fields);
}
addEventListener("popstate", followLocation);

const receive = {
  query: message => syncFilters(message.params),
  hello(message) {
    const hadPrior = Boolean(sid);
    const nextContext = validReplayContext(message.replay_context) ? message.replay_context : null;
    const stored = readStoredReplayContext();
    // When the very first write was refused, only the live tab can prove
    // continuity. An actual disagreement with storage must still purge it.
    const storedMatches = !stored.ok || stored.value === nextContext ||
      (contextVerified && memoryOnly && stored.value === null);
    const sameContext = Boolean(nextContext && replayContext === nextContext && storedMatches);
    if (!sameContext) {
      purgeIdentityState(nextContext);
    } else {
      // A reconnect can resume the session which is *still mounting*.
      // Keep the original recovery intent until replayWhenReady consumes it.
      if (hadPrior && message.resumed === false) needsStateReplay = true;
      if (hadPrior && !contextVerified && message.resumed === true) restoreUnsent = true;
      if (sid !== message.sid) conversations.receive({op: "chat_snapshot", chats: {}});
      conversations.waiting = false;
      contextVerified = true;
    }
    sid = message.sid;
    try { sessionStorage.setItem(SESSION_KEY, sid); } catch { /* storage disabled */ }
  },
  snapshot(message) {
    feedback.reset();
    syncFilters(message.query, true);
    const kept = new Set(message.elements.map((e) => e.id));
    for (const id of [...elements.keys()]) if (!kept.has(id)) {
      if (!needsStateReplay) delete unsent[id];
      remove(id);
    }
    page(message.page);
    message.elements.forEach(set);
    if (!needsStateReplay && dropObsoleteEdits()) warnUnrestored();
    for (const { view } of elements.values()) view.reconnect?.();
    run(message.run);
    replayWhenReady(message.run);
  },
  set,
  del: (message) => remove(message.id),
  page: (message) => page(message.page),
  run(message) {
    run(message.run);
    // A fresh worker sends an empty snapshot, then individual set and run frames.
    replayWhenReady(message.run);
  },
  toast: (message) => showToast(message.body, message.icon),
};

function nativeUnavailable() {
  // An open socket may not yet have received its replacement snapshot.
  return !views.current || socket?.readyState !== WebSocket.OPEN;
}

function send(id, value) {
  // A click is not a value to be replayed after an offline interval.
  if ((needsStateReplay || nativeUnavailable()) && !canReplay(elements.get(id))) {
    showToast(french() ? "Connexion interrompue. Vérifiez la vue avant de recommencer." : "Connection lost. Check the view before trying again.", "!");
    return false;
  }
  unsent[id] = value;
  if (needsStateReplay || nativeUnavailable()) rememberOfflineContract(id);
  const accepted = flush();
  if (accepted !== false) rememberWidgetValue(id, value);
  return accepted;
}

function flush() {
  if (needsStateReplay || socket?.readyState !== WebSocket.OPEN || nativeUnavailable()) return;
  const batch = Object.keys(unsent).length ? { ...unsent } : null;
  lastDropReason = null;
  const accepted = views.send(batch, payload => {
    const navigationOnly = payload.__palier_popstate__ &&
      !Object.keys(payload).some(id => elements.get(id)?.data.props.url_bound);
    historyIntent = navigationOnly ? payload.__palier_event__.id : null;
    socket.send(JSON.stringify(payload));
    markTransmitted(payload);
    feedback.sent(payload);
  }) !== false;
  if (!accepted && !lastDropReason) {
    showToast(french() ? "Vue en cours de mise à jour. Action non envoyée." : "View updating. Action not sent.", "!");
  }
  for (const id of Object.keys(unsent)) delete unsent[id];
  return accepted;
}

function setOffline(offline) {
  document.getElementById("offline").hidden = !offline;
  document.body.classList.toggle("offline", offline);
  if (offline) { trackActivity(false); feedback.reset(); }
}

function scheduleReconnect(delayMs = Math.min(5000, 250 * 2 ** retry++)) {
  clearTimeout(reconnectTimer);
  reconnectTimer = setTimeout(connect, delayMs);
}

async function checkForeignSession(checkedSid, epoch) {
  const controller = typeof AbortController === "function" ? new AbortController() : null;
  const timer = controller ? setTimeout(() => controller.abort(), 2000) : null;
  try {
    const response = await fetch(`${location.pathname}session-check`, {
      method: "GET",
      mode: "same-origin",
      redirect: "error",
      credentials: "same-origin",
      cache: "no-store",
      headers: { "X-Palier-Session": checkedSid },
      signal: controller?.signal,
    });
    if (connectEpoch !== epoch || sid !== checkedSid) return false;
    // Clear the stored sid only on the server's explicit authenticated mismatch
    // signal; never infer an identity change from network drops, 401, or 5xx.
    if (response.status === 403 && response.headers?.get("X-Palier-Session-Mismatch") === "1") {
      purgeIdentityState(null);
      sid = null;
      try { sessionStorage.removeItem(SESSION_KEY); } catch { /* storage disabled */ }
      retry = 0;
      return true;
    }
  } catch {
    // Offline proxy, timeout, or transport failure: keep sid for resume.
  } finally {
    if (timer !== null) clearTimeout(timer);
  }
  return false;
}

function connect() {
  clearTimeout(reconnectTimer);
  reconnectTimer = null;
  const epoch = ++connectEpoch;
  // History.replaceState may also change the address without a popstate.
  delete unsent.__palier_popstate__; // the new handshake carries the current link
  if (filterSearch !== location.search) {
    discardPreviousLink();
    filterSearch = location.search;
  }
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  const params = new URLSearchParams(location.search);
  if (sid) params.set("sid", sid);
  const qs = params.toString();
  socket = new WebSocket(`${scheme}://${location.host}${location.pathname}ws${qs ? `?${qs}` : ""}`);
  const address = location.search;
  socket.onopen = () => {
    // The handshake commits to the query string captured by connect().
    if (address !== location.search) {
      socket.onmessage = null;
      socket.close();
      return;
    }
    retry = 0;
    setOffline(false);
  };
  socket.onmessage = (event) => {
    const message = JSON.parse(event.data);
    if (needsStateReplay) followLocation();
    if (conversations.receive(message)) return;
    views.receive(message, item => receive[item.op]?.(item), (reason, queued) => {
      if (reason === "protocol_version") {
        socket.onclose = null;
        views.reset(null);
        setOffline(true);
        document.getElementById("offline").textContent = french() ? "Version de Palier incompatible. Rechargez la page." : "Incompatible Palier version. Reload the page.";
      } else {
        preserveReplayable(queued);
      }
      socket.close();
    });
    if (message.op === "run" && !message.run?.busy && !message.run?.rejected) flush();
    roots.sidebar.hidden = fold.hidden = !roots.sidebar.childElementCount;
    if (message.op === "snapshot" && !needsStateReplay && contextVerified) flush();
  };
  socket.onclose = (event) => {
    if (connectEpoch !== epoch) return;
    conversations.disconnect();
    if (views.current) {
      preserveReplayable(views.outgoing[0]);
      for (const id of Object.keys(unsent)) {
        // A partial snapshot can be missing an otherwise valid field.
        // Retain only known edits; never queue an action across a drop.
        if (needsStateReplay && offlineContracts.has(id)) continue;
        if (!canReplay(elements.get(id))) delete unsent[id];
      }
      views.reset(null);
    }
    setOffline(true);
    if (event?.code === 1006 && !event.wasClean && sid) {
      const checkedSid = sid;
      checkForeignSession(checkedSid, epoch).then((replaced) => {
        if (connectEpoch !== epoch) return;
        scheduleReconnect(replaced ? 0 : undefined);
      });
      return;
    }
    scheduleReconnect();
  };
}

connect();
