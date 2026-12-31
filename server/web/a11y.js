// Headless keyboard accessibility & progressive view-transition primitives (zero dependencies).

const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
const DEFAULT_ACTIVE = '[aria-selected="true"], [aria-checked="true"], [aria-pressed="true"], .active';
const rovingHandles = new WeakMap();

function isDisabledOrHidden(el) {
  if (!el || el.disabled || el.hidden) return true;
  if (el.getAttribute?.("disabled") != null || el.getAttribute?.("aria-disabled") === "true") return true;
  if (el.hasAttribute?.("hidden") || el.closest?.("[hidden]")) return true;
  if (typeof getComputedStyle === "function") {
    try {
      const st = getComputedStyle(el);
      if (st && (st.display === "none" || st.visibility === "hidden")) return true;
    } catch { /* non-DOM node */ }
  }
  return false;
}

function isRtl(container) {
  if (typeof getComputedStyle === "function") {
    try {
      const dir = getComputedStyle(container)?.direction;
      if (dir) return dir === "rtl";
    } catch { /* fallback to dir attribute */ }
  }
  return container.dir === "rtl" || container.getAttribute?.("dir") === "rtl";
}

function matchItem(target, selector) {
  return target?.matches?.(selector) ? target : target?.closest?.(selector) ?? null;
}

/** Roving tabindex navigation (Arrow keys, Home, End) with RTL support. Idempotent per container. */
export function attachRovingFocus(container, itemSelector, options = {}) {
  if (!container) return { sync() {}, detach() {} };
  rovingHandles.get(container)?.detach();
  const { orientation = "horizontal", loop = true, activeSelector = DEFAULT_ACTIVE, onMove = null } = options;

  const getAll = () => [...container.querySelectorAll(itemSelector)];
  const getEnabled = () => getAll().filter((el) => !isDisabledOrHidden(el));
  const applyTabIndex = (current, all, enabled) => {
    for (const el of all) el.setAttribute("tabindex", "-1");
    const target = current && enabled.includes(current) ? current : enabled[0];
    if (target) target.setAttribute("tabindex", "0");
  };

  const sync = () => {
    const all = getAll();
    const enabled = all.filter((el) => !isDisabledOrHidden(el));
    if (!enabled.length) { all.forEach((el) => el.setAttribute("tabindex", "-1")); return; }
    const activeEl = (container.ownerDocument || (typeof document !== "undefined" ? document : null))?.activeElement;
    const chosen = enabled.includes(activeEl)
      ? activeEl
      : (activeSelector ? enabled.find((el) => el.matches?.(activeSelector)) ?? null : null);
    applyTabIndex(chosen ?? enabled[0], all, enabled);
  };

  const onKeyDown = (event) => {
    const enabled = getEnabled();
    const idx = enabled.indexOf(matchItem(event.target, itemSelector));
    if (idx < 0) return;

    const rtl = isRtl(container);
    const horiz = orientation === "horizontal" || orientation === "both";
    const vert = orientation === "vertical" || orientation === "both";
    let nextIdx = -1;
    if (horiz && event.key === (rtl ? "ArrowLeft" : "ArrowRight")) nextIdx = idx + 1;
    else if (horiz && event.key === (rtl ? "ArrowRight" : "ArrowLeft")) nextIdx = idx - 1;
    else if (vert && event.key === "ArrowDown") nextIdx = idx + 1;
    else if (vert && event.key === "ArrowUp") nextIdx = idx - 1;
    else if (event.key === "Home") nextIdx = 0;
    else if (event.key === "End") nextIdx = enabled.length - 1;
    else return;

    event.preventDefault();
    nextIdx = loop
      ? (nextIdx + enabled.length) % enabled.length
      : Math.max(0, Math.min(enabled.length - 1, nextIdx));
    const next = enabled[nextIdx];
    applyTabIndex(next, getAll(), enabled);
    next.focus?.();
    onMove?.(next);
  };

  const onFocusIn = (event) => {
    const enabled = getEnabled();
    const target = matchItem(event.target, itemSelector);
    if (target && enabled.includes(target)) applyTabIndex(target, getAll(), enabled);
  };

  container.addEventListener("keydown", onKeyDown);
  container.addEventListener("focusin", onFocusIn);
  sync();

  const handle = {
    sync,
    detach() {
      container.removeEventListener("keydown", onKeyDown);
      container.removeEventListener("focusin", onFocusIn);
      if (rovingHandles.get(container) === handle) rovingHandles.delete(container);
    },
  };
  rovingHandles.set(container, handle);
  return handle;
}

/** Focus trap for dialogs/popovers: loops Tab/Shift+Tab, handles Escape, restores focus on release. */
export function createFocusScope(container, { triggerEl = null, onEscape = null, autoFocus = true } = {}) {
  if (!container) return { release() {} };
  let released = false;
  const addedTabIndex = !container.hasAttribute?.("tabindex");
  const getFocusable = () => [...container.querySelectorAll(FOCUSABLE)].filter((el) => !isDisabledOrHidden(el));
  const focusSelf = () => {
    if (!container.hasAttribute?.("tabindex")) container.setAttribute("tabindex", "-1");
    container.focus?.();
  };

  const release = () => {
    if (released) return;
    released = true;
    container.removeEventListener("keydown", onKeyDown);
    if (addedTabIndex && container.getAttribute?.("tabindex") === "-1") container.removeAttribute?.("tabindex");
    if (triggerEl?.isConnected) triggerEl.focus?.();
  };

  const onKeyDown = (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation?.();
      onEscape?.();
      release();
      return;
    }
    if (event.key !== "Tab") return;
    const items = getFocusable();
    if (!items.length) { event.preventDefault(); focusSelf(); return; }
    const active = (container.ownerDocument || (typeof document !== "undefined" ? document : null))?.activeElement;
    // WebKit can skip checkboxes during native Tab navigation. Keep both
    // directions inside the open scope, including the intermediate items.
    event.preventDefault();
    const current = items.indexOf(active);
    const start = current < 0 && event.shiftKey ? 0 : current;
    items[(start + (event.shiftKey ? -1 : 1) + items.length) % items.length].focus?.();
  };

  container.addEventListener("keydown", onKeyDown);
  if (autoFocus) { const items = getFocusable(); (items[0] ? items[0].focus?.() : focusSelf()); }
  return { release };
}

/** Wraps a DOM update in `document.startViewTransition` when supported and motion is allowed. */
export function withViewTransition(fn) {
  const doc = typeof document !== "undefined" ? document : null;
  const reduced = typeof window !== "undefined" && window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
  return doc && typeof doc.startViewTransition === "function" && !reduced ? doc.startViewTransition(fn) : fn();
}
