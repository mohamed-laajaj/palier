from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "server" / "web"

HARNESS = r"""
import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { pathToFileURL } from "node:url";

const [appUrl, scenario] = process.argv.slice(2);
globalThis.crypto ??= webcrypto;

const listeners = new Map();
const addEventListener = (type, fn) => {
  if (!listeners.has(type)) listeners.set(type, []);
  listeners.get(type).push(fn);
};
globalThis.addEventListener = addEventListener;
globalThis.removeEventListener = () => {};

function createStorage(failing = false) {
  const map = new Map();
  const guard = () => { if (failing) throw new Error("storage disabled"); };
  return {
    getItem(k) { guard(); return map.has(k) ? map.get(k) : null; },
    setItem(k, v) { guard(); map.set(k, String(v)); },
    removeItem(k) { guard(); map.delete(k); },
    get length() { guard(); return map.size; },
    key(i) { guard(); return [...map.keys()][i] ?? null; },
    _dump() { return Object.fromEntries(map.entries()); },
    _raw: map,
  };
}

class FakeClassList {
  constructor() { this.set = new Set(); }
  add(...names) { names.forEach(n => n && this.set.add(n)); }
  remove(...names) { names.forEach(n => this.set.delete(n)); }
  contains(n) { return this.set.has(n); }
  toggle(n, force) {
    if (force === undefined) {
      if (this.set.has(n)) { this.set.delete(n); return false; }
      this.set.add(n); return true;
    }
    if (force) this.set.add(n); else this.set.delete(n);
    return Boolean(force);
  }
}

class FakeElement {
  constructor(tag, id = "") {
    this.tagName = String(tag).toUpperCase();
    this.localName = String(tag).toLowerCase();
    this.id = id;
    this.attrs = new Map();
    this.dataset = {};
    this.children = [];
    this.parentNode = null;
    this.classList = new FakeClassList();
    this.style = {
      props: new Map(),
      setProperty(k, v) { this.props.set(k, String(v)); },
      removeProperty(k) { this.props.delete(k); },
    };
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.value = "";
    this.title = "";
    this.textContent = "";
    this.eventListeners = new Map();
    this.blurred = 0;
  }
  get childElementCount() { return this.children.length; }
  get childNodes() { return this.children; }
  get isConnected() {
    if (this === doc.body || this === doc.head || this === doc.documentElement) return true;
    return this.parentNode ? this.parentNode.isConnected : false;
  }
  get nextElementSibling() {
    if (!this.parentNode) return null;
    const idx = this.parentNode.children.indexOf(this);
    return idx >= 0 ? (this.parentNode.children[idx + 1] ?? null) : null;
  }
  get firstChild() { return this.children[0] ?? null; }
  get firstElementChild() { return this.children[0] ?? null; }
  get lastElementChild() { return this.children.at(-1) ?? null; }
  get attributes() {
    const items = [];
    for (const [name, value] of this.attrs.entries()) items.push({ name, value });
    return items;
  }
  get className() { return [...this.classList.set].join(" "); }
  set className(v) {
    this.classList.set.clear();
    String(v || "").split(/\s+/).filter(Boolean).forEach(n => this.classList.set.add(n));
  }
  setAttribute(name, value) {
    const s = String(value);
    this.attrs.set(name, s);
    if (name === "id") this.id = s;
    if (name === "class") this.className = s;
    if (name.startsWith("data-")) {
      const key = name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      this.dataset[key] = s;
    }
  }
  getAttribute(name) { return this.attrs.get(name) ?? null; }
  hasAttribute(name) { return this.attrs.has(name); }
  removeAttribute(name) { this.attrs.delete(name); }
  addEventListener(type, fn) {
    if (!this.eventListeners.has(type)) this.eventListeners.set(type, []);
    this.eventListeners.get(type).push(fn);
  }
  removeEventListener(type, fn) {
    const list = this.eventListeners.get(type);
    if (!list) return;
    const idx = list.indexOf(fn);
    if (idx >= 0) list.splice(idx, 1);
  }
  dispatch(type, event = {}) {
    const evt = { target: this, preventDefault() {}, stopPropagation() {}, ...event };
    const handler = this["on" + type];
    if (typeof handler === "function") handler.call(this, evt);
    for (const fn of this.eventListeners.get(type) ?? []) fn.call(this, evt);
  }
  append(...nodes) {
    for (const n of nodes) {
      if (n == null) continue;
      if (typeof n === "string") {
        this.children.push({ nodeType: 3, textContent: n, parentNode: this, remove() {
          const i = this.parentNode?.children.indexOf(this) ?? -1;
          if (i >= 0) this.parentNode.children.splice(i, 1);
        }});
        continue;
      }
      if (n.parentNode) n.remove();
      n.parentNode = this;
      this.children.push(n);
    }
  }
  prepend(...nodes) {
    for (const n of nodes.reverse()) {
      if (n == null) continue;
      if (n.parentNode) n.remove();
      n.parentNode = this;
      this.children.unshift(n);
    }
  }
  insertBefore(node, ref) {
    if (node.parentNode) node.remove();
    node.parentNode = this;
    const idx = ref ? this.children.indexOf(ref) : -1;
    if (idx < 0) this.children.push(node);
    else this.children.splice(idx, 0, node);
  }
  before(node) {
    if (!this.parentNode) return;
    this.parentNode.insertBefore(node, this);
  }
  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
  }
  replaceWith(next) {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) {
      next.parentNode = this.parentNode;
      this.parentNode.children[idx] = next;
      this.parentNode = null;
    }
  }
  replaceChildren(...nodes) {
    for (const old of this.children) if (old && typeof old === "object") old.parentNode = null;
    this.children = [];
    this.append(...nodes);
  }
  contains(target) {
    if (target === this) return true;
    for (const child of this.children) {
      if (child instanceof FakeElement && child.contains(target)) return true;
    }
    return false;
  }
  querySelectorAll(sel) {
    const out = [];
    const match = el => {
      if (sel.startsWith("#")) return el.id === sel.slice(1);
      if (sel.startsWith(".")) return el.classList.contains(sel.slice(1));
      return el.localName === sel.toLowerCase();
    };
    const walk = node => {
      for (const child of node.children) {
        if (child instanceof FakeElement) {
          if (match(child)) out.push(child);
          walk(child);
        }
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] ?? null; }
  focus() { doc.activeElement = this; }
  blur() {
    this.blurred++;
    if (doc.activeElement === this) doc.activeElement = doc.body;
    // Simulate a browser firing change synchronously during blur when typing.
    if (this._blurChange) {
      this._blurChange = false;
      this.dispatch("change");
    }
  }
  matches() { return false; }
  closest() { return null; }
  setCustomValidity() {}
  checkValidity() { return true; }
  reportValidity() { return true; }
  getBoundingClientRect() { return { top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 }; }
  animate() { return { cancel() {} }; }
}

const byId = new Map();
const makeShell = (tag, id) => {
  const el = new FakeElement(tag, id);
  byId.set(id, el);
  return el;
};

const html = makeShell("html", "html");
const head = makeShell("head", "head");
const body = makeShell("body", "body");
const offline = makeShell("div", "offline");
offline.hidden = true;
const shell = makeShell("div", "shell");
const sidebar = makeShell("aside", "sidebar");
const main = makeShell("main", "main");
const runEl = makeShell("output", "run");
const fold = makeShell("button", "fold");
const theme = makeShell("button", "theme");
const toasts = makeShell("div", "toasts");
const brand = makeShell("div", "brand");
const brandCustom = makeShell("div", "brand-custom");
shell.append(sidebar, main);
body.append(offline, runEl, fold, theme, shell, toasts, brand, brandCustom);
html.append(head, body);

const doc = {
  documentElement: html,
  head,
  body,
  title: "Palier",
  activeElement: body,
  createElement: tag => new FakeElement(tag),
  createElementNS: (_ns, tag) => new FakeElement(tag),
  createTextNode: data => ({ nodeType: 3, textContent: String(data), appendData(t) { this.textContent += t; }, remove() {} }),
  getElementById: id => {
    const el = byId.get(id);
    if (el) return el.isConnected ? el : null;
    return html.querySelector("#" + id);
  },
  addEventListener,
  removeEventListener: () => {},
  dispatchEvent: () => {},
};
globalThis.document = doc;
globalThis.HTMLElement = FakeElement;
globalThis.Element = FakeElement;
globalThis.Event = class Event { constructor(type) { this.type = type; } };
globalThis.location = {
  protocol: "http:",
  host: "127.0.0.1:8600",
  pathname: "/",
  search: "",
  hash: "",
  href: "http://127.0.0.1:8600/",
};
globalThis.history = {
  state: null,
  replaceState(_s, _t, url) {
    const parsed = new URL(String(url), "http://127.0.0.1:8600/");
    globalThis.location.href = parsed.href;
    globalThis.location.search = parsed.search;
    globalThis.location.pathname = parsed.pathname;
  },
  pushState(s, t, url) { this.replaceState(s, t, url); },
};
globalThis.window = globalThis;
globalThis.parent = globalThis;
globalThis.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
globalThis.requestAnimationFrame = cb => { cb(); return 1; };
globalThis.cancelAnimationFrame = () => {};

const timers = [];
globalThis.setTimeout = (fn, ms = 0) => {
  const entry = { fn, ms, cleared: false };
  timers.push(entry);
  return entry;
};
globalThis.clearTimeout = entry => { if (entry) entry.cleared = true; };
function flushTimers(maxMs = 100) {
  const pending = timers.splice(0);
  for (const entry of pending) {
    if (entry.cleared) continue;
    if (entry.ms <= maxMs) entry.fn();
    else timers.push(entry);
  }
}
function flushTimersMin(minMs) {
  const pending = timers.splice(0);
  for (const entry of pending) {
    if (entry.cleared) continue;
    if (entry.ms >= minMs) entry.fn();
    else timers.push(entry);
  }
}

const storageDisabled = scenario === "storage_disabled";
const sessionStore = createStorage(storageDisabled);
const localStore = createStorage(false);
globalThis.sessionStorage = sessionStore;
globalThis.localStorage = localStore;

const fetchCalls = [];
let fetchHandler = async (url, init) => {
  fetchCalls.push({ url: String(url), method: init?.method ?? "GET", headers: init?.headers ?? {}, cache: init?.cache ?? null, credentials: init?.credentials ?? null });
  return { ok: true, status: 200, headers: new Headers(), async json() { return { id: "fake-upload-receipt" }; } };
};
globalThis.fetch = (url, init) => fetchHandler(url, init);
const sockets = [];
class FakeWebSocket {
  static OPEN = 1;
  static CLOSED = 3;
  constructor(url) {
    this.url = url;
    this.readyState = FakeWebSocket.OPEN;
    this.sent = [];
    sockets.push(this);
  }
  send(data) { this.sent.push(JSON.parse(data)); }
  close(event) {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.(event);
  }
  recv(obj) { this.onmessage?.({ data: JSON.stringify(obj) }); }
}
globalThis.WebSocket = FakeWebSocket;

const CTX_A = "a".repeat(64);
const CTX_B = "b".repeat(64);
const SESSION_KEY = "palier-session:/";
const CACHE_KEY = "palier-widget-state:/";
const CTX_KEY = "palier-replay-context:/";

const stamp = (generation, revision, extra = {}) => ({ v: 1, generation, revision, ...extra });
const hello = (ws, sid, resumed, replay_context) => {
  const msg = { op: "hello", sid, resumed };
  if (replay_context !== undefined) msg.replay_context = replay_context;
  ws.recv(msg);
};
const snap = (ws, gen, rev, elements, page = { title: "Test", locale: "en" }) => ws.recv({
  op: "snapshot",
  elements,
  page,
  query: null,
  run: { busy: false, native: stamp(gen, rev) },
});
const runDone = (ws, gen, rev, base, event) => {
  ws.recv({ op: "run", run: { busy: true, native: stamp(gen, base) } });
  const nat = { ...stamp(gen, rev), base };
  if (event) nat.event = event;
  ws.recv({ op: "run", run: { busy: false, native: nat } });
};

const noteEl = (val = "", extra = {}) => ({
  id: "k:note",
  parent: "main",
  order: [0],
  kind: "text_input",
  widget: true,
  props: { label: "Note", value: val, disabled: false, ...extra },
});
const regionEl = (val = "Nord") => ({
  id: "k:region",
  parent: "main",
  order: [1],
  kind: "selectbox",
  widget: true,
  props: { label: "Region", options: ["Nord", "Sud", "Est"], value: val, url_bound: true, disabled: false },
});
const sliderEl = (val = 10, label = "Level") => ({
  id: "k:level",
  parent: "main",
  order: [2],
  kind: "slider",
  widget: true,
  props: { label, min: 0, max: 100, step: 1, value: val, disabled: false },
});
const uploadEl = (token = "alice-upload-tok") => ({
  id: "k:file",
  parent: "main",
  order: [4],
  kind: "upload",
  widget: true,
  props: { label: "File", token, name: "", max_bytes: 1024, disabled: false },
});
const formEl = () => ({ id: "f:draft", parent: "main", order: [3], kind: "form", widget: false, props: {} });
const draftInputEl = () => ({
  id: "k:draft_note",
  parent: "f:draft",
  order: [0],
  kind: "text_input",
  widget: true,
  props: { label: "Draft", value: "", form: "submit_draft", disabled: false },
});
const draftSubmitEl = () => ({
  id: "submit_draft",
  parent: "f:draft",
  order: [1],
  kind: "button",
  widget: true,
  props: { label: "Submit", submit: "submit_draft", command: true, disabled: false, pending: false },
});

const findInput = id => main.children.find(n => n.dataset.id === id)?.querySelector("input")
  ?? main.querySelector("form")?.children.find(n => n.dataset.id === id)?.querySelector("input");
const findSubmit = id => main.querySelector("form")?.children.find(n => n.dataset.id === id)?.querySelector("button");

if (scenario === "legacy_cache_purged") {
  sessionStore.setItem(SESSION_KEY, "1".repeat(32));
  sessionStore.setItem(CACHE_KEY, JSON.stringify({ "k:note": "LEGACY_SECRET" }));
  // Intentionally no CTX_KEY present (upgrade from 1.0.1 or deleted context key).
  await import(appUrl);
  const ws = sockets.at(-1);
  hello(ws, "2".repeat(32), false, CTX_A);
  snap(ws, "g1", 1, [noteEl("")]);
  runDone(ws, "g1", 2, 1);
  assert.deepEqual(ws.sent, [], "legacy cache without context must never be replayed");
  assert.equal(sessionStore.getItem(CACHE_KEY), null);
  assert.equal(sessionStore.getItem(CTX_KEY), CTX_A);
}

if (scenario === "same_context_expiry_replays") {
  sessionStore.setItem(SESSION_KEY, "1".repeat(32));
  sessionStore.setItem(CTX_KEY, CTX_A);
  sessionStore.setItem(CACHE_KEY, JSON.stringify({ "k:note": "ALICE_SAVED" }));
  await import(appUrl);
  const ws = sockets.at(-1);
  hello(ws, "2".repeat(32), false, CTX_A);
  snap(ws, "g1", 1, [noteEl("")]);
  assert.equal(ws.sent.length, 1);
  assert.equal(ws.sent[0]["k:note"], "ALICE_SAVED");
  assert.equal(sessionStore.getItem(CTX_KEY), CTX_A);
  assert.equal(JSON.parse(sessionStore.getItem(CACHE_KEY))["k:note"], "ALICE_SAVED");
}

if (scenario === "reload_only_unsent" || scenario === "reload_incompatible") {
  await import(appUrl);
  const ws = sockets.at(-1), session = "1".repeat(32);
  hello(ws, session, false, CTX_A);
  snap(ws, "g1", 1, [noteEl("10")]);
  ws.close();
  const field = findInput("k:note");
  field.value = "12";
  field.dispatch("change");
  assert.deepEqual(ws.sent, []);

  // A new document has no in-memory queue, only the tab's storage.
  await import(appUrl + "?reload");
  const next = sockets.at(-1);
  hello(next, session, true, CTX_A);
  const incompatible = scenario === "reload_incompatible";
  snap(next, "g1", 2, [noteEl("10", incompatible ? {max_chars: 1} : {})]);
  assert.deepEqual(next.sent.map(m => m["k:note"]), incompatible ? [] : ["12"]);

  // Once transmitted, a stale cached edit cannot overwrite newer server state.
  await import(appUrl + "?reload-again");
  const last = sockets.at(-1);
  hello(last, session, true, CTX_A);
  snap(last, "g1", 3, [noteEl("server")]);
  assert.deepEqual(last.sent, []);
}

if (scenario === "same_context_preserves_queued_outgoing") {
  sessionStore.setItem(SESSION_KEY, "1".repeat(32));
  sessionStore.setItem(CTX_KEY, CTX_A);
  await import(appUrl);
  const ws1 = sockets.at(-1);
  hello(ws1, "1".repeat(32), true, CTX_A);
  snap(ws1, "g1", 1, [noteEl("")]);

  // Two edits in one turn: "10" is in flight (views.sent), "12" waits in views.outgoing[0].
  const noteIn = findInput("k:note");
  noteIn.value = "10";
  noteIn.dispatch("change");
  noteIn.value = "12";
  noteIn.dispatch("change");
  assert.deepEqual(ws1.sent.map(m => m["k:note"]), ["10"]);
  assert.equal(JSON.parse(sessionStore.getItem(CACHE_KEY))["k:note"], "12");

  // Reconnect on the same SID and context (resumed: true): "12" must survive and be sent once.
  ws1.close();
  flushTimersMin(250);
  const ws2 = sockets.at(-1);
  hello(ws2, "1".repeat(32), true, CTX_A);
  snap(ws2, "g1", 2, [noteEl("10")]);
  assert.deepEqual(ws2.sent.map(m => m["k:note"]), ["12"]);
  assert.equal(JSON.parse(sessionStore.getItem(CACHE_KEY))["k:note"], "12");
}

if (scenario === "same_context_drops_incompatible_queued_outgoing") {
  sessionStore.setItem(SESSION_KEY, "1".repeat(32));
  sessionStore.setItem(CTX_KEY, CTX_A);
  await import(appUrl);
  const ws1 = sockets.at(-1);
  hello(ws1, "1".repeat(32), true, CTX_A);
  snap(ws1, "g1", 1, [noteEl("", { max_chars: 20 })]);

  const noteIn = findInput("k:note");
  noteIn.value = "FIRST";
  noteIn.dispatch("change");
  noteIn.value = "TOO_LONG_PENDING";
  noteIn.dispatch("change");
  ws1.close();
  flushTimersMin(250);
  const ws2 = sockets.at(-1);
  hello(ws2, "1".repeat(32), true, CTX_A);
  // Server tightened max_chars -> queued edit is now incompatible and must not be replayed.
  snap(ws2, "g1", 2, [noteEl("", { max_chars: 5 })]);
  assert.deepEqual(ws2.sent, []);
}

if (scenario === "same_context_resync_preserves_outgoing_only") {
  sessionStore.setItem(SESSION_KEY, "1".repeat(32));
  sessionStore.setItem(CTX_KEY, CTX_A);
  await import(appUrl);
  const ws1 = sockets.at(-1);
  hello(ws1, "1".repeat(32), true, CTX_A);
  snap(ws1, "g1", 1, [noteEl(""), formEl(), draftInputEl(), draftSubmitEl()]);

  const noteIn = findInput("k:note");
  noteIn.value = "10";
  noteIn.dispatch("change");
  noteIn.value = "12";
  noteIn.dispatch("change");
  // Trigger a resync via missing receipt/invalid stamp before ws1.close().
  ws1.recv({ op: "run", run: { busy: false, native: { ...stamp("g1", 9), base: 8 } } });
  flushTimersMin(250);
  const ws2 = sockets.at(-1);
  hello(ws2, "1".repeat(32), true, CTX_A);
  snap(ws2, "g1", 2, [noteEl("10"), formEl(), draftInputEl(), draftSubmitEl()]);
  assert.deepEqual(ws2.sent.map(m => m["k:note"]), ["12"]);
  assert.ok(!ws2.sent.some(m => "submit_draft" in m));
}

if (scenario === "current_url_beats_offline_edit") {
  sessionStore.setItem(SESSION_KEY, "1".repeat(32));
  sessionStore.setItem(CTX_KEY, CTX_A);
  await import(appUrl);
  const ws1 = sockets.at(-1);
  hello(ws1, "1".repeat(32), false, CTX_A);
  snap(ws1, "g1", 1, [regionEl("Nord")]);
  ws1.close();
  const select = main.children.find(n => n.dataset.id === "k:region").querySelector("select");
  select.value = "Sud";
  select.dispatch("change");
  history.replaceState(null, "", "/?region=Est");
  flushTimersMin(250);
  const ws2 = sockets.at(-1);
  assert.equal(new URL(ws2.url).searchParams.get("region"), "Est");
  hello(ws2, "2".repeat(32), false, CTX_A);
  snap(ws2, "g2", 1, [regionEl("Est")]);
  assert.deepEqual(ws2.sent, [], "current URL must beat an offline url_bound edit");
}

if (scenario === "same_context_keeps_offline_url_edit") {
  sessionStore.setItem(SESSION_KEY, "1".repeat(32));
  sessionStore.setItem(CTX_KEY, CTX_A);
  await import(appUrl);
  const ws1 = sockets.at(-1);
  hello(ws1, "1".repeat(32), false, CTX_A);
  snap(ws1, "g1", 1, [regionEl("Nord")]);
  ws1.recv({ op: "query", params: { region: ["Nord"] } }); // the server publishes url= fields
  ws1.close();
  const select = main.children.find(n => n.dataset.id === "k:region").querySelector("select");
  select.value = "Sud";
  select.dispatch("change");
  flushTimersMin(250);
  const ws2 = sockets.at(-1);
  assert.equal(new URL(ws2.url).searchParams.get("region"), "Nord");
  hello(ws2, "2".repeat(32), false, CTX_A);
  // A fresh worker starts with an empty, unfinished snapshot.
  ws2.recv({ op: "snapshot", elements: [], page: null, query: null, run: null });
  ws2.recv({ op: "run", run: { busy: true, native: stamp("g2", 0) } });
  ws2.recv({ op: "set", ...regionEl("Nord") });
  ws2.recv({ op: "run", run: { busy: false, native: { ...stamp("g2", 1), base: 0 } } });
  assert.deepEqual(ws2.sent.map(m => m["k:region"]), ["Sud"], "an offline URL edit without navigation must survive");
}

if (scenario === "offline_back_beats_url_edit" || scenario === "offline_url_edit_after_back" || scenario === "queued_url_edit_survives_drop") {
  await import(appUrl);
  const ws1 = sockets.at(-1), session = "1".repeat(32);
  hello(ws1, session, false, CTX_A);
  snap(ws1, "g1", 1, [regionEl("Nord")]);
  ws1.recv({ op: "query", params: { region: ["Nord"] } }); // the server publishes url= fields
  const select = main.children.find(n => n.dataset.id === "k:region").querySelector("select");
  const choose = value => { select.value = value; select.dispatch("change"); };
  const back = () => {
    history.replaceState(null, "", "/?region=Est");
    for (const fn of listeners.get("popstate") ?? []) fn({}); // a real Back fires popstate
  };
  const queued = scenario === "queued_url_edit_survives_drop";
  if (queued) { choose("Est"); choose("Sud"); } // Est is in flight, Sud waits
  ws1.close();
  if (scenario === "offline_back_beats_url_edit") { choose("Sud"); back(); }
  if (scenario === "offline_url_edit_after_back") { back(); choose("Sud"); }
  flushTimersMin(250);
  const ws2 = sockets.at(-1);
  hello(ws2, session, true, CTX_A);
  snap(ws2, "g1", 2, [regionEl("Est")]);
  const wanted = scenario === "offline_back_beats_url_edit" ? [] : ["Sud"];
  assert.deepEqual(ws2.sent.map(m => m["k:region"]), wanted, "the latest gesture, edit or navigation, must win");
}

if (scenario === "interrupted_reload_keeps_edit" || scenario === "interrupted_restart_keeps_edit") {
  const restart = scenario === "interrupted_restart_keeps_edit";
  await import(appUrl);
  const ws = sockets.at(-1), session = "1".repeat(32), fresh = restart ? "2".repeat(32) : session;
  hello(ws, session, false, CTX_A);
  snap(ws, "g1", 1, [noteEl("10")]);
  ws.close();
  const field = findInput("k:note");
  field.value = "12";
  field.dispatch("change");
  await import(appUrl + "?reload");
  const first = sockets.at(-1);
  hello(first, fresh, !restart, CTX_A);
  // The connection drops again before the first complete screen.
  first.recv({ op: "snapshot", elements: restart ? [] : [noteEl("10")], page: null, query: null, run: { busy: true, native: stamp("g2", 1) } });
  first.close();
  flushTimersMin(250);
  const last = sockets.at(-1);
  hello(last, fresh, true, CTX_A);
  snap(last, "g2", 2, [noteEl(restart ? "" : "10")]);
  assert.deepEqual(last.sent.map(m => m["k:note"]), ["12"]);
}

if (scenario === "back_during_mount" || scenario === "replace_during_mount") {
  await import(appUrl);
  const ws = sockets.at(-1);
  hello(ws, "1".repeat(32), false, CTX_A);
  snap(ws, "g1", 1, [noteEl("10"), regionEl()]);
  ws.recv({op:"query", params:{region:["Nord"]}});
  ws.close();
  const field = findInput("k:note");
  field.value = "12";
  field.dispatch("change");
  const region = main.children.find(n => n.dataset.id === "k:region").querySelector("select");
  region.value = "Sud";
  region.dispatch("change");
  flushTimersMin(250);
  const fresh = sockets.at(-1);
  hello(fresh, "2".repeat(32), false, CTX_A);
  fresh.recv({op:"snapshot", elements:[], page:null, run:{busy:true, native:stamp("g2", 0)}});
  history.replaceState(null, "", "/?region=Est");
  if (scenario === "back_during_mount") for (const fn of listeners.get("popstate") ?? []) fn({});
  fresh.recv({op:"query", params:{region:["Nord"]}});
  fresh.recv({op:"set", ...noteEl("10")});
  fresh.recv({op:"set", ...regionEl()});
  fresh.recv({op:"run", run:{busy:false, native:{...stamp("g2", 1), base:0}}});
  assert.equal(location.search, "?region=Est");
  assert.equal(fresh.sent.length, 1);
  assert.deepEqual(fresh.sent[0].__palier_popstate__, {region:["Est"]});
  assert.equal(fresh.sent[0]["k:region"], undefined);
  assert.equal(fresh.sent[0]["k:note"], "12");
}

if (scenario === "back_beats_queued_url_edit" || scenario === "drop_keeps_back_over_queued_url_edit") {
  await import(appUrl);
  const ws = sockets.at(-1), session = "1".repeat(32);
  hello(ws, session, false, CTX_A);
  snap(ws, "g1", 1, [regionEl("Nord")]);
  ws.recv({op:"query", params:{region:["Nord"]}});
  // A calculation is running: the choice waits in the view queue, then Back supersedes it.
  ws.recv({op:"run", run:{busy:true, native:stamp("g1", 1)}});
  const region = main.children.find(n => n.dataset.id === "k:region").querySelector("select");
  region.value = "Sud";
  region.dispatch("change");
  history.replaceState(null, "", "/?region=Est");
  for (const fn of listeners.get("popstate") ?? []) fn({});
  assert.deepEqual(ws.sent, []);
  if (scenario === "back_beats_queued_url_edit") {
    ws.recv({op:"run", run:{busy:false, native:{...stamp("g1", 2), base:1}}});
    assert.deepEqual(ws.sent.map(m => [m["k:region"], m.__palier_popstate__]), [[undefined, {region:["Est"]}]]);
  } else {
    ws.close();
    flushTimersMin(250);
    const next = sockets.at(-1);
    hello(next, session, true, CTX_A);
    snap(next, "g1", 2, [regionEl("Est")]);
    assert.deepEqual(next.sent, [], "the superseded choice must not come back");
  }
}

if (scenario === "back_and_forward_restores_field") {
  await import(appUrl);
  const ws = sockets.at(-1);
  hello(ws, "1".repeat(32), false, CTX_A);
  snap(ws, "g1", 1, [regionEl("Nord")]);
  ws.recv({op:"query", params:{region:["Nord"]}});
  ws.recv({op:"run", run:{busy:true, native:stamp("g1", 1)}});
  const region = main.children.find(n => n.dataset.id === "k:region").querySelector("select");
  region.value = "Sud";
  region.dispatch("change");
  for (const link of ["Est", "Nord"]) {
    history.replaceState(null, "", "/?region=" + link);
    for (const fn of listeners.get("popstate") ?? []) fn({});
  }
  ws.recv({op:"run", run:{busy:false, native:{...stamp("g1", 2), base:1}}});
  assert.deepEqual(ws.sent.map(m => [m["k:region"], m.__palier_popstate__]), [[undefined, {region:["Nord"]}]]);
  // The server already holds Nord: it commits without sending the field again.
  assert.equal(region.value, "Nord");
  // This history entry predates City. Echoing the now mounted default would
  // insert a new entry and discard Forward, even though no choice was made.
  ws.recv({op:"run", run:{busy:true, native:stamp("g1", 2)}});
  ws.recv({op:"query", params:{region:["Nord"], city:["A"]}});
  ws.recv({op:"run", run:{busy:false, native:{...stamp("g1", 3), base:2, event:ws.sent[0].__palier_event__.id}}});
  assert.equal(location.search, "?region=Nord");
  region.value = "Sud"; region.dispatch("change");
  ws.recv({op:"run", run:{busy:true, native:stamp("g1", 3)}});
  ws.recv({op:"query", params:{region:["Sud"], city:["A"]}});
  ws.recv({op:"run", run:{busy:false, native:{...stamp("g1", 4), base:3, event:ws.sent[1].__palier_event__.id}}});
  assert.equal(location.search, "?region=Sud&city=A");
}

if (scenario === "back_and_forward_restores_controls") {
  await import(appUrl);
  const ws = sockets.at(-1);
  hello(ws, "1".repeat(32), false, CTX_A);
  const ctrl = (id, order, kind, props) => ({ id, parent: "main", order: [order], kind, widget: true, props: { disabled: false, url_bound: true, ...props } });
  const numEl = ctrl("k:num", 1, "number_input", { label: "Num", value: 10, min: 0, max: 99, step: 1 });
  const sldEl = ctrl("k:sld", 2, "slider", { label: "Level", value: 10, min: 0, max: 100, step: 1 });
  const mulEl = ctrl("k:mul", 3, "multiselect", { label: "Tags", options: ["A", "B"], value: ["A"] });
  const dayEl = ctrl("k:day", 4, "date_input", { label: "Day", value: "2026-01-10" });
  const rngEl = ctrl("k:rng", 5, "date_range", { label: "Span", value: ["2026-01-01", "2026-01-05"] });
  const tglEl = ctrl("k:tgl", 6, "toggle", { label: "Flag", value: false });
  const txtEl = ctrl("k:txt", 7, "text_input", { label: "City", value: "A" });
  snap(ws, "g1", 1, [noteEl(""), numEl, sldEl, mulEl, dayEl, rngEl, tglEl, txtEl]);
  ws.recv({ op: "query", params: { num: ["10"], sld: ["10"], mul: ["A"], day: ["2026-01-10"], tgl: ["false"], txt: ["A"] } });
  ws.recv({ op: "run", run: { busy: true, native: stamp("g1", 1) } });

  // Unrelated non-URL edit must survive navigation.
  const noteIn = findInput("k:note"); noteIn.value = "12"; noteIn.dispatch("change");
  // Number stepper + - + leaves unconfirmed steps in sent[].
  const numNode = main.children.find(n => n.dataset.id === "k:num");
  const numIn = numNode.querySelector("input");
  Object.defineProperty(numIn, "valueAsNumber", { get() { return Number(this.value); } });
  const [minus, plus] = numNode.querySelectorAll("button");
  plus.dispatch("click"); minus.dispatch("click"); plus.dispatch("click");
  assert.equal(String(numIn.value), "11");
  // Slider held active with a delayed 50ms throttle tick queued.
  const sldNode = main.children.find(n => n.dataset.id === "k:sld");
  const sldIn = sldNode.querySelector("input");
  sldIn.matches = s => s === ":active";
  sldIn.focus();
  sldIn.value = "40"; sldIn.dispatch("input");
  sldIn.value = "75"; sldIn.dispatch("input");
  // Multiselect, date, date_range, toggle.
  const mulNode = main.children.find(n => n.dataset.id === "k:mul");
  const cbB = mulNode.querySelectorAll("input")[1];
  cbB.checked = true; cbB.dispatch("change");
  const dayIn = findInput("k:day"); dayIn.value = "2026-02-20"; dayIn.dispatch("change");
  const rngIns = main.children.find(n => n.dataset.id === "k:rng").querySelectorAll("input");
  rngIns[1].value = "2026-02-10"; rngIns[1].dispatch("change");
  const tglIn = findInput("k:tgl"); tglIn.checked = true; tglIn.dispatch("change");
  // Text input: commit X, then start IME composition for Y (must not be clobbered).
  const txtIn = findInput("k:txt"); txtIn.value = "X"; txtIn.dispatch("change");
  txtIn.focus(); txtIn.dispatch("compositionstart"); txtIn.value = "Y"; txtIn.dispatch("input", { isComposing: true });

  const pop = q => { history.replaceState(null, "", q); for (const fn of listeners.get("popstate") ?? []) fn({}); };
  pop("/?num=9&sld=9");
  pop("/?num=10&sld=10&mul=A&day=2026-01-10&tgl=false&txt=A");
  flushTimers(100);
  assert.equal(String(numIn.value), "10");
  assert.equal(String(sldIn.value), "10");
  assert.equal(sldNode.querySelector("output").textContent, "10");
  assert.equal(mulNode.querySelectorAll("input")[1].checked, false);
  assert.equal(dayIn.value, "2026-01-10");
  assert.deepEqual(rngIns.map(i => i.value), ["2026-01-01", "2026-01-05"]);
  assert.equal(tglIn.checked, false);
  assert.equal(txtIn.value, "Y");
  // Newer edit after navigation beats it while superseded edits never leave.
  tglIn.checked = true; tglIn.dispatch("change");
  ws.recv({ op: "run", run: { busy: false, native: { ...stamp("g1", 2), base: 1 } } });
  assert.equal(ws.sent.length, 1);
  assert.equal(ws.sent[0]["k:note"], "12");
  assert.equal(ws.sent[0]["k:tgl"], true);
  assert.deepEqual(ws.sent[0].__palier_popstate__, { num: ["10"], sld: ["10"], mul: ["A"], day: ["2026-01-10"], tgl: ["false"], txt: ["A"] });
  for (const k of ["k:num", "k:sld", "k:mul", "k:day", "k:rng", "k:txt"]) assert.equal(ws.sent[0][k], undefined, k);
}

if (scenario === "popstate_cancels_inflight_slider_tick") {
  await import(appUrl);
  const ws = sockets.at(-1);
  hello(ws, "1".repeat(32), false, CTX_A);
  const linked = value => ({ ...sliderEl(value), id: "k:sld", props: { ...sliderEl(value).props, url_bound: true } });
  snap(ws, "g1", 1, [linked(10)]);
  ws.recv({ op: "query", params: { sld: ["10"] } });
  const sldIn = findInput("k:sld");
  sldIn.matches = s => s === ":active";
  sldIn.focus();
  sldIn.value = "40"; sldIn.dispatch("input"); // in flight
  sldIn.value = "75"; sldIn.dispatch("input"); // delayed 50ms tick
  assert.equal(ws.sent.length, 1);
  assert.equal(ws.sent[0]["k:sld"], 40);
  history.replaceState(null, "", "/?sld=5");
  for (const fn of listeners.get("popstate") ?? []) fn({});
  flushTimers(100);
  // Publishing the earlier tick must not overwrite Back (or truncate Forward).
  ws.recv({ op: "run", run: { busy: true, native: stamp("g1", 1) } });
  ws.recv({ op: "set", ...linked(40) });
  ws.recv({ op: "query", params: { sld: ["40"] } });
  const native = { ...stamp("g1", 2), base: 1, event: ws.sent[0].__palier_event__.id };
  ws.recv({ op: "run", run: { busy: false, native } });
  assert.equal(location.search, "?sld=5");
  assert.equal(ws.sent.length, 2);
  assert.equal(ws.sent[1]["k:sld"], undefined);
  assert.deepEqual(ws.sent[1].__palier_popstate__, { sld: ["5"] });
  // The pointer is still held, but the last input predates Back.
  ws.recv({ op: "run", run: { busy: true, native: stamp("g1", 2) } });
  ws.recv({ op: "set", ...linked(5) });
  ws.recv({ op: "run", run: { busy: false, native: { ...stamp("g1", 3), base: 2, event: ws.sent[1].__palier_event__.id } } });
  assert.equal(Number(sldIn.value), 5);
  assert.equal(ws.sent.length, 2);
}

if (scenario === "navigation_during_handshake") {
  await import(appUrl);
  const ws = sockets.at(-1);
  history.replaceState(null, "", "/?region=Est");
  ws.onopen?.();
  flushTimersMin(250);
  assert.notEqual(sockets.at(-1), ws, "a socket opened with the previous link must be replaced");
  assert.equal(new URL(sockets.at(-1).url).searchParams.get("region"), "Est");
}

if (scenario === "same_account_slider_remount_preserves_last_value") {
  sessionStore.setItem(SESSION_KEY, "1".repeat(32));
  sessionStore.setItem(CTX_KEY, CTX_A);
  await import(appUrl);
  const ws = sockets.at(-1);
  hello(ws, "1".repeat(32), true, CTX_A);
  snap(ws, "g1", 1, [sliderEl(10, "Quantity (10)")]);

  const levelIn = findInput("k:level");
  levelIn.value = "11";
  levelIn.dispatch("input"); // sent immediately; arms 50ms throttle window
  levelIn.value = "12";
  levelIn.dispatch("input"); // queued in 50ms throttle waiting slot
  assert.equal(ws.sent.length, 1);
  assert.equal(ws.sent[0]["k:level"], 11);

  // Change the label for the same user inside the 50ms window.
  ws.recv({ op: "run", run: { busy: true, native: stamp("g1", 1) } });
  ws.recv({ op: "set", ...sliderEl(11, "Quantity (11)") });
  ws.recv({ op: "run", run: { busy: false, native: { ...stamp("g1", 2), base: 1, event: ws.sent[0].__palier_event__.id } } });

  // Replacing a focused range input during a gesture loses the very next key or drag.
  assert.equal(findInput("k:level"), levelIn, "a label change must keep the active range input");
  assert.equal(main.querySelector("label").firstChild.textContent, "Quantity (11)");
  // The pending last value (12) must still flush for the same account.
  flushTimers(100);
  assert.equal(ws.sent.length, 2, "same-account slider remount must not drop the pending last value");
  assert.equal(ws.sent[1]["k:level"], 12);
}

if (scenario === "dynamic_slider_domain") {
  await import(appUrl);
  const ws = sockets.at(-1);
  hello(ws, "1".repeat(32), true, CTX_A);
  snap(ws, "g1", 1, [sliderEl()]);
  const level = findInput("k:level");
  level.focus();
  level.value = "11";
  level.dispatch("input");
  level.value = "90";
  level.dispatch("input");
  const next = sliderEl(12);
  Object.assign(next.props, { min: 2, max: 20, step: 2 });
  ws.recv({ op: "run", run: { busy: true, native: stamp("g1", 1) } });
  ws.recv({ op: "set", ...next });
  ws.recv({ op: "run", run: { busy: false, native: { ...stamp("g1", 2), base: 1, event: ws.sent[0].__palier_event__.id } } });
  flushTimers(100);
  assert.equal(findInput("k:level"), level);
  assert.equal(document.activeElement, level);
  assert.equal(ws.sent.length, 1);
  level.value = "14";
  level.dispatch("input");
  assert.equal(ws.sent[1]["k:level"], 14);
}

if (scenario === "diff_context_blocks_delayed_slider_tick") {
  sessionStore.setItem(SESSION_KEY, "1".repeat(32));
  sessionStore.setItem(CTX_KEY, CTX_A);
  await import(appUrl);
  const ws1 = sockets.at(-1);
  hello(ws1, "1".repeat(32), true, CTX_A);
  snap(ws1, "g1", 1, [sliderEl(10, "Quantity")]);

  const levelIn = findInput("k:level");
  levelIn.value = "20";
  levelIn.dispatch("input"); // sent immediately; arms 50ms throttle timer
  levelIn.value = "88";
  levelIn.dispatch("input"); // queued in 50ms throttle timer (NOT fired yet!)
  assert.equal(ws1.sent.length, 1);
  assert.equal(ws1.sent[0]["k:level"], 20);

  // Reconnect as B while A's 50ms throttle timer is STILL pending.
  ws1.close();
  flushTimersMin(250);
  const ws2 = sockets.at(-1);
  assert.notEqual(ws2, ws1);
  hello(ws2, "2".repeat(32), false, CTX_B);
  snap(ws2, "g2", 1, [sliderEl(10, "Quantity")]);
  assert.deepEqual(ws2.sent, []);

  // Now fire A's still-pending 50ms slider timer after B has mounted the same element ID.
  flushTimers(100);
  assert.deepEqual(ws2.sent, [], "stale() epoch guard must block A's delayed slider tick from reaching B");
  assert.equal(String(findInput("k:level").value), "10");
}

if (scenario === "diff_context_purges_all_vectors") {
  sessionStore.setItem(SESSION_KEY, "1".repeat(32));
  sessionStore.setItem(CTX_KEY, CTX_A);
  sessionStore.setItem(CACHE_KEY, JSON.stringify({ "k:note": "ALICE_SAVED" }));
  await import(appUrl);
  const ws1 = sockets.at(-1);
  hello(ws1, "1".repeat(32), true, CTX_A);
  snap(
    ws1,
    "g1",
    1,
    [noteEl(""), regionEl("Nord"), sliderEl(10), formEl(), draftInputEl(), draftSubmitEl(), uploadEl("alice-tok")],
    {
      title: "Alice Confidential Title",
      layout: "wide",
      locale: "en",
      design_theme: {
        name: "alice-theme",
        brand_title: "Alice Brand",
        hide_chrome: true,
        tokens: { "--pal-accent": "#112233" },
        css: "body { --alice-css: 1; }",
      },
    },
  );
  assert.equal(doc.title, "Alice Confidential Title");
  assert.equal(brandCustom.textContent, "Alice Brand");
  assert.equal(brandCustom.hidden, false);
  assert.equal(brand.hidden, true);
  assert.ok(body.classList.contains("hide-chrome"));
  assert.ok(body.classList.contains("wide"));
  assert.equal(html.style.props.get("--pal-accent"), "#112233");
  assert.ok(doc.getElementById("palier-design-theme"));

  // Populate toast + inspector + form draft + focused typing + upload handle + offline unsent.
  ws1.recv({ op: "toast", body: "Alice private toast" });
  const insp = doc.createElement("details");
  insp.id = "execution-inspector";
  byId.set("execution-inspector", insp);
  body.append(insp);
  assert.equal(toasts.children.length, 1);

  const draftIn = findInput("k:draft_note");
  draftIn.value = "ALICE_DRAFT";
  draftIn.dispatch("input");

  const aliceUploadInput = findInput("k:file");
  const noteIn = findInput("k:note");
  noteIn.focus();
  noteIn.value = "ALICE_TYPING_UNBLURRED";
  noteIn._blurChange = true; // simulate synchronous change event on blur()

  // Disconnect and queue an offline edit into unsent + sessionStorage under Alice.
  ws1.close();
  const offlineEdit = findInput("k:note");
  offlineEdit.value = "ALICE_OFFLINE";
  offlineEdit.dispatch("change");
  // Re-arm focused typing text right before Bob connects.
  offlineEdit.focus();
  offlineEdit.value = "ALICE_TYPING_UNBLURRED";
  offlineEdit._blurChange = true;

  // Run only the reconnect timer -> opens ws2 for Bob.
  flushTimersMin(250);
  const ws2 = sockets.at(-1);
  assert.notEqual(ws2, ws1);
  hello(ws2, "2".repeat(32), false, CTX_B);

  // Immediately after hello: DOM, title, brand, theme, toasts, inspector, cache, unsent, drafts must be purged.
  assert.equal(main.children.length, 0);
  assert.equal(toasts.children.length, 0);
  assert.equal(doc.getElementById("execution-inspector"), null);
  assert.equal(doc.title, "Palier");
  assert.equal(brand.hidden, false);
  assert.equal(brandCustom.hidden, true);
  assert.equal(brandCustom.textContent, "");
  assert.equal(doc.getElementById("palier-design-theme"), null);
  assert.equal(html.style.props.has("--pal-accent"), false);
  assert.equal(body.classList.contains("hide-chrome"), false);
  assert.equal(body.classList.contains("wide"), false);
  assert.equal(html.dataset.designTheme, undefined);
  assert.equal(sessionStore.getItem(CACHE_KEY), null);
  assert.equal(sessionStore.getItem(CTX_KEY), CTX_B);

  // Bob's snapshot omits title and design_theme: Alice's title/brand must remain gone.
  snap(
    ws2,
    "g2",
    1,
    [noteEl(""), regionEl("Nord"), sliderEl(10), formEl(), draftInputEl(), draftSubmitEl(), uploadEl("bob-tok")],
    { locale: "en" },
  );
  runDone(ws2, "g2", 2, 1);
  assert.equal(doc.title, "Palier");
  assert.equal(brandCustom.textContent, "");

  // Deferred file selection from A's detached picker must never POST to B's session URL.
  aliceUploadInput.files = [{ name: "alice.csv", size: 12, type: "text/csv" }];
  aliceUploadInput.dispatch("change");
  await Promise.resolve();
  assert.deepEqual(fetchCalls, [], "deferred upload from A's picker must not hit B's session");

  assert.deepEqual(ws2.sent, [], "no Alice value, offline edit, blur edit, or upload may reach Bob");
  assert.equal(findInput("k:note").value, "");
  assert.equal(findInput("k:draft_note").value, "");

  // Submitting Bob's form must send an empty draft (no Alice draft leak).
  findSubmit("submit_draft").dispatch("click");
  assert.equal(ws2.sent.length, 1);
  assert.deepEqual(ws2.sent[0]["submit_draft"], {});

  // Subsequent Bob edit is remembered under Bob's verified context (and URL field is excluded).
  runDone(ws2, "g2", 3, 2, ws2.sent[0].__palier_event__.id);
  const bobNote = findInput("k:note");
  bobNote.value = "BOB_VALUE";
  bobNote.dispatch("change");
  const bobRegion = main.children.find(n => n.dataset.id === "k:region")?.querySelector("select");
  bobRegion.value = "Est";
  bobRegion.dispatch("change");
  assert.deepEqual(JSON.parse(sessionStore.getItem(CACHE_KEY)), { "k:note": "BOB_VALUE" });
  assert.equal(sessionStore.getItem(CTX_KEY), CTX_B);
}

if (scenario === "missing_context_fails_closed") {
  sessionStore.setItem(SESSION_KEY, "1".repeat(32));
  sessionStore.setItem(CTX_KEY, CTX_A);
  sessionStore.setItem(CACHE_KEY, JSON.stringify({ "k:note": "ALICE_SAVED" }));
  await import(appUrl);
  const ws = sockets.at(-1);
  hello(ws, "2".repeat(32), false, null);
  snap(ws, "g1", 1, [noteEl("")]);
  runDone(ws, "g1", 2, 1);
  assert.deepEqual(ws.sent, [], "missing/null replay_context must disable replay");
  assert.equal(sessionStore.getItem(CACHE_KEY), null);
  assert.equal(sessionStore.getItem(CTX_KEY), null);
  const bobNote = findInput("k:note");
  bobNote.value = "NO_CACHE";
  bobNote.dispatch("change");
  assert.equal(sessionStore.getItem(CACHE_KEY), null, "edits must not be cached when context is unverified");
}

if (scenario === "tampered_context_key_purges") {
  sessionStore.setItem(SESSION_KEY, "1".repeat(32));
  sessionStore.setItem(CTX_KEY, CTX_A);
  sessionStore.setItem(CACHE_KEY, JSON.stringify({ "k:note": "ALICE_SAVED" }));
  await import(appUrl);
  const ws1 = sockets.at(-1);
  hello(ws1, "1".repeat(32), true, CTX_A);
  snap(ws1, "g1", 1, [noteEl("ALICE_SAVED")]);
  // Simulate external tampering with REPLAY_CONTEXT_KEY before reconnect.
  sessionStore.setItem(CTX_KEY, CTX_B);
  ws1.close();
  flushTimers(6000);
  const ws2 = sockets.at(-1);
  hello(ws2, "2".repeat(32), false, CTX_A);
  snap(ws2, "g2", 1, [noteEl("")]);
  assert.deepEqual(ws2.sent, [], "mismatched stored replay context must purge instead of replaying");
  assert.equal(sessionStore.getItem(CACHE_KEY), null);
}

if (scenario === "first_write_refused") {
  sessionStore.setItem = () => { throw new Error("Quota exceeded"); };
  await import(appUrl);
  const first = sockets.at(-1);
  hello(first, "1".repeat(32), false, CTX_A);
  snap(first, "g1", 1, [noteEl("10")]);
  first.close();
  const field = findInput("k:note");
  field.value = "12";
  field.dispatch("change");
  flushTimersMin(250);
  const last = sockets.at(-1);
  hello(last, "2".repeat(32), false, CTX_A);
  snap(last, "g2", 1, [noteEl("10")]);
  assert.deepEqual(last.sent.map(m => m["k:note"]), ["12"]);
}

if (scenario === "interrupted_restart_keeps_url_edit" || scenario === "interrupted_restart_back_beats_url_edit") {
  const wentBack = scenario === "interrupted_restart_back_beats_url_edit", fresh = "2".repeat(32);
  await import(appUrl);
  const ws1 = sockets.at(-1);
  hello(ws1, "1".repeat(32), false, CTX_A);
  snap(ws1, "g1", 1, [regionEl("Nord")]);
  ws1.recv({ op: "query", params: { region: ["Nord"] } });
  ws1.close();
  const select = main.children.find(n => n.dataset.id === "k:region").querySelector("select");
  select.value = "Sud";
  select.dispatch("change");
  flushTimersMin(250);
  const ws2 = sockets.at(-1);
  hello(ws2, fresh, false, CTX_A);
  // The same document drops again while the field is missing from the screen.
  ws2.recv({ op: "snapshot", elements: [], page: null, query: null, run: { busy: true, native: stamp("g2", 0) } });
  ws2.close();
  if (wentBack) {
    history.replaceState(null, "", "/?region=Est");
    for (const fn of listeners.get("popstate") ?? []) fn({});
  }
  flushTimersMin(250);
  const ws3 = sockets.at(-1);
  hello(ws3, fresh, true, CTX_A);
  snap(ws3, "g2", 1, [regionEl(wentBack ? "Est" : "Nord")]);
  assert.deepEqual(ws3.sent.map(m => m["k:region"]), wentBack ? [] : ["Sud"]);
}

if (scenario === "foreign_session_check_purges_and_restarts_fresh") {
  fetchHandler = async (url, init) => {
    fetchCalls.push({ url: String(url), ...init });
    return { ok: false, status: 403, headers: new Headers({ "X-Palier-Session-Mismatch": "1" }) };
  };
  await import(appUrl);
  const ws1 = sockets.at(-1);
  hello(ws1, "1".repeat(32), false, CTX_A);
  snap(ws1, "g1", 1, [noteEl("ALICE"), formEl(), draftInputEl(), draftSubmitEl()]);
  findInput("k:draft_note").value = "ALICE_DRAFT";
  findInput("k:draft_note").dispatch("input");
  ws1.close({ code: 1006, wasClean: false });
  await new Promise(r => setImmediate(r));
  flushTimers(10);
  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0].url, "/session-check");
  assert.equal(fetchCalls[0].mode, "same-origin");
  assert.equal(fetchCalls[0].redirect, "error");
  assert.equal(fetchCalls[0].headers["X-Palier-Session"], "1".repeat(32));
  assert.equal(fetchCalls[0].cache, "no-store");
  assert.equal(fetchCalls[0].credentials, "same-origin");
  assert.equal(sessionStore.getItem(SESSION_KEY), null);
  assert.equal(sessionStore.getItem(CACHE_KEY), null);
  assert.equal(sessionStore.getItem(CTX_KEY), null);
  assert.equal(main.children.length, 0);
  const ws2 = sockets.at(-1);
  assert.notEqual(ws2, ws1);
  assert.equal(new URL(ws2.url).searchParams.get("sid"), null);
  hello(ws2, "2".repeat(32), false, CTX_B);
  snap(ws2, "g2", 1, [noteEl(""), formEl(), draftInputEl(), draftSubmitEl()]);
  assert.deepEqual(ws2.sent, []);
  findSubmit("submit_draft").dispatch("click");
  assert.deepEqual(ws2.sent[0]["submit_draft"], {});
}

if (scenario === "non_mismatch_close_keeps_sid") {
  const responses = [
    async () => ({ ok: false, status: 204, headers: new Headers() }),
    async () => ({ ok: false, status: 503, headers: new Headers() }),
    async () => ({ ok: false, status: 403, headers: new Headers() }),
    async () => ({ ok: false, status: 401, headers: new Headers() }),
    async () => { throw new Error("network down"); },
  ];
  let idx = 0;
  fetchHandler = async (url, init) => {
    fetchCalls.push({ url: String(url), method: init?.method ?? "GET" });
    return responses[idx++]();
  };
  await import(appUrl);
  const session = "1".repeat(32);
  hello(sockets.at(-1), session, false, CTX_A);
  snap(sockets.at(-1), "g1", 1, [noteEl("KEEP")]);
  // Normal close 1000 never calls session-check.
  sockets.at(-1).close({ code: 1000, wasClean: true });
  flushTimersMin(250);
  assert.equal(fetchCalls.length, 0);
  assert.equal(sessionStore.getItem(SESSION_KEY), session);
  for (let i = 0; i < responses.length; i++) {
    sockets.at(-1).close({ code: 1006, wasClean: false });
    await new Promise(r => setImmediate(r));
    flushTimersMin(250);
    assert.equal(sessionStore.getItem(SESSION_KEY), session);
    assert.equal(new URL(sockets.at(-1).url).searchParams.get("sid"), session);
  }
  assert.equal(fetchCalls.length, responses.length);
}

if (scenario === "restart_drops_disappeared_committed_option") {
  sessionStore.setItem(SESSION_KEY, "1".repeat(32));
  sessionStore.setItem(CTX_KEY, CTX_A);
  sessionStore.setItem(CACHE_KEY, JSON.stringify({ "k:choice": "Beta", "k:note": "KEEP_ME" }));
  await import(appUrl);
  const ws = sockets.at(-1);
  hello(ws, "2".repeat(32), false, CTX_A);
  const choiceEl = { id: "k:choice", parent: "main", order: [1], kind: "selectbox", widget: true, props: { label: "Choice", options: ["Alpha", "Gamma"], value: "Alpha", disabled: false } };
  snap(ws, "g2", 1, [noteEl(""), choiceEl]);
  assert.deepEqual(ws.sent.map(m => [m["k:choice"], m["k:note"]]), [[undefined, "KEEP_ME"]]);
  assert.ok(toasts.children.length >= 1);
  assert.equal(JSON.parse(sessionStore.getItem(CACHE_KEY))["k:choice"], "Alpha");
}

if (scenario === "missing_receipt_preserves_replayable_inflight_not_action") {
  await import(appUrl);
  const ws1 = sockets.at(-1), session = "1".repeat(32);
  hello(ws1, session, false, CTX_A);
  snap(ws1, "g1", 1, [noteEl("A"), formEl(), draftInputEl(), draftSubmitEl()]);
  // Purely replayable edit in flight receives an unacknowledged commit (event: null).
  const noteIn = findInput("k:note");
  noteIn.value = "B";
  noteIn.dispatch("change");
  assert.deepEqual(ws1.sent.map(m => m["k:note"]), ["B"]);
  ws1.recv({ op: "run", run: { busy: true, native: stamp("g1", 1) } });
  ws1.recv({ op: "run", run: { busy: false, native: { ...stamp("g1", 2), base: 1, event: null } } });
  flushTimersMin(250);
  const ws2 = sockets.at(-1);
  hello(ws2, session, true, CTX_A);
  snap(ws2, "g1", 2, [noteEl("A"), formEl(), draftInputEl(), draftSubmitEl()]);
  assert.deepEqual(ws2.sent.map(m => m["k:note"]), ["B"]);
  runDone(ws2, "g1", 3, 2, ws2.sent[0].__palier_event__.id);
  // An action whose receipt is missing must never be retried.
  findSubmit("submit_draft").dispatch("click");
  assert.equal(ws2.sent.length, 2);
  ws2.recv({ op: "run", run: { busy: true, native: stamp("g1", 3) } });
  ws2.recv({ op: "run", run: { busy: false, native: { ...stamp("g1", 4), base: 3, event: null } } });
  flushTimersMin(250);
  const ws3 = sockets.at(-1);
  hello(ws3, session, true, CTX_A);
  snap(ws3, "g1", 4, [noteEl("B"), formEl(), draftInputEl(), draftSubmitEl()]);
  assert.deepEqual(ws3.sent, []);
}

if (scenario === "storage_disabled") {
  await import(appUrl);
  const ws1 = sockets.at(-1);
  hello(ws1, "1".repeat(32), true, CTX_A);
  snap(ws1, "g1", 1, [noteEl("")]);
  ws1.close();
  const noteIn = findInput("k:note");
  noteIn.value = "ALICE_IN_MEM";
  noteIn.dispatch("change");
  flushTimers(6000);
  const ws2 = sockets.at(-1);
  hello(ws2, "2".repeat(32), false, CTX_B);
  snap(ws2, "g2", 1, [noteEl("")]);
  assert.deepEqual(ws2.sent, [], "in-memory context change must purge unsent even with storage disabled");
}

console.log(JSON.stringify({ ok: true, scenario }));
"""


def _run_node(scenario: str) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    app_url = (WEB_DIR / "app.js").as_uri()
    proc = subprocess.run(
        [node, "--input-type=module", "-", app_url, scenario],
        input=HARNESS,
        encoding="utf-8",
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"{scenario} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload == {"ok": True, "scenario": scenario}


@pytest.mark.parametrize(
    "scenario",
    [
        "legacy_cache_purged",
        "same_context_expiry_replays",
        "reload_only_unsent",
        "reload_incompatible",
        "same_context_preserves_queued_outgoing",
        "same_context_drops_incompatible_queued_outgoing",
        "same_context_resync_preserves_outgoing_only",
        "current_url_beats_offline_edit",
        "same_context_keeps_offline_url_edit",
        "offline_back_beats_url_edit",
        "offline_url_edit_after_back",
        "queued_url_edit_survives_drop",
        "interrupted_reload_keeps_edit",
        "interrupted_restart_keeps_edit",
        "interrupted_restart_keeps_url_edit",
        "interrupted_restart_back_beats_url_edit",
        "foreign_session_check_purges_and_restarts_fresh",
        "non_mismatch_close_keeps_sid",
        "restart_drops_disappeared_committed_option",
        "missing_receipt_preserves_replayable_inflight_not_action",
        "navigation_during_handshake",
        "back_beats_queued_url_edit",
        "back_and_forward_restores_field",
        "back_and_forward_restores_controls",
        "popstate_cancels_inflight_slider_tick",
        "drop_keeps_back_over_queued_url_edit",
        "back_during_mount",
        "replace_during_mount",
        "same_account_slider_remount_preserves_last_value",
        "dynamic_slider_domain",
        "diff_context_blocks_delayed_slider_tick",
        "diff_context_purges_all_vectors",
        "missing_context_fails_closed",
        "tampered_context_key_purges",
        "first_write_refused",
        "storage_disabled",
    ],
)
def test_client_replay_context_guards(scenario: str) -> None:
    _run_node(scenario)


def test_popstate_overridden_by_initial_value_reemits_query(mount):
    app, frames = mount("""
        import palier as p
        region = p.select("Region", ["Nord", "Sud", "Est"], url="region", key="region")
        @p.view
        def out():
            p.text(f"R:{region()}")
    """)
    for edit, expected in [({"k:region": "Nord"}, "Nord"), ({}, "Est")]:
        frames.clear()
        # Browser moved to Est, but a later edit may restore the committed value.
        app.update(app.prepare({"__palier_popstate__": {"region": ["Est"]}, **edit}))
        assert [f["params"] for f in frames if f.get("op") == "query"] == [{"region": [expected]}]


def test_back_to_a_link_older_than_a_field_keeps_the_history(mount):
    app, frames = mount("""
        import palier as p
        region = p.select("Region", ["Nord", "Sud"], url="region", key="region")
        more = p.toggle("More", key="more")
        @p.view
        def panel():
            if more():
                p.select("City", ["A", "B"], url="city", key="city")
    """)
    app.update(app.prepare({"k:more": True}))
    assert [f["params"] for f in frames if f.get("op") == "query"][-1] == {"region": ["Nord"], "city": ["A"]}
    frames.clear()
    # The previous entry has no city. Answering it would push the entry Back has just left.
    app.update(app.prepare({"__palier_popstate__": {"region": ["Nord"]}}))
    assert not [f for f in frames if f.get("op") == "query"]


def test_shared_state_late_url_control_syncs_url_bound_and_emits_query(mount):
    app, frames = mount("""
        import palier as p
        other = p.select("Other", ["X", "Y"], url="other", key="other")
        region = p.state("Nord")
        p.select("Plain", ["Nord", "Sud", "Est"], bind=region, key="plain")
        more = p.toggle("More", key="more")
        @p.view
        def panel():
            if more():
                p.select("Linked", ["Nord", "Sud", "Est"], bind=region, url="region", key="linked")
    """)
    plain_init = [f for f in frames if f.get("op") == "set" and f.get("id") == "k:plain"][-1]
    assert not plain_init["props"].get("url_bound")
    frames.clear()
    app.update(app.prepare({"k:more": True}))
    plain_linked = [f for f in frames if f.get("op") == "set" and f.get("id") == "k:plain"][-1]
    assert plain_linked["props"].get("url_bound") is True
    frames.clear()
    app.update(app.prepare({"__palier_popstate__": {"other": ["X"]}, "k:plain": "Sud"}))
    assert [f["params"] for f in frames if f.get("op") == "query"] == [{"other": ["X"], "region": ["Sud"]}]
    frames.clear()
    app.update(app.prepare({"k:more": False}))
    plain_unlinked = [f for f in frames if f.get("op") == "set" and f.get("id") == "k:plain"][-1]
    assert not plain_unlinked["props"].get("url_bound")


def test_async_query_mounting_url_field_after_back_preserves_history(mount):
    app, frames = mount("""
        import palier as p
        region = p.select("Region", ["Nord", "Sud", "Est"], url="region", key="region")
        @p.query(inputs=lambda: dict(r=region()))
        async def cities(r):
            return ["A", "B"] if r == "Nord" else ["C", "D"]
        @p.view
        def panel():
            p.select("City", cities(), url="city", key="city")
        @p.command
        def pick_est():
            region.set("Est")
        p.button("Est", command=pick_est, key="est")
    """)
    app.settle()
    app.update(app.prepare({"k:region": "Sud"}))
    app.settle()
    assert [f["params"] for f in frames if f.get("op") == "query"][-1] == {"region": ["Sud"], "city": ["C"]}
    frames.clear()
    app.update(app.prepare({"__palier_popstate__": {"region": ["Nord"]}}))
    app.settle()
    assert not any("city" in f["params"] and f["params"]["city"] for f in frames if f.get("op") == "query")
    frames.clear()
    app.update(app.prepare({"k:est": True}, intent="cmd-est"))
    assert [f["params"] for f in frames if f.get("op") == "query"][-1]["region"] == ["Est"]


@pytest.mark.parametrize("command", [False, True])
def test_indirect_change_of_linked_filter_after_back_updates_address(mount, command):
    app, frames = mount("""
        import palier as p
        country = p.select("Country", ["FR", "US"], key="country")
        @p.command
        async def change():
            return "US"
        p.button("Switch", command=change, key="switch")
        @p.derived
        def options():
            if country() == "US" or change.result() == "US":
                return ["NYC", "Boston"]
            return ["Paris", "Lyon"]
        p.select("City", options, url="city", key="city")
    """)
    app.update(app.prepare({"k:city": "Lyon"}))
    app.update(app.prepare({"__palier_popstate__": {"city": ["Paris"]}}))
    frames.clear()
    if command:
        app.update(app.prepare({"k:switch": True}, intent="change"))
        app.settle()
    else:
        app.update(app.prepare({"k:country": "US"}))
    assert [f["params"] for f in frames if f.get("op") == "query"] == [{"city": ["NYC"]}]


def test_back_waits_for_current_domain_without_discarding_forward(mount):
    app, frames = mount("""
        import asyncio
        import palier as p
        region = p.select("Region", ["North", "South"], url="region", key="region")
        limited = p.toggle("Limited", key="limited")
        @p.query(inputs=lambda: dict(r=region(), limited=limited()))
        async def cities(r, limited):
            await asyncio.sleep(0.01)
            return ["NYC"] if r == "North" and limited else ["Paris", "NYC"]
        @p.derived
        def options():
            return ["Paris", "NYC"] if cities.loading() else cities()
        city = p.select("City", options, url="city", key="city")
        p.text(city)
    """)
    app.settle()
    app.update(app.prepare({"k:region": "South"}))
    app.settle()
    app.update(app.prepare({"k:limited": True}))
    app.settle()
    frames.clear()
    app.update(app.prepare({"__palier_popstate__": {"region": ["North"], "city": ["Paris"]}}))
    app.settle()
    assert [op["props"]["body"] for op in frames if op.get("kind") == "text"][-1] == "NYC"
    assert not any(op.get("params", {}).get("city") == ["NYC"] for op in frames)
