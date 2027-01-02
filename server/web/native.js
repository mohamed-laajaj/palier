import { french, h } from "./dom.js";

// Committed application views. A reconnect always starts with a snapshot.
export class Views {
  constructor(canReplay = () => false, canQueue = canReplay, getBinding = () => null, onDrop = () => {}) {
    this.canReplay = canReplay;
    this.canQueue = canQueue;
    this.getBinding = getBinding;
    this.onDrop = onDrop;
    this.reset(null);
  }

  reset(stamp) {
    this.current = stamp || null;
    this.pending = null;
    this.queue = [];
    this.sent = null;
    this.sentValues = null;
  }

  get outgoing() {
    const merged = this._replayableState();
    return merged ? [merged] : [];
  }

  _replayableState() {
    let merged = null;
    for (const entry of this.queue) {
      if (entry.kind === "state") merged = { ...merged, ...entry.values };
    }
    return merged;
  }

  dropQueuedState(predicate) {
    const removed = [];
    for (const entry of this.queue) {
      if (entry.kind !== "state") continue;
      for (const id of Object.keys(entry.values)) {
        if (predicate(id)) {
          delete entry.values[id];
          removed.push(id);
        }
      }
    }
    this.queue = this.queue.filter(e => e.kind !== "state" || Object.keys(e.values).length > 0);
    return removed;
  }

  receive(message, apply, reconnect) {
    const resync = (reason, report = false) => {
      const pendingState = this._replayableState();
      const queued = reason === "missing_receipt" && this.sentValues && !pendingState?.__palier_popstate__
        ? { ...this.sentValues, ...pendingState }
        : pendingState || undefined;
      this.reset(null);
      if (report) apply(message);
      reconnect(reason, queued);
    };
    const info = message.run;
    if (info?.native && (info.native.v !== 1 || info.rejected === "protocol_version"))
      return resync("protocol_version");
    if (info?.native && (!Number.isSafeInteger(info.native.revision) || info.native.revision < 0 ||
        typeof info.native.generation !== "string" || !info.native.generation)) return resync("invalid_stamp");
    if (message.op === "snapshot") {
      this.reset(info?.native);
      if (info?.native && info.busy) this.pending = [];
      apply(message);
      return;
    }
    if (message.op !== "run") {
      // Only out-of-band protocol replies may bypass a pending view.
      if (this.pending && message.op !== "hello") {
        this.pending.push(message);
      } else apply(message);
      return;
    }
    const next = info?.native;
    if (!next) {
      if (info?.rejected && this.current) return resync(undefined, true);
      apply(message);
      return;
    }
    if (this.current && next.generation !== this.current.generation) {
      resync();
      return;
    }
    if (info.rejected) return resync(undefined, true);
    if (info.busy) {
      if (this.current && this.current.revision !== next.revision) return resync();
      this.current = next;
      this.pending = [];
      apply(message);
      return;
    }
    if (!this.pending || next.base !== this.current?.revision ||
        next.revision !== next.base + (info.cancelled ? 0 : 1)) return resync();
    const background = next.background === true && !next.event;
    if (this.sent && next.event !== this.sent && !background) {
      // The commit cannot acknowledge our intent. Do not retry an action
      // with unknown outcome or leave the socket permanently backpressured.
      return resync("missing_receipt");
    }
    // Cancellation discards the uncommitted view, not later filter edits.
    if (!info.cancelled) this.pending.forEach(apply);
    this.pending = null;
    this.current = next;
    if (next.event === this.sent) {
      this.sent = null;
      this.sentValues = null;
    }
    apply(message);
  }

  send(values, write) {
    if (!this.current) return false;
    // An action belongs to the displayed revision. Never queue a command,
    // submit or selection while that revision is being replaced unless it
    // explicitly opted into click queueing. Only replayable filter state may
    // cross a disconnect or missing receipt.
    if (this.sent || this.pending) {
      if (!values) return;
      const keys = Object.keys(values);
      if (keys.every(this.canReplay)) {
        const tail = this.queue[this.queue.length - 1];
        if (tail?.kind === "state") {
          tail.values = { ...tail.values, ...values };
        } else {
          this.queue.push({ kind: "state", values: { ...values } });
        }
        return;
      }
      if (keys.length === 1 && this.canQueue(keys[0])) {
        const queuedCount = this.queue.filter(e => e.kind === "action").length;
        if (queuedCount < 4) {
          this.queue.push({
            kind: "action",
            key: keys[0],
            values: { ...values },
            binding: this.getBinding(keys[0]),
          });
          return;
        }
        this.onDrop("queue_full", keys[0]);
      }
      return false;
    }
    while (!values && this.queue.length) {
      const entry = this.queue.shift();
      if (entry.kind === "state") {
        const entryKeys = Object.keys(entry.values);
        if (entryKeys.length && entryKeys.every(this.canReplay)) values = entry.values;
      } else if (entry.kind === "action") {
        const eligible = this.canQueue(entry.key);
        const sameBinding = entry.binding === this.getBinding(entry.key);
        if (eligible && sameBinding) {
          values = entry.values;
        } else {
          this.onDrop(eligible ? "stale_binding" : "unavailable", entry.key);
        }
      }
    }
    if (!values) return;
    const id = Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, "0")).join("");
    this.sent = id;
    this.sentValues = Object.keys(values).every(this.canReplay) ? { ...values } : null;
    write({...values, __palier_event__: {
      v: 1, generation: this.current.generation, base: this.current.revision, id,
    }});
  }
}

// Real edges from the last read, not lines inferred from a script. Selecting a
// leaf also explains its transitive inputs, including a changed branch guard.
export function reactiveSteps(trace, selected = "") {
  const owners = new Map((trace.owners || []).map(o => [o.id, o]));
  const domain = new Map();
  for (const {target,source} of trace.domains || []) {
    if (!domain.has(target)) domain.set(target, []);
    domain.get(target).push(source);
  }
  const nodes = new Map(trace.nodes.map(n => {
    const parents = new Set(n.inputs);
    for (let scope = owners.get(n.owner); scope; scope = owners.get(scope.parent))
      for (const guard of scope.guards || []) parents.add(guard);
    // Keep constraints for tracing and highlighting, but never demote an
    // actual input/guard that happens to connect the same pair of nodes.
    const constraints = (domain.get(n.id) || []).filter(id => !parents.has(id));
    return [n.id, {...n, parents:[...parents, ...constraints], constraints}];
  }));
  const wanted = new Set();
  const stack = selected === "" ? [] : String(selected).split(",").map(Number);
  while (stack.length) {
    const id = stack.pop();
    if (wanted.has(id)) continue;
    wanted.add(id);
    stack.push(...(nodes.get(id)?.parents ?? []));
  }
  const tick = trace.last;
  const ran = new Set(tick.evaluated), changed = new Set(tick.changed), skipped = new Set(tick.skipped);
  return [...nodes.values()].filter(n => !wanted.size || wanted.has(n.id)).map(n => ({
    ...n, ns: ran.has(n.id) ? n.last_ns : 0,
    decision: n.status === "failed" ? "failed" : n.status === "pending" ? "pending"
      : ran.has(n.id) ? (changed.has(n.id) ? "executed" : "equal")
      : changed.has(n.id) ? "input" : skipped.has(n.id) ? "skipped"
      : n.dirty ? "lazy" : "retained",
  }));
}

// Layer the *observed* edges, including dependencies discovered in later
// branches. Declaration order alone is not a topological ordering.
export function reactiveLayout(steps) {
  const nodes = new Map(steps.map(step => [step.id, {step, rank:0, incoming:0, users:[]}]));
  const links = [];
  for (const target of nodes.values()) {
    for (const id of target.step.parents) {
      const source = nodes.get(id);
      if (!source) continue;
      // Options can read the very state they constrain. This return edge
      // is not a prerequisite: counting it would stall Kahn's algorithm.
      const constraint = target.step.constraints?.includes(id) ?? false;
      if (!constraint) {
        source.users.push(target);
        target.incoming++;
      }
      links.push({source, target, constraint, structural: !target.step.inputs?.includes(id)});
    }
  }
  const queue = [...nodes.values()].filter(n => !n.incoming);
  for (let i = 0; i < queue.length; ++i) {
    const node = queue[i];
    for (const user of node.users) {
      user.rank = Math.max(user.rank, node.rank + 1);
      if (!--user.incoming) queue.push(user);
    }
  }
  const levels = [];
  let width = 0, height = 0;
  for (const node of nodes.values()) {
    const index = levels[node.rank] || 0;
    levels[node.rank] = index + 1;
    node.x = 10 + node.rank * 186;
    node.y = 10 + index * 72;
    width = Math.max(width, node.x + 162);
    height = Math.max(height, node.y + 64);
  }
  return {nodes, links, width, height};
}

export function inspectNodeLabel(step, names = new Map(), includeLocation = false) {
  const base = names.get(step.id) || step.name || step.kind;
  return includeLocation && step.location ? `${base} (${step.location})` : base;
}

const FALLBACK_REASONS = {
  en: {
    no_row_key: "missing row_key=",
    custom_sql: "custom SQL query",
    presorted: "pre-sorted plan",
    limited: "limited plan",
    snapshot: "snapshot=True requested",
    in_memory: "in-memory database",
    qualified_table: "schema-qualified table name",
    column_default_or_view: "view or column DEFAULT expression",
    non_monotonic_key: "row_key is not strictly monotonic",
  },
  fr: {
    no_row_key: "row_key= absent",
    custom_sql: "requête SQL libre",
    presorted: "plan pré-trié",
    limited: "plan limité",
    snapshot: "snapshot=True demandé",
    in_memory: "base en mémoire",
    qualified_table: "nom de table qualifié avec schéma",
    column_default_or_view: "vue ou colonne avec DEFAULT",
    non_monotonic_key: "row_key non strictement monotone",
  },
};

export function formatInspectHint(hint, fr = false) {
  if (hint.code === "duplicate_warehouse_filter") {
    const nodes = "#" + (hint.nodes || []).join(", #");
    return fr
      ? `Conseil (${hint.driver || "SQL"}) : ${hint.count} agrégations filtrent la même source séparément (${nodes}). Réutilisez une variable filtrée = donnees.where(...) pour fusionner le scan.`
      : `Tip (${hint.driver || "SQL"}): ${hint.count} aggregations filter the same source separately (${nodes}). Reuse one filtered = data.where(...) variable to fuse them into a single scan.`;
  }
  if (hint.code === "duckdb_parquet_fallback") {
    const reasons = fr ? FALLBACK_REASONS.fr : FALLBACK_REASONS.en;
    const why = reasons[hint.reason] || hint.reason;
    return fr
      ? `DuckDB (#${hint.node}) : repli sur copie Parquet (${why}). La pagination directe sans copie demande une table fichier, un row_key monotone et aucun pré-tri.`
      : `DuckDB (#${hint.node}): fell back to Parquet copy (${why}). Direct zero-spool paging needs a file table with a monotonic row_key and no pre-sort.`;
  }
  return hint.code || "";
}

function graphView(host, steps, names, describe, fr) {
  host.replaceChildren();
  if (steps.length > 240) {
    host.textContent = fr ? "Choisissez une sortie pour afficher ses dépendances (240 nœuds maximum)." :
      "Choose an output to display its dependencies (up to 240 nodes).";
    return;
  }
  const {nodes,links,width,height} = reactiveLayout(steps);
  const canvas = document.createElement("div");
  canvas.className = "dag-canvas";
  canvas.style.width = width + "px";
  canvas.style.height = height + "px";
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("width", width);
  svg.setAttribute("height", height);
  svg.setAttribute("aria-hidden", "true");
  canvas.append(svg);
  for (const link of links) {
    const x = link.source.x + 152, y = link.source.y + 27;
    const u = link.target.x, v = link.target.y + 27;
    const path = document.createElementNS(svg.namespaceURI, "path");
    // Route feedback through the gaps between rows. A backwards cubic on
    // the same row would be hidden behind the buttons and the forward edge.
    const route = link.constraint && link.source.x >= u
      ? `H${x+8} V${Math.min(link.source.y, link.target.y)-6} H${u-8} V${v} H${u}`
      : `C${x+24} ${y} ${u-24} ${v} ${u} ${v}`;
    path.setAttribute("d", `M${x} ${y} ${route} m-5 -3 l5 3 -5 3`);
    if (link.structural) path.setAttribute("stroke-dasharray", "4 3");
    link.path = path;
    svg.append(path);
  }
  const detail = document.createElement("output");
  const help = fr ? "Cliquez sur un nœud pour suivre ses sources. Pointillés : vue ou domaine." :
    "Click a node to trace its sources. Dashed: view or domain.";
  function focus(id) {
    host.dataset.focus = id || "";
    const active = new Set(), stack = id ? [id] : [];
    while (stack.length) {
      const n = stack.pop();
      if (active.has(n)) continue;
      active.add(n);
      stack.push(...(nodes.get(n)?.step.parents || []));
    }
    for (const {step, button} of nodes.values()) {
      button.setAttribute("aria-pressed", String(step.id === id));
      button.classList.toggle("dag-dim", !!id && !active.has(step.id));
    }
    for (const {target,path} of links)
      path.classList.toggle("dag-active", active.has(target.step.id));
    detail.textContent = id ? describe(nodes.get(id).step) : help;
  }
  for (const node of nodes.values()) {
    const {step} = node;
    const button = node.button = document.createElement("button");
    button.type = "button";
    button.style.left = node.x + "px";
    button.style.top = node.y + "px";
    button.dataset.decision = step.decision;
    button.dataset.node = step.id;
    button.title = describe(step);
    const name = document.createElement("strong"), caption = document.createElement("span");
    name.textContent = "#" + step.id + " " + inspectNodeLabel(step, names, false);
    caption.textContent = describe(step, true);
    button.append(name, caption);
    button.onclick = () => focus(+host.dataset.focus === step.id ? null : step.id);
    canvas.append(button);
  }
  const frame = document.createElement("div");
  frame.className = "dag-scroll";
  frame.append(canvas);
  host.append(frame, detail);
  focus(nodes.has(+host.dataset.focus) ? +host.dataset.focus : null);
}

export function inspectExecution(trace, elements) {
  if (trace?.schema !== "palier-reactive/v1") return;
  const fr = french();
  const labels = fr ? {executed:"Exécuté", cache:"Cache", retained:"Conservé", prefix:"Préfixe", failed:"Échec"}
    : {executed:"Executed", cache:"Cache", retained:"Retained", prefix:"Prefix", failed:"Failed"};
  let shell = document.getElementById("execution-inspector");
  if (!shell) {
    shell = document.createElement("details");
    shell.id = "execution-inspector";
    const toggle = document.createElement("summary");
    shell.append(toggle, document.createElement("div"));
    document.body.append(shell);
  }
  shell.firstElementChild.textContent = fr ? "Pourquoi ce calcul ?" : "Why did this run?";
  const panel = shell.lastElementChild;
  const title = document.createElement("strong");
  const count = (n, term) => n + " " + term + ((fr ? n > 1 : n !== 1) ? "s" : "");
  const colon = fr ? " : " : ": ";
  const executed = trace.last.evaluated.length;
  title.textContent = "Interaction " + trace.revision + " · " + count(executed, fr ? "exécution" : "execution");
  const select = document.createElement("select");
  const names = new Map();
  const graph = document.createElement("section");
  graph.className = "execution-graph";
  graph.setAttribute("aria-label", fr ? "Graphe de dépendances" : "Dependency graph");
  graph.dataset.focus = panel.querySelector(".execution-graph")?.dataset.focus || "";
  select.setAttribute("aria-label", fr ? "Élément à expliquer" : "Element to explain");
  select.add(new Option(fr ? "Tous les nœuds" : "All nodes", ""));
  for (const {data} of elements.values()) {
    const node = data.props._inspect_node;
    if (Number.isInteger(node) && data.props.label) names.set(node, data.props.label);
    if (node != null && (node >= 0 || Array.isArray(node)))
      select.add(new Option(data.props.label || data.kind + " · " + data.id, String(node)));
  }
  const list = document.createElement("ol");
  function paint() {
    list.replaceChildren();
    const state = fr
      ? {...labels, equal:"Résultat identique", input:"Entrée modifiée", skipped:"Entrées inchangées", lazy:"Non demandé", pending:"En attente"}
      : {...labels, equal:"Equal result", input:"Input changed", skipped:"Inputs unchanged", lazy:"Not requested", pending:"Pending"};
    const cache = fr ? {hit:"cache", miss:"calcul", join:"mutualisé", refresh:"actualisation",
      stale_join:"actualisation partagée", bypass:"sans cache", idle:"non demandé"} : {};
    const ms = ns => ns > 0 && ns < 10000 ? "<0.01 ms" : (ns / 1e6).toFixed(2) + " ms";
    const fmtBytes = n => {
      const loc = fr ? "fr" : "en";
      if (n >= 1048576) return new Intl.NumberFormat(loc, {maximumFractionDigits: 1}).format(n / 1048576) + (fr ? " Mio" : " MiB");
      return new Intl.NumberFormat(loc, {maximumFractionDigits: 1}).format(n / 1024) + (fr ? " Kio" : " KiB");
    };
    const describe = (step, short = false) => {
      const pieces = short ? [] : ["#" + step.id, inspectNodeLabel(step, names, true)];
      pieces.push(state[step.decision]);
      if (step.cache) pieces.push(cache[step.cache] || step.cache);
      if (step.ns) pieces.push(ms(step.ns));
      if (!short && step.scope) pieces.push(step.scope);
      if (!short && step.driver) pieces.push(step.driver);
      if (!short && step.bytes_billed) pieces.push(fmtBytes(step.bytes_billed) + (fr ? " facturés" : " billed"));
      if (!short && step.fallback_reason) {
        const why = (fr ? FALLBACK_REASONS.fr : FALLBACK_REASONS.en)[step.fallback_reason] || step.fallback_reason;
        pieces.push((fr ? "repli Parquet : " : "Parquet fallback: ") + why);
      }
      if (!short && step.wait_ns) pieces.push((fr ? "attente " : "wait ") + ms(step.wait_ns));
      if (!short && step.parents.length) pieces.push("← #" + step.parents.join(", #"));
      return pieces.join(" · ");
    };
    const steps = reactiveSteps(trace,select.value);
    graphView(graph,steps,names,describe,fr);
    for (const step of steps) {
      const row = document.createElement("li"), summary = document.createElement("b");
      summary.textContent = "#" + step.id + " · " + inspectNodeLabel(step, names, true);
      row.append(summary, document.createTextNode(describe(step).split(" · ").slice(2).join(" · ")));
      if (step.sql) {
        const code = document.createElement("code");
        code.className = "inspect-sql";
        code.textContent = step.sql;
        row.append(code);
      }
      list.append(row);
    }
  }
  select.addEventListener("change", paint);
  const download = document.createElement("button");
  download.type = "button";
  download.textContent = fr ? "Enregistrer la trace" : "Save trace";
  download.onclick = () => {
    const anchor = document.createElement("a");
    const url = URL.createObjectURL(new Blob([JSON.stringify(trace, null, 2)], {type:"application/json"}));
    anchor.href = url;
    anchor.download = "palier-trace-" + trace.revision + ".json";
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  const last = panel.querySelector("select")?.value;
  const cost = [];
  if (trace.last_work) {
    const work = trace.last_work;
    const bytes = n => new Intl.NumberFormat(fr ? "fr" : "en", {maximumFractionDigits: 1}).format(n / 1024);
    const detail = document.createElement("div");
    detail.className = "execution-cost";
    const queries = fr
      ? `${count(work.aggregates,"mesure")} · ${count(work.aggregate_plans,"plan")} d’agrégation · ${count(work.scans,"scan")} de fichier`
      : `${count(work.aggregates,"measure")} · ${count(work.aggregate_plans,"aggregate plan")} · ${count(work.scans,"file scan")}`;
    const ipc = fr ? "Kio" : "KiB";
    const transfer = `Python → Rust${colon}${bytes(work.worker_bytes)} ${ipc} · ` +
      `Rust → ${fr ? "vue" : "view"}${colon}${bytes(work.browser_bytes)} ${ipc}`;
    detail.append(queries, document.createElement("br"), transfer);
    if (work.parquet_hits || work.parquet_joins) {
      const parquet = fr
        ? `Parquet : ${work.parquet_hits} en mémoire · ${work.parquet_joins} en lecture partagée`
        : `Parquet: ${work.parquet_hits} in memory · ${work.parquet_joins} joined`;
      detail.append(document.createElement("br"), parquet);
    }
    if (work.sql_queries || work.async_starts || work.query_hits || work.query_joins || work.query_cancels ||
        work.bytes_processed || work.bytes_billed) {
      const io = fr
        ? `${work.sql_queries} SQL · ${work.query_hits} en cache · ${work.query_joins} mutualisées · ${work.query_cancels} annulées`
        : `${work.sql_queries} SQL · ${work.query_hits} cached · ${work.query_joins} joined · ${work.query_cancels} cancelled`;
      detail.append(document.createElement("br"), io);
      if (!trace.bigquery && (work.bytes_processed || work.bytes_billed)) {
        detail.append(document.createElement("br"), "BigQuery" + colon, bytes(work.bytes_processed), ipc,
          fr ? " traités · " : " processed · ", bytes(work.bytes_billed), ipc, fr ? " facturés" : " billed");
      }
    }
    if (trace.bigquery) {
      const bq = trace.bigquery;
      const measure = (key, render) => bq[key] == null ? "—" :
        render(bq[key]) + (bq.missing[key] ? (fr ? " (partiel)" : " (partial)") : "");
      const volume = n => bytes(n) + " " + ipc;
      const slots = measure("slot_millis", () =>
        new Intl.NumberFormat(fr ? "fr" : "en", {maximumSignificantDigits: 5}).format(bq.slot_hours) + " slot-h");
      detail.append(document.createElement("br"),
        fr ? `BigQuery · session : ${bq.jobs} jobs · ${bq.load} chargements · ${bq.search} recherches · ${bq.sort} tris · ${bq.search_sort} combinés · ${bq.reuse} réutilisations`
           : `BigQuery · session: ${bq.jobs} jobs · ${bq.load} loads · ${bq.search} searches · ${bq.sort} sorts · ${bq.search_sort} combined · ${bq.reuse} reuses`,
        document.createElement("br"), slots, " · ", measure("bytes_processed", volume),
        fr ? " traités · " : " processed · ", measure("bytes_billed", volume), fr ? " facturés" : " billed");
    }
    cost.push(detail);
  }
  const extras = [];
  if (Array.isArray(trace.hints) && trace.hints.length) {
    const box = document.createElement("ul");
    box.className = "inspect-hints";
    for (const hint of trace.hints) {
      const item = document.createElement("li");
      item.textContent = formatInspectHint(hint, fr);
      box.append(item);
    }
    extras.push(box);
  }
  const sqlNodes = (trace.nodes || []).filter(n => n.sql);
  if (sqlNodes.length) {
    const sqlBox = document.createElement("details");
    sqlBox.className = "inspect-sql-section";
    const sum = document.createElement("summary");
    sum.textContent = fr
      ? `Requêtes SQL (${sqlNodes.length})`
      : `SQL queries (${sqlNodes.length})`;
    const sqlList = document.createElement("ul");
    for (const n of sqlNodes) {
      const item = document.createElement("li");
      const meta = [
        "#" + n.id,
        n.driver || "sql",
        n.cache || "",
        n.bytes_billed ? `${(n.bytes_billed / 1024).toFixed(1)} ${fr ? "Kio facturés" : "KiB billed"}` : "",
      ].filter(Boolean).join(" · ");
      const headEl = document.createElement("span");
      headEl.textContent = meta;
      const codeEl = document.createElement("code");
      codeEl.className = "inspect-sql";
      codeEl.textContent = n.sql;
      item.append(headEl, codeEl);
      sqlList.append(item);
    }
    sqlBox.append(sum, sqlList);
    extras.push(sqlBox);
  }
  panel.replaceChildren(title, ...cost, ...extras, select, graph, list, download);
  if (last && Array.from(select.options).some(opt => opt.value === last)) select.value = last;
  if (trace.truncated) title.append(fr ? " · trace partielle" : " · partial trace");
  shell.classList.add("reactive-inspector");
  shell.ontoggle = () => { if (shell.open) paint(); };
  if (shell.open) paint();
}

// Feedback is attached to a committed view, not to the optimistic cursor.
// A chip is just another entry point to the source chart's versioned control.
export function filterFeedback(elements, send) {
  let targets = new Map(), pending, offer, previewing, dirty = false;
  const source = id => {
    const entry = elements.get(id);
    return entry?.data.kind === "chart" && entry.data.props.selection_mode ? entry : null;
  };
  function preview(id, active) {
    if (active === (previewing === id)) return;
    if (previewing) for (const {view} of targets.get(previewing) || []) view.node.classList.remove("pal-impact");
    previewing = active ? id : null;
    if (active) for (const {view} of targets.get(id) || []) view.node.classList.add("pal-impact");
  }
  function chip(id) {
    const text = h("span");
    const node = h("button", { class: "pal-scope", type: "button" }, text);
    node.addEventListener("click", () => {
      const current = source(id);
      if (current && current.view.selectionName() != null)
        send(id, { data_version: current.data.props.data_version, selection: { rows: [] } });
    });
    return {node, text};
  }
  function scopes() {
    dirty = false;
    // Reconcile after all sets/deletions: in a single transaction the
    // consumer may be published before the chart, or the chart may unmount.
    const links = new Map();
    for (const entry of elements.values()) {
      const {view, data} = entry;
      if (!data.props.filter_sources && !entry.scopes) continue;
      const ids = (data.props.filter_sources || []).filter(id => source(id));
      if (!entry.scopes) {
        const bar = h("span", { class: "pal-scopes" });
        entry.scopes = {bar, chips: new Map()};
        if (data.kind === "dataframe") view.scopeHost.prepend(bar);
        else view.scopeHost.append(bar);
      }
      const {bar, chips} = entry.scopes;
      bar.hidden = !ids.length;
      for (const [id, item] of chips) if (!ids.includes(id)) {
        item.node.remove();
        chips.delete(id);
      }
      for (const id of ids) {
        const chart = source(id);
        if (!links.has(id)) links.set(id, []);
        links.get(id).push(entry);
        if (!chips.has(id)) {
          chips.set(id, chip(id));
          bar.append(chips.get(id).node);
        }
        const {node, text} = chips.get(id);
        const value = chart.view.selectionName();
        const key = chart.data.props.point_label || chart.data.props.x_label || (french() ? "Filtre" : "Filter");
        const label = key + (french() ? " : " : ": ") + (value ?? (french() ? "Tout" : "All"));
        if (text.textContent !== label || node.classList.contains("applied") !== (value != null)) {
          text.textContent = node.title = label;
          node.classList.toggle("applied", value != null);
          node.tabIndex = value == null ? -1 : 0;
          node.setAttribute("aria-disabled", String(value == null));
          node.setAttribute("aria-label", value == null ? label : (french() ? "Retirer le filtre " : "Clear filter ") + label);
        }
      }
      view.node.classList.toggle("pal-impact", ids.includes(previewing));
    }
    for (const id of new Set([...targets.keys(), ...links.keys()])) {
      const affected = links.get(id) || [];
      const names = french() ? {dataframe:"le tableau", chart:"le graphique", metric:"l’indicateur"}
                             : {dataframe:"the table", chart:"the chart", metric:"the metric"};
      const name = affected.length === 1 ? names[affected[0].data.kind] : affected.length + (french() ? " vues" : " views");
      source(id)?.view.describeReach(affected.length ? (french() ? "Filtre " : "Filters ") + name : "");
    }
    targets = links;
  }
  function dismiss() {
    if (!offer) return;
    clearTimeout(offer.timer);
    offer.node.remove();
    offer = null;
  }
  function undo() {
    const {id, before, version, after} = offer;
    dismiss();
    const chart = source(id);
    if (chart && chart.data.props.data_version === version && chart.data.props.value.selection.rows[0] === after) {
      send(id, { data_version: version, selection: { rows: before == null ? [] : [before] } });
      // One-step undo, not a ping-pong of undo toasts.
      pending = null;
    }
  }
  function show(intent, chart, after) {
    dismiss();
    const value = chart.view.selectionName();
    const label = (chart.data.props.point_label || chart.data.props.x_label) + (french() ? " : " : ": ") +
      (value ?? (french() ? "filtre retiré" : "filter cleared"));
    const node = h("div", { class:"toast pal-undo" }, h("span", {}, label),
      h("button", {type:"button", onclick:undo, "aria-keyshortcuts":"Control+z Meta+z"}, french() ? "Annuler" : "Undo"),
      h("button", {type:"button", onclick:dismiss, "aria-label":french() ? "Fermer" : "Close"}, "×"));
    document.getElementById("toasts").append(node);
    offer = {...intent, after, node};
    const pause = () => clearTimeout(offer?.timer);
    const arm = () => {
      pause();
      if (offer && !node.matches(":hover, :focus-within")) offer.timer = setTimeout(dismiss, 8000);
    };
    node.addEventListener("focusin", pause);
    node.addEventListener("pointerenter", pause);
    node.addEventListener("focusout", arm);
    node.addEventListener("pointerleave", arm);
    arm();
  }
  addEventListener("keydown", event => {
    if (!offer || event.defaultPrevented || event.isComposing || event.altKey || event.shiftKey ||
        event.target.isContentEditable || event.target.closest("input,textarea,[role=textbox],dialog")) return;
    if (event.key === "Escape" && offer.node.contains(event.target)) dismiss();
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "z") {
      event.preventDefault();
      undo();
    }
  });
  return {
    preview,
    invalidate(data) {
      if (data?.props.filter_sources || (data?.kind === "chart" && data.props.selection_mode)) dirty = true;
    },
    reset() { pending = null; dismiss(); preview(previewing, false); },
    changed(data, view, next) {
      const a = data.props, b = next.props;
      const changed = data.kind === "metric" ? a.value !== b.value :
        data.kind === "dataframe" ? a.ref !== b.ref :
        data.kind === "chart" && b.filter_sources && (a.series.length !== b.series.length ||
          b.series.some((s, i) => s.values.length !== a.series[i].values.length ||
            s.values.some((v, j) => a.series[i].values[j] !== v)));
      if (!changed || matchMedia("(prefers-reduced-motion: reduce)").matches) return;
      const part = view.node.querySelector(".metric-value, .pal-table-bar, .chart-title");
      if (part) part.animate([{backgroundColor:"var(--selected)"}, {backgroundColor:"transparent"}], 480);
    },
    sent(payload) {
      dismiss();
      pending = null;
      const id = Object.keys(payload).find(key => source(key));
      const chart = source(id);
      if (!chart || chart.data.props.missing_selection != null) return;
      const {value, data_version} = chart.data.props;
      pending = { id, event:payload.__palier_event__.id, before:value.selection.rows[0], version:data_version };
    },
    commit(info) {
      if (dirty) scopes();
      if (offer) {
        const props = source(offer.id)?.data.props;
        if (props?.data_version !== offer.version || props?.value.selection.rows[0] !== offer.after) dismiss();
      }
      if (!pending || info.native?.event !== pending.event) return;
      const intent = pending;
      pending = null;
      const chart = source(intent.id);
      if (!chart || info.cancelled || info.rejected || chart.data.props.data_version !== intent.version) return;
      const after = chart.data.props.value.selection.rows[0];
      if (intent.before !== after) show(intent, chart, after);
    },
  };
}
