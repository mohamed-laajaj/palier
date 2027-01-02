// A table that only holds the rows on screen. The server pages, filters, sorts, and exports.
import { attachRovingFocus } from "./a11y.js";
import { categoryPreview, french, h, numberLocale } from "./dom.js";

const ROW = 40; // Keep virtual offsets and CSS in lockstep.
const TIGHTEST_ROW = 32;
const CHUNK = 200;
const KEEP_PAGES = 10;
const MAX_HEIGHT = 8_000_000; // browsers cap how tall an element can be
const NUMERIC = /^(u?int|float|double|halffloat|decimal)/;
const NUMBER_INPUT = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/;
const SEARCH_THRESHOLD = 15;
const COLUMN_THRESHOLD = 6;
const SEARCH_DEBOUNCE_MS = 150;

const getLocale = () => document.documentElement?.dataset?.locale || "en";
const colLabel = (column) => column.label || column.name;
const isNumericFilter = (column) => NUMERIC.test(column.type) && column.col_type !== "text";

function normalizeNumberInput(raw) {
  const trimmed = String(raw ?? "").trim();
  if (!trimmed) return "";
  return trimmed.replace(/^([+-]?\d+),(\d+)$/, "$1.$2");
}

function buildColumnFilterSpecs(filters, columns) {
  const specs = [];
  const chips = [];
  const invalid = new Set();
  const activeColumns = new Set();
  const indices = [...filters.keys()].sort((a, b) => a - b);
  for (const index of indices) {
    if (index < 0 || index >= columns.length) continue;
    const entry = filters.get(index);
    if (!entry) continue;
    const column = columns[index];
    const label = colLabel(column);
    if (isNumericFilter(column)) {
      const min = normalizeNumberInput(entry.min);
      const max = normalizeNumberInput(entry.max);
      const minBad = Boolean(min) && (!NUMBER_INPUT.test(min) || !Number.isFinite(Number(min)));
      const maxBad = Boolean(max) && (!NUMBER_INPUT.test(max) || !Number.isFinite(Number(max)));
      if (minBad) invalid.add(`${index}:min`);
      if (maxBad) invalid.add(`${index}:max`);
      const minOk = Boolean(min) && !minBad;
      const maxOk = Boolean(max) && !maxBad;
      if (minOk && maxOk && Number(min) > Number(max)) {
        invalid.add(`${index}:min`);
        invalid.add(`${index}:max`);
        continue;
      }
      if (minOk && maxOk && Number(min) === Number(max)) {
        specs.push(`${index}:=${min}`);
        chips.push({ index, label, text: `${label} = ${min}` });
        activeColumns.add(index);
      } else {
        if (minOk) specs.push(`${index}:>=${min}`);
        if (maxOk) specs.push(`${index}:<=${max}`);
        if (minOk || maxOk) {
          const text = minOk && maxOk ? `${label}: ${min} \u2013 ${max}`
            : minOk ? `${label} \u2265 ${min}` : `${label} \u2264 ${max}`;
          chips.push({ index, label, text });
          activeColumns.add(index);
        }
      }
    } else {
      const raw = String(entry.text ?? "").trim();
      if (!raw) continue;
      if (raw.includes(";;") || /,\s*\d+\s*:\s*\S/.test(raw)) {
        invalid.add(`${index}:text`);
        continue;
      }
      const exact = Boolean(entry.exact);
      specs.push(`${index}:${exact ? "=" : "~"}${raw}`);
      chips.push({ index, label, text: `${label} ${exact ? "=" : "~"} ${raw}` });
      activeColumns.add(index);
    }
  }
  return { specs, chips, invalid, activeColumns };
}
let tableId = 0;
// Comparing the draft with the saved app temporarily unmounts blocks.
const editSorts = new Map();
const sortKey = (props) => JSON.stringify([props.block, props.columns.map((c) => c.name)]);

export function table(props, ctx) {
  const fr = french();
  const id = `pal-table-${++tableId}`;
  const head = h("div", { class: "row head", role: "row", "aria-rowindex": 1 });
  const rows = h("div", { class: "rows", role: "rowgroup" });
  const spacer = h("div", { class: "spacer" }, rows);
  const scroller = h("div", { class: "scroller", tabindex: "0" }, head, spacer);

  const countLabel = h("span", { class: "table-count", role: "status" });
  const retry = h("button", { class: "quiet table-retry", type: "button", hidden: true },
    fr ? "Réessayer" : "Retry");
  const searchInput = h("input", {
    type: "search",
    class: "table-search",
    placeholder: fr ? "Rechercher…" : "Search\u2026",
    "aria-label": fr ? "Rechercher dans le tableau" : "Search table",
  });
  const csvLink = h("a", { class: "quiet table-export", download: "" }, "CSV");
  const xlsxLink = h("a", { class: "quiet table-export", download: "" }, "XLSX");
  const exports = h("span", { class: "table-exports" }, csvLink, xlsxLink);
  const tools = h("div", { class: "table-tools", role: "toolbar", "aria-label": fr ? "Actions du tableau" : "Table actions" }, searchInput, exports);
  const selectionStatus = h("span", { class: "table-selection-status", role: "status", "aria-live": "polite" });
  const columnToggle = h("button", {
    class: "quiet column-toggle", type: "button", "aria-expanded": "false", "aria-controls": id + "-columns",
  });
  const showAll = h("button", { class: "quiet", type: "button" }, fr ? "Tout afficher" : "Show all");
  const done = h("button", { class: "quiet", type: "button" }, fr ? "Fermer" : "Close");
  const choices = h("div", { class: "column-choices" });
  const columnPanel = h("div", {
    id: id + "-columns", class: "column-panel", role: "group", hidden: true,
    "aria-label": fr ? "Colonnes visibles" : "Visible columns",
  }, choices, h("div", { class: "column-actions" },
    h("span", {}, fr ? "La recherche et l’export incluent toutes les colonnes." : "Search and export include all columns."),
    showAll, done));
  const filterToggle = h("button", {
    class: "quiet filter-toggle", type: "button", "aria-expanded": "false", "aria-controls": id + "-filters",
  }, fr ? "Filtres" : "Filters");
  const clearFilters = h("button", { class: "quiet", type: "button", disabled: true }, fr ? "Effacer" : "Clear");
  const closeFilters = h("button", { class: "quiet", type: "button" }, fr ? "Fermer" : "Close");
  const filterFields = h("div", { class: "filter-grid" });
  const filterPanel = h("div", {
    id: id + "-filters", class: "filter-panel", role: "group", hidden: true,
    "aria-label": fr ? "Filtres par colonne" : "Column filters",
  }, filterFields, h("div", { class: "column-actions" },
    h("span", {}, fr ? "Les filtres s’appliquent à la pagination et aux exports CSV/XLSX." : "Filters apply to paging and CSV/XLSX exports."),
    clearFilters, closeFilters));
  const filterChips = h("div", { class: "filter-chips", role: "group", hidden: true, "aria-label": fr ? "Filtres actifs" : "Active column filters" });
  const foot = h("div", { class: "count pal-table-bar" }, countLabel, retry, selectionStatus, columnToggle, filterToggle, tools);
  const empty = h("p", { class: "table-empty", role: "status", hidden: true });
  const detailTitle = h("h2", { id: id + "-title", "aria-live": "polite" }, fr ? "Détail de la ligne" : "Row details");
  const detailFields = h("dl");
  const detailPosition = h("span", { role: "status" });
  const previous = h("button", {
    class: "tool", type: "button", "aria-keyshortcuts": "ArrowLeft",
    "aria-label": fr ? "Ligne précédente" : "Previous row", onclick: () => stepDetail(-1),
  }, "‹");
  const nextRow = h("button", {
    class: "tool", type: "button", "aria-keyshortcuts": "ArrowRight",
    "aria-label": fr ? "Ligne suivante" : "Next row", onclick: () => stepDetail(1),
  }, "›");
  const dialog = h("dialog", { class: "row-detail", "aria-labelledby": detailTitle.id },
    h("header", {}, detailTitle, h("button", {
      type: "button", class: "tool", "aria-label": fr ? "Fermer" : "Close", onclick: () => dialog.close(),
    }, "×")), detailFields, h("footer", {}, detailPosition, previous, nextRow));
  const node = h("div", { class: "table pal-table" }, foot, filterChips, columnPanel, filterPanel, scroller, empty, dialog);
  node.classList.toggle("borderless", props.border === false);
  // Roving focus only targets action buttons / export links; <input type="search"> stays free for text editing.
  const toolbarRoving = attachRovingFocus(tools, "button:not([disabled]), a.table-export", { orientation: "horizontal" });
  const headRoving = attachRovingFocus(head, "button:not([disabled])", { orientation: "horizontal" });

  let state = null;
  let rowHeight = ROW;
  let selectedRows = new Set(props.value?.selection?.rows ?? []);
  let searchTimer = 0;
  let filterTimer = 0;
  let loadingTimer = 0;
  let activeRow = 0;
  let viewportRows = 1;
  let firstVisible = 0;
  let keyColumn = -1;
  // This is a local projection, not a new server query. Preserve the original
  // indices for sorting, virtual pages, exports and the full record dialog.
  const hiddenColumns = new Set();
  const columnFilters = new Map();
  const filterControls = new Map();
  let visibleColumns = [];
  let link, category = -1;
  const rowValues = new WeakMap();
  function connect(next) {
    link?.close();
    link = null;
    if (!next.highlight) return;
    category = next.columns.findIndex(c => c.name === next.highlight.column);
    link = categoryPreview(next.highlight.chart, value => {
      for (const row of rows.children) {
        row.classList.toggle("preview", value != null && rowValues.get(row) === value);
      }
    });
  }
  rows.addEventListener("pointerover", event => {
    if (link) link.show(rowValues.get(event.target.closest(".row")) ?? null);
  });
  rows.addEventListener("pointerleave", () => link?.show(null));
  scroller.addEventListener("blur", () => link?.show(null));

  // Opt in per table. Never persist search strings, row keys, data or filters.
  const preference = p => "palier:columns:v1:" + p.remember_columns;
  function remember() {
    const p = state.props;
    if (!p.remember_columns) return;
    try {
      if (hiddenColumns.size) {
        localStorage.setItem(preference(p), JSON.stringify([...hiddenColumns].map(i => p.columns[i].name)));
      } else localStorage.removeItem(preference(p));
    } catch { /* Storage is optional, e.g. a private browsing context. */ }
  }
  function restore(p, sort) {
    hiddenColumns.clear();
    if (!p.remember_columns || p.columns.length < COLUMN_THRESHOLD) return;
    try {
      const names = JSON.parse(localStorage.getItem(preference(p)));
      if (Array.isArray(names)) p.columns.forEach((column, i) => {
        if (i !== keyColumn && i !== sort?.index && names.includes(column.name)) hiddenColumns.add(i);
      });
      if (hiddenColumns.size === p.columns.length) hiddenColumns.clear();
    } catch { /* Ignore corrupt or unavailable preferences. */ }
  }

  function setPanel(open) {
    if (open && !filterPanel.hidden) setFilterPanel(false, false);
    columnPanel.hidden = !open;
    columnToggle.setAttribute("aria-expanded", String(open));
    if (open) (choices.querySelector("input:enabled") || done).focus();
    else columnToggle.focus();
  }
  function setFilterPanel(open, moveFocus = true) {
    if (open && !columnPanel.hidden) {
      columnPanel.hidden = true;
      columnToggle.setAttribute("aria-expanded", "false");
    }
    filterPanel.hidden = !open;
    filterToggle.setAttribute("aria-expanded", String(open));
    if (!moveFocus) return;
    if (open) (filterFields.querySelector("input") || closeFilters).focus();
    else filterToggle.focus();
  }
  columnToggle.onclick = () => setPanel(columnPanel.hidden);
  done.onclick = () => setPanel(false);
  columnPanel.onkeydown = event => {
    if (event.key === "Escape") { event.preventDefault(); setPanel(false); }
  };
  filterToggle.onclick = () => setFilterPanel(filterPanel.hidden);
  closeFilters.onclick = () => setFilterPanel(false);
  filterPanel.onkeydown = event => {
    if (event.key === "Escape") { event.preventDefault(); setFilterPanel(false); }
  };
  clearFilters.onclick = () => {
    clearTimeout(filterTimer);
    columnFilters.clear();
    syncFilterInputs();
    applyFilters(true);
    closeFilters.focus();
  };
  showAll.onclick = () => {
    hiddenColumns.clear();
    remember();
    drawHead();
    draw();
    done.focus();
  };

  function syncFilterInputs() {
    for (const [index, ctrl] of filterControls) {
      const entry = columnFilters.get(index) || {};
      if (ctrl.numeric) {
        if (ctrl.min.value !== (entry.min ?? "")) ctrl.min.value = entry.min ?? "";
        if (ctrl.max.value !== (entry.max ?? "")) ctrl.max.value = entry.max ?? "";
      } else {
        if (ctrl.text.value !== (entry.text ?? "")) ctrl.text.value = entry.text ?? "";
        ctrl.exact.setAttribute("aria-pressed", String(Boolean(entry.exact)));
      }
    }
  }

  function updateFilterChrome(compiled) {
    const count = compiled.activeColumns.size;
    filterToggle.textContent = (fr ? "Filtres" : "Filters") + (count ? ` · ${count}` : "");
    filterToggle.classList.toggle("active-filter", count > 0);
    clearFilters.disabled = columnFilters.size === 0;
    for (const [index, ctrl] of filterControls) {
      if (ctrl.numeric) {
        const minBad = compiled.invalid.has(`${index}:min`);
        const maxBad = compiled.invalid.has(`${index}:max`);
        ctrl.min.setAttribute("aria-invalid", String(minBad));
        ctrl.max.setAttribute("aria-invalid", String(maxBad));
      } else {
        ctrl.text.setAttribute("aria-invalid", String(compiled.invalid.has(`${index}:text`)));
      }
    }
    filterChips.hidden = compiled.chips.length === 0;
    filterChips.replaceChildren(...compiled.chips.map((chip) => {
      const remove = h("button", {
        type: "button",
        class: "filter-chip",
        title: fr ? `Retirer le filtre ${chip.label}` : `Clear ${chip.label} filter`,
        onclick: () => {
          clearTimeout(filterTimer);
          columnFilters.delete(chip.index);
          syncFilterInputs();
          applyFilters(true);
        },
      }, h("span", {}, chip.text), h("span", { class: "filter-chip-x", "aria-hidden": "true" }, "×"));
      return remove;
    }));
  }

  function applyFilters(immediate = false) {
    clearTimeout(filterTimer);
    const run = () => {
      if (!state) return;
      const compiled = buildColumnFilterSpecs(columnFilters, state.props.columns);
      updateFilterChrome(compiled);
      const changed = JSON.stringify(compiled.specs) !== JSON.stringify(state.filterSpecs);
      if (!changed) return;
      scroller.scrollTop = 0;
      reset(state.props, state.sort, state.query, compiled);
    };
    if (immediate) run();
    else filterTimer = setTimeout(run, SEARCH_DEBOUNCE_MS);
  }

  function filterOptions() {
    const columns = state.props.columns;
    filterControls.clear();
    const disabled = state.props.searchable === false || columns.length === 0;
    filterToggle.hidden = disabled;
    if (disabled) {
      filterPanel.hidden = true;
      filterToggle.setAttribute("aria-expanded", "false");
      filterChips.hidden = true;
      filterFields.replaceChildren();
      return;
    }
    filterFields.replaceChildren(...columns.map((column, index) => {
      const label = colLabel(column);
      const entry = columnFilters.get(index) || {};
      if (isNumericFilter(column)) {
        const minInput = h("input", {
          type: "text",
          inputmode: "decimal",
          class: "filter-input",
          value: entry.min ?? "",
          placeholder: fr ? "≥ Min" : "≥ Min",
          "aria-label": `${label} (${fr ? "minimum" : "minimum"})`,
        });
        const maxInput = h("input", {
          type: "text",
          inputmode: "decimal",
          class: "filter-input",
          value: entry.max ?? "",
          placeholder: fr ? "≤ Max" : "≤ Max",
          "aria-label": `${label} (${fr ? "maximum" : "maximum"})`,
        });
        const onInput = () => {
          const min = minInput.value, max = maxInput.value;
          if (!min.trim() && !max.trim()) columnFilters.delete(index);
          else columnFilters.set(index, { min, max });
          applyFilters(false);
        };
        minInput.addEventListener("input", onInput);
        maxInput.addEventListener("input", onInput);
        filterControls.set(index, { numeric: true, min: minInput, max: maxInput });
        return h("div", { class: "filter-field" },
          h("span", { class: "filter-label" }, label),
          h("div", { class: "filter-pair" }, minInput, maxInput));
      }
      const textInput = h("input", {
        type: "search",
        class: "filter-input",
        value: entry.text ?? "",
        placeholder: fr ? "Contient…" : "Contains\u2026",
        "aria-label": `${label} (${fr ? "filtre" : "filter"})`,
      });
      const exactBtn = h("button", {
        type: "button",
        class: "quiet filter-exact",
        "aria-pressed": String(Boolean(entry.exact)),
        title: fr ? "Correspondance exacte" : "Exact match",
        "aria-label": `${label}: ${fr ? "correspondance exacte" : "exact match"}`,
      }, "=");
      const syncText = (immediate) => {
        const text = textInput.value;
        const exact = exactBtn.getAttribute("aria-pressed") === "true";
        if (!text.trim() && !exact) columnFilters.delete(index);
        else columnFilters.set(index, { text, exact });
        applyFilters(immediate);
      };
      textInput.addEventListener("input", () => syncText(false));
      exactBtn.onclick = () => {
        const next = exactBtn.getAttribute("aria-pressed") !== "true";
        exactBtn.setAttribute("aria-pressed", String(next));
        syncText(true);
      };
      filterControls.set(index, { numeric: false, text: textInput, exact: exactBtn });
      return h("div", { class: "filter-field" },
        h("span", { class: "filter-label" }, label),
        h("div", { class: "filter-text-row" }, textInput, exactBtn));
    }));
  }

  function columnOptions() {
    const columns = state.props.columns;
    columnToggle.hidden = columns.length < COLUMN_THRESHOLD;
    if (columnToggle.hidden) {
      columnPanel.hidden = true;
      columnToggle.setAttribute("aria-expanded", "false");
      choices.replaceChildren();
      return;
    }
    choices.replaceChildren(...columns.map((column, index) => {
      const input = h("input", { type: "checkbox", checked: true });
      input.onchange = () => {
        if (input.checked) hiddenColumns.delete(index);
        else hiddenColumns.add(index);
        remember();
        drawHead();
        draw();
      };
      return h("label", {}, input, colLabel(column));
    }));
  }

  function projectColumns() {
    const { columns } = state.props;
    visibleColumns = columns.map((column, index) => ({ column, index })).filter(c => !hiddenColumns.has(c.index));
    scroller.setAttribute("aria-colcount", String(columns.length));
    if (columnToggle.hidden) return;
    columnToggle.textContent = (fr ? "Colonnes" : "Columns") +
      (hiddenColumns.size ? ` · ${visibleColumns.length}/${columns.length}` : "");
    showAll.disabled = !hiddenColumns.size;
    choices.querySelectorAll("input").forEach((input, index) => {
      input.checked = !hiddenColumns.has(index);
      const key = index === keyColumn, sorted = index === state.sort?.index;
      input.disabled = key || sorted || (input.checked && visibleColumns.length === 1);
      const reason = key ? (fr ? "Clé de la fiche" : "Record key")
        : sorted ? (fr ? "Colonne de tri" : "Sort column")
        : input.disabled ? (fr ? "Dernière colonne visible" : "Last visible column") : "";
      input.parentElement.title = reason;
      if (reason) input.setAttribute("aria-description", reason);
      else input.removeAttribute("aria-description");
    });
  }

  // Follow the displayed order, not the underlying row ids. Reading a record
  // never selects it, even when crossing a page of the virtual table.
  let detailIndex = -1;
  let pendingDetail = -1;
  function showDetail(index, pointer = false) {
    const values = state.chunks.get(Math.floor(index / CHUNK))?.rows[index % CHUNK];
    if (!values || keyColumn < 0) return;
    detailIndex = index;
    pendingDetail = -1;
    const columns = state.props.columns;
    detailTitle.textContent = colLabel(columns[keyColumn]) + " · " + show(values[keyColumn], columns[keyColumn]);
    detailFields.replaceChildren(...columns.flatMap((column, i) => i === keyColumn ? [] : [
      h("dt", {}, colLabel(column)), h("dd", {}, show(values[i], column)),
    ]));
    detailPosition.textContent = `${(index + 1).toLocaleString(getLocale())} / ${state.total.toLocaleString(getLocale())}`;
    previous.disabled = index === 0;
    nextRow.disabled = index + 1 === state.total;
    if (!dialog.open) {
      activeRow = index;
      dialog.classList.toggle("pointer-open", pointer);
      dialog.showModal();
    } else {
      moveRow(index);
      if (previous.disabled && !nextRow.disabled) nextRow.focus({ preventScroll: true });
      if (nextRow.disabled && !previous.disabled) previous.focus({ preventScroll: true });
    }
  }
  function stepDetail(direction) {
    const index = detailIndex + direction;
    if (pendingDetail >= 0 || index < 0 || index >= state.total) return;
    const chunk = Math.floor(index / CHUNK);
    if (state.chunks.get(chunk)) return showDetail(index);
    pendingDetail = index;
    detailPosition.textContent = fr ? "Chargement…" : "Loading…";
    if (!state.loads.has(chunk)) load(chunk);
  }
  dialog.addEventListener("keydown", event => {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    stepDetail(event.key === "ArrowLeft" ? -1 : 1);
  });
  // Virtual rows can be recycled while the dialog is open; focus the stable grid.
  dialog.addEventListener("close", () => {
    pendingDetail = -1;
    if (node.isConnected) scroller.focus({ preventScroll: true });
  });

  function buildExportHref(format, opts = {}) {
    if (!state) return "#";
    const { props: current, sort } = state;
    // Include a search or column filter typed immediately before the click, even during debounce.
    const query = searchInput.value.trim();
    const { specs } = buildColumnFilterSpecs(columnFilters, current.columns);
    const params = new URLSearchParams({ format });
    if (sort) {
      params.set("sort", sort.index);
      params.set("desc", sort.desc);
    }
    if (query) params.set("q", query);
    for (const spec of specs) params.append("filter", spec);
    if (opts.filename) params.set("filename", opts.filename);
    if (opts.safe_formulas) params.set("safe_formulas", "1");
    if (opts.excel_types === "native") params.set("excel_types", "native");
    return `./table/${ctx.sid()}/${current.ref}/export?${params}`;
  }

  function refreshExportLinks() {
    csvLink.href = buildExportHref("csv");
    xlsxLink.hidden = !state.countKnown || state.total >= 1048576;
    csvLink.title = xlsxLink.hidden && state.countKnown
      ? (fr ? "La vue dépasse une feuille Excel. Exporter toutes les lignes en CSV."
            : "More than one Excel sheet. Export all rows as CSV.")
      : "";
    if (!xlsxLink.hidden) xlsxLink.href = buildExportHref("xlsx");
    else xlsxLink.removeAttribute("href");
  }

  csvLink.addEventListener("pointerenter", refreshExportLinks);
  csvLink.addEventListener("click", refreshExportLinks);
  xlsxLink.addEventListener("click", refreshExportLinks);
  csvLink.addEventListener("focus", refreshExportLinks);
  xlsxLink.addEventListener("pointerenter", refreshExportLinks);
  xlsxLink.addEventListener("focus", refreshExportLinks);

  function updateCount() {
    if (!state) return;
    const locale = numberLocale();
    const total = state.props.rows;
    const filtered = state.total;
    const isFiltered = Boolean(state.query || state.filterSpecs.length);
    const noun = fr ? (total > 1 ? "lignes" : "ligne") : (total === 1 ? "row" : "rows");
    const prefix = isFiltered ? (state.countKnown ? `${filtered.toLocaleString(locale)} / ` : "… / ") : "";
    countLabel.textContent = `${prefix}${total.toLocaleString(locale)} ${noun}`;
    empty.hidden = filtered !== 0;
    if (!filtered) empty.textContent = isFiltered
      ? (fr ? "Aucune ligne trouvée. Modifiez la recherche ou les filtres." : "No matches. Change your search or filters.")
      : (fr ? "Aucune ligne sur ce périmètre." : "No rows for these filters.");
  }

  // An unloaded chunk is null until resolved. If its request has finished,
  // wait for an explicit retry instead of refetching on every scroll frame.
  function updateLoading(firstPage, lastPage) {
    let waiting = false, failed = false, reference;
    for (let c = firstPage; c <= lastPage; c++) {
      if (state.loads.has(c)) waiting = true;
      else if (state.chunks.get(c) === null) {
        failed = true;
        reference ??= state.failures.get(c);
      }
    }
    const wasFailed = !retry.hidden;
    if (failed !== wasFailed || reference !== state.reference) {
      state.reference = reference;
      retry.hidden = !failed;
      if (failed && state.expired) {
        countLabel.textContent = fr ? "Résultat expiré. Actualisez la page." : "Result expired. Reload the page.";
        retry.hidden = true;
      } else if (failed) {
        const message = fr ? "Chargement impossible." : "Could not load rows.";
        const label = fr ? "Référence :" : "Reference:";
        countLabel.textContent = reference ? `${message} ${label} ${reference}` : message;
      } else updateCount();
    }
    if (waiting === state.waiting) return;
    state.waiting = waiting;
    scroller.setAttribute("aria-busy", String(waiting));
    clearTimeout(loadingTimer);
    node.classList.remove("pal-fetching");
    if (waiting) loadingTimer = setTimeout(() => node.classList.add("pal-fetching"), 180);
  }
  retry.addEventListener("click", () => {
    for (const [chunk, page] of state.chunks) {
      if (page === null && !state.loads.has(chunk)) {
        state.chunks.delete(chunk);
        state.failures.delete(chunk);
      }
    }
    scroller.focus({ preventScroll: true });
    draw();
  });

  function updateSpacer() {
    const full = state.total * rowHeight;
    state.height = Math.min(full, MAX_HEIGHT);
    spacer.style.height = `${state.height}px`;
    scroller.setAttribute("aria-rowcount", state.total + 1);
  }

  function selectionCount(props) {
    return props.selection_limit
      ? (fr ? "Sélection : " : "Selected: ") + selectedRows.size + "/" + props.selection_limit
      : "";
  }

  function toggleRowSelection(rowIndex) {
    const mode = state?.props?.selection_mode;
    if (!mode || !ctx?.send) return;
    const before = new Set(selectedRows);
    const isSingle = mode === "single-row" || (Array.isArray(mode) && mode.includes("single-row"));
    if (isSingle) {
      if (selectedRows.has(rowIndex)) selectedRows.clear();
      else selectedRows = new Set([rowIndex]);
    } else {
      if (selectedRows.has(rowIndex)) selectedRows.delete(rowIndex);
      else selectedRows.add(rowIndex);
    }
    const limit = state.props.selection_limit;
    if (limit && selectedRows.size > limit) {
      selectedRows = before;
      selectionStatus.textContent = (fr ? "Sélection limitée à " : "Selection limit: ") + limit;
      return;
    }
    const rowsSorted = [...selectedRows].sort((a, b) => a - b);
    const sent = ctx.send({ data_version: state.props.data_version, selection: { rows: rowsSorted, columns: [] } });
    if (sent === false) selectedRows = before;
    selectionStatus.textContent = selectionCount(state.props);
    draw();
  }

  function reset(next, sort, query = "", compiledFilters = null) {
    if (dialog.open) dialog.close();
    pendingDetail = -1;
    retry.hidden = true;
    keyColumn = next.columns.findIndex(column => column.name === next.row_key);
    const newSchema = !state || next.row_key !== state.props.row_key ||
      (next.columns !== state.props.columns && JSON.stringify(next.columns) !== JSON.stringify(state.props.columns));
    if (newSchema || next.remember_columns !== state.props.remember_columns) restore(next, sort);
    if (newSchema || next.searchable === false) columnFilters.clear();
    const compiled = compiledFilters ?? buildColumnFilterSpecs(columnFilters, next.columns);
    if (newSchema || next.highlight?.chart !== state.props.highlight?.chart ||
        next.highlight?.column !== state.props.highlight?.column) connect(next);
    else link?.show(null);
    const newData = next.data_version !== state?.props?.data_version || next.ref !== state?.props?.ref;
    for (const controller of state?.loads.values() ?? []) controller.abort();
    const priorSize = selectedRows.size;
    if (newData || next !== state?.props) selectedRows = new Set(next.value?.selection?.rows ?? []);
    selectionStatus.textContent = newData && priorSize > selectedRows.size
      ? (fr ? "Des lignes sélectionnées ne sont plus disponibles." : "Selected rows are no longer available.") : selectionCount(next);
    const sameFilters = state && JSON.stringify(state.filterSpecs) === JSON.stringify(compiled.specs);
    const keepViewport = state && newData && state.query === query && sameFilters && state.sort === sort &&
      state.props.selection_mode === next.selection_mode && next.selection_mode;
    activeRow = keepViewport ? Math.min(activeRow, Math.max(next.rows - 1, 0)) : 0;
    if (!keepViewport) scroller.scrollTop = 0;
    scroller.setAttribute("role", next.selection_mode || link ? "grid" : "table");
    if (next.selection_mode) {
      const help = fr ? "Tableau. Flèches pour naviguer, Entrée ou Espace pour sélectionner." : "Table. Arrow keys to navigate, Enter or Space to select.";
      scroller.setAttribute("aria-label", help + (keyColumn < 0 ? "" : fr ? " Alt + Entrée pour le détail." : " Alt + Enter for details."));
      if (keyColumn >= 0) scroller.setAttribute("aria-keyshortcuts", "Alt+Enter");
      else scroller.removeAttribute("aria-keyshortcuts");
      scroller.setAttribute("aria-multiselectable", String(next.selection_mode === "multi-row"));
    } else {
      scroller.removeAttribute("aria-label");
      scroller.removeAttribute("aria-multiselectable");
      if (link) scroller.setAttribute("aria-label", fr ? "Flèches pour repérer une ligne sur le graphique." : "Use arrow keys to highlight rows on the chart.");
    }
    const isFiltered = Boolean(query || compiled.specs.length);
    state = {
      props: next,
      sort,
      query,
      filterSpecs: compiled.specs,
      filteredColumns: compiled.activeColumns,
      total: next.rows,
      countKnown: !isFiltered,
      chunks: new Map(),
      loads: new Map(),
      failures: new Map(),
      version: (state?.version ?? 0) + 1,
    };
    if (!sort && !isFiltered && next.initial_page && Array.isArray(next.initial_page.rows)) {
      state.chunks.set(0, { rows: next.initial_page.rows, indices: next.initial_page.indices });
    }
    if (newSchema) {
      columnOptions();
      filterOptions();
    } else if (next.searchable === false || next.columns.length === 0) {
      filterToggle.hidden = true;
      filterPanel.hidden = true;
      filterToggle.setAttribute("aria-expanded", "false");
    } else if (filterToggle.hidden) {
      filterOptions();
    }
    updateFilterChrome(compiled);
    rowHeight = fitRow(next);
    node.style.setProperty("--row", `${rowHeight}px`);
    updateSpacer();
    scroller.style.maxHeight = `${next.height}px`;
    searchInput.hidden = !(next.searchable ?? next.rows > SEARCH_THRESHOLD);
    if (searchInput.value.trim() !== query) searchInput.value = query;
    exports.hidden = next.rows === 0;
    refreshExportLinks();
    toolbarRoving.sync();
    updateCount();
    drawHead();
    draw();
  }

  searchInput.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      if (!state) return;
      const q = searchInput.value.trim();
      if (q === state.query) return;
      scroller.scrollTop = 0;
      reset(state.props, state.sort, q);
    }, SEARCH_DEBOUNCE_MS);
  });

  function drawHead() {
    projectColumns();
    fitColumns(state.chunks.get(0)?.rows ?? []);
    head.replaceChildren(...visibleColumns.map(({ column, index }) => {
      const active = state.sort?.index === index;
      const filtered = state.filteredColumns.has(index);
      const direction = active ? (state.sort.desc ? "descending" : "ascending") : "none";
      const mark = (active ? (state.sort.desc ? " \u2193" : " \u2191") : "") + (filtered ? " \u2022" : "");
      return h("div", {
        role: "columnheader",
        "aria-colindex": index + 1,
        "aria-sort": direction,
        "data-filtered": filtered ? "true" : null,
        class: cellClass(column),
      },
        h("button", { type: "button", title: column.help ?? `${colLabel(column)} (${column.type})`, onclick: () => sortBy(index) },
          colLabel(column) + mark));
    }));
    headRoving.sync();
  }

  function sortBy(index) {
    const { sort, props: current } = state;
    const query = searchInput.value.trim();
    if (sort?.index !== index) reset(current, { index, desc: false }, query);
    else reset(current, sort.desc ? null : { index, desc: true }, query);
    if (current.block) {
      if (state.sort) editSorts.set(sortKey(current), state.sort);
      else editSorts.delete(sortKey(current));
    }
    head.querySelector(`[aria-colindex="${index + 1}"] button`)?.focus();
  }

  async function load(chunk) {
    const { version, props: current, sort, query: q, filterSpecs } = state;
    const controller = new AbortController();
    state.loads.set(chunk, controller);
    state.chunks.set(chunk, null);
    const params = new URLSearchParams({ offset: chunk * CHUNK, limit: CHUNK });
    if (sort) params.set("sort", sort.index), params.set("desc", sort.desc);
    if (q) params.set("q", q);
    for (const spec of filterSpecs) params.append("filter", spec);
    try {
      const response = await fetch(`./table/${ctx.sid()}/${current.ref}?${params}`, { signal: controller.signal });
      if (response.status === 410 && !controller.signal.aborted && state.version === version) {
        state.expired = true;
        exports.hidden = true;
      }
      if (response.status === 502 && !controller.signal.aborted && state.version === version) {
        const reference = response.headers?.get?.("x-palier-error-reference");
        if (/^E-[0-9A-F]{8}$/.test(reference)) state.failures.set(chunk, reference);
      }
      if (!response.ok) throw new Error(`table: HTTP ${response.status}`);
      const page = await response.json();
      if (controller.signal.aborted || state.version !== version) return;
      state.loads.delete(chunk);
      state.chunks.set(chunk, { rows: page.rows, indices: page.indices });
      if (typeof page.total === "number" && (!state.countKnown || page.total !== state.total)) {
        state.countKnown = true;
        state.total = page.total;
        refreshExportLinks();
        updateSpacer();
        if (retry.hidden) updateCount();
      }
      if (chunk === 0) fitColumns(page.rows);
    } catch {
      if (controller.signal.aborted || state.version !== version) return;
      state.loads.delete(chunk);
    }
    if (dialog.open && Math.floor(pendingDetail / CHUNK) === chunk) {
      if (state.chunks.get(chunk)) showDetail(pendingDetail);
      else {
        pendingDetail = -1;
        detailPosition.textContent = fr ? "Échec. Réessayez." : "Failed. Try again.";
      }
    }
    draw();
  }

  function fitColumns(sample) {
    let total = 0, compactTotal = 0;
    const compact = [];
    const widths = visibleColumns.map(({ column, index }) => {
      const longest = Math.max(colLabel(column).length + 2, ...sample.slice(0, 50).map((r) => show(r[index], column).length));
      // Use px (not ch) so `.head` (13.5px) and body `.row` (14.5px) share exact pixel tracks.
      const px = Math.min(40, Math.max(6, longest)) * 9 + 3;
      if (index === visibleColumns[0].index) {
        node.classList.toggle("pinned-key", (index === keyColumn || (link && index === category)) && px <= 120);
      }
      total += px;
      const small = Math.max(48, Math.min(40, longest) * 9 + 6);
      compactTotal += small;
      compact.push(`minmax(calc(${small}px + var(--sp-2)), 1fr)`);
      return `minmax(calc(${px}px + var(--sp-6)), 1fr)`;
    });
    // Include cell and row insets in the scroll width, at every density.
    node.style.setProperty("--compact-columns", compact.join(" "));
    node.style.setProperty("--compact-width", `calc(${compactTotal}px + ${widths.length} * var(--sp-2) + var(--sp-3))`);
    node.style.setProperty("--columns", widths.join(" "));
    node.style.setProperty("--table-width", `calc(${total}px + ${widths.length} * var(--sp-6) + var(--sp-7))`);
  }

  function draw() {
    if (!state) return;
    const { props: current, chunks, height, total } = state;
    const selectable = Boolean(current.selection_mode);
    const viewport = scroller.clientHeight || Math.min(current.height || 360, height);
    const visible = Math.ceil(viewport / rowHeight) + 2;
    const room = Math.max(1, height - viewport + rowHeight);
    viewportRows = Math.max(1, Math.floor(viewport / rowHeight) - 1);
    const last = Math.max(0, total - viewportRows);
    const scaled = height === MAX_HEIGHT;
    const first = scaled
      ? Math.min(last, Math.floor((scroller.scrollTop / room) * last))
      : Math.min(last, Math.floor(scroller.scrollTop / rowHeight));
    const end = Math.min(total, first + visible);
    firstVisible = first;
    activeRow = Math.max(first, Math.min(activeRow, first + viewportRows - 1, total - 1));
    if ((selectable || link) && total) scroller.setAttribute("aria-activedescendant", `${id}-${activeRow}`);
    else scroller.removeAttribute("aria-activedescendant");
    const startPage = Math.floor(first / CHUNK), endPage = Math.floor((end - 1) / CHUNK);
    if (end > first) {
      for (let c = startPage; c <= endPage; c++) {
        if (!chunks.has(c)) load(c);
      }
      for (const c of chunks.keys()) {
        if (chunks.size <= KEEP_PAGES) break;
        if ((c >= startPage && c <= endPage) || c === Math.floor(pendingDetail / CHUNK)) continue;
        state.loads.get(c)?.abort();
        state.loads.delete(c);
        state.failures.delete(c);
        chunks.delete(c);
      }
    }
    updateLoading(startPage, endPage);
    const drawn = [];
    for (let i = first; i < end; i++) {
      const chunkData = chunks.get(Math.floor(i / CHUNK));
      const values = chunkData?.rows?.[i % CHUNK];
      const loadedIndex = chunkData?.indices?.[i % CHUNK];
      const origIndex = loadedIndex !== undefined ? loadedIndex : (!values || state.sort || state.query || state.filterSpecs.length ? undefined : i);
      const isSelected = selectable && origIndex !== undefined && selectedRows.has(origIndex);
      const rowAttrs = {
        class: !values ? "row pending-row" : isSelected ? "row selected" : (selectable ? "row selectable" : "row"),
        role: "row",
        id: `${id}-${i}`,
        "aria-rowindex": i + 2,
      };
      if ((selectable || link) && i === activeRow && document.activeElement === scroller) {
        rowAttrs.style = { outline: "2px solid var(--accent)", outlineOffset: "-2px" };
      }
      if (selectable && origIndex !== undefined) {
        rowAttrs["aria-selected"] = String(isSelected);
        rowAttrs.onclick = () => { activeRow = i; toggleRowSelection(origIndex); };
      }
      drawn.push(h("div", rowAttrs,
        ...visibleColumns.map(({ column, index }) => {
          let cell = values ? renderCell(values[index], column) : "";
          if (values && index === keyColumn) {
            const text = show(values[index], column);
            cell = h("button", {
              type: "button", class: "row-key", tabindex: "-1", "aria-haspopup": "dialog",
              title: (fr ? "Détail de " : "Details for ") + text + " (Alt + Enter)",
              onclick: event => { event.stopPropagation(); showDetail(i, event.detail > 0); },
            }, text);
          }
          return h("div", { role: selectable || link ? "gridcell" : "cell", "aria-colindex": index + 1, class: cellClass(column) }, cell);
        })));
      if (link && values) {
        const value = values[category];
        // Wire Int64 cells use strings for lossless table display, while a
        // chart's scale uses numbers. Never coerce an identifier like "001".
        const numeric = NUMERIC.test(current.columns[category].type);
        rowValues.set(drawn.at(-1), numeric && typeof value === "string" && Number.isSafeInteger(+value) ? +value : value);
      }
    }
    rows.style.transform = `translateY(${scaled ? scroller.scrollTop : first * rowHeight}px)`;
    rows.replaceChildren(...drawn);
    if (link && document.activeElement === scroller) link.show(rowValues.get(drawn[activeRow - first]) ?? null);
    link?.repaint();
  }

  scroller.addEventListener("keydown", (event) => {
    if (event.target !== scroller || !(state?.props.selection_mode || link) || !state.total) return;
    if (event.key === "Enter" && event.altKey && keyColumn >= 0) {
      event.preventDefault();
      showDetail(activeRow);
      return;
    }
    if (state.props.selection_mode && (event.key === " " || event.key === "Enter")) {
      event.preventDefault();
      const chunk = state.chunks.get(Math.floor(activeRow / CHUNK));
      const i = activeRow % CHUNK;
      const original = chunk?.indices?.[i] ?? (!state.query && !state.sort && !state.filterSpecs.length && chunk?.rows[i] ? activeRow : null);
      if (original !== null) toggleRowSelection(original);
      return;
    }
    const target = { ArrowUp: activeRow - 1, ArrowDown: activeRow + 1, Home: 0, End: state.total - 1,
      PageUp: activeRow - viewportRows, PageDown: activeRow + viewportRows }[event.key];
    if (target === undefined) return;
    event.preventDefault();
    moveRow(target);
  });
  function moveRow(target) {
    activeRow = Math.min(state.total - 1, Math.max(0, target));
    const first = Math.max(0, Math.min(activeRow, Math.max(firstVisible, activeRow - viewportRows + 1)));
    const room = state.height - scroller.clientHeight + rowHeight;
    scroller.scrollTop = state.height === MAX_HEIGHT
      ? Math.ceil(first * room / Math.max(1, state.total - viewportRows)) : first * rowHeight;
    draw();
  }
  let roFrame = 0;
  const schedule = () => {
    if (!state || roFrame) return;
    roFrame = requestAnimationFrame(() => {
      roFrame = 0;
      if (state) draw();
    });
  };
  scroller.addEventListener("scroll", schedule, { passive: true });
  scroller.addEventListener("focus", schedule);
  scroller.addEventListener("blur", schedule);
  const observer = new ResizeObserver(schedule);
  observer.observe(scroller);
  reset(props, props.block ? editSorts.get(sortKey(props)) : null);
  return {
    node,
    scopeHost: foot,
    formatNumbers() {
      updateCount();
      draw();
      if (dialog.open) showDetail(detailIndex);
    },
    exportHref(format, opts = {}) {
      if (state.expired) return null;
      const { specs } = buildColumnFilterSpecs(columnFilters, state.props.columns);
      const liveSynced = searchInput.value.trim() === state.query &&
        JSON.stringify(specs) === JSON.stringify(state.filterSpecs);
      if (format === "xlsx" && state.countKnown && state.total >= 1048576 && liveSynced) {
        const offer = fr
          ? "Plus de 1 048 575 lignes. Télécharger toute la vue en CSV à la place du fichier Excel ?"
          : "More than 1,048,575 rows. Download the entire view as CSV instead of Excel?";
        if (!window.confirm(offer)) return null;
        return buildExportHref("csv", opts);
      }
      return buildExportHref(format, opts);
    },
    update(next) {
      node.classList.toggle("borderless", next.border === false);
      const sameColumns = JSON.stringify(next.columns) === JSON.stringify(state.props.columns);
      const sameSelection = next.selection_mode === state.props.selection_mode;
      if (next.ref !== state.props.ref || next.data_version !== state.props.data_version ||
          next.height !== state.props.height || next.row_key !== state.props.row_key || !sameColumns || !sameSelection ||
          next.remember_columns !== state.props.remember_columns || next.highlight?.chart !== state.props.highlight?.chart ||
          next.highlight?.column !== state.props.highlight?.column) {
        const nextQuery = sameColumns && (next.searchable ?? next.rows > SEARCH_THRESHOLD) ? searchInput.value.trim() : "";
        reset(next, sameColumns ? state.sort : next.block ? editSorts.get(sortKey(next)) : null, nextQuery);
      } else if (next.value?.selection?.rows) {
        selectedRows = new Set(next.value.selection.rows);
        selectionStatus.textContent = selectionCount(next);
        state.props = next;
        draw();
      }
    },
    destroy() {
      link?.close();
      clearTimeout(searchTimer);
      clearTimeout(filterTimer);
      clearTimeout(loadingTimer);
      observer.disconnect();
      for (const controller of state.loads.values()) controller.abort();
      state = null;
      toolbarRoving.detach();
      headRoving.detach();
    },
  };
}

/** Scripts size tables as `height=35 * (rows + 1)`: honor that instead of cutting the last rows. */
function fitRow({ rows, height }) {
  const available = Math.floor(height / (rows + 1));
  return available >= TIGHTEST_ROW ? Math.min(ROW, available) : ROW;
}

const cellClass = (column) => (
  column.col_type === "text" ? "cell" : (NUMERIC.test(column.type) || column.col_type === "number" ? "cell number" : "cell")
);

const fixSpaces = (text) => text.replace(/\u202f/g, "\u00a0");

function formatPrintf(value, fmt) {
  const m = fmt.match(/^(.*?)%([+#0 -]*)(\d*)(,?)(?:\.(\d+))?([diufFeEgG])(.*)$/);
  if (!m) return null;
  const [, pre, flags, widthStr, comma, decStr, spec, post] = m;
  const num = Number(value);
  const abs = value < 0 ? -value : value;
  let formatted;
  if (spec === "e" || spec === "E") {
    const p = decStr !== undefined ? Number(decStr) : 6;
    formatted = Math.abs(num).toExponential(p);
    if (spec === "E") formatted = formatted.toUpperCase();
  } else if (spec === "g" || spec === "G") {
    const p = decStr !== undefined ? Math.max(1, Number(decStr)) : 6;
    formatted = Number(Math.abs(num).toPrecision(p)).toString();
    if (spec === "G") formatted = formatted.toUpperCase();
  } else if (spec === "d" || spec === "i" || spec === "u") {
    const n = typeof abs === "bigint" ? abs : Math.trunc(abs);
    if (flags.includes("0") && widthStr) {
      formatted = String(n);
    } else {
      formatted = fixSpaces(n.toLocaleString(getLocale(), {
        maximumFractionDigits: 0,
        useGrouping: Boolean(comma) || flags.includes(","),
      }));
    }
  } else {
    const decimals = decStr !== undefined ? Number(decStr) : 2;
    formatted = fixSpaces(abs.toLocaleString(getLocale(), {
      minimumFractionDigits: decimals,
      maximumFractionDigits: decimals,
      useGrouping: Boolean(comma) || flags.includes(","),
    }));
  }
  const sign = value < 0 ? "-" : (flags.includes("+") ? "+" : "");
  const width = widthStr ? Number(widthStr) : 0;
  let body = `${sign}${formatted}`;
  if (width > body.length) {
    body = flags.includes("0")
      ? `${sign}${formatted.padStart(width - sign.length, "0")}`
      : body.padStart(width, " ");
  }
  return `${pre.replace(/%%/g, "%")}${body}${post.replace(/%%/g, "%")}`;
}

function formatDateDistance(d) {
  const diffSec = Math.round((d.getTime() - Date.now()) / 1000);
  const abs = Math.abs(diffSec);
  const locale = getLocale();
  const rtf = typeof Intl?.RelativeTimeFormat === "function"
    ? new Intl.RelativeTimeFormat(locale, { numeric: "auto" })
    : null;
  const units = [
    ["year", 31536000], ["month", 2592000], ["day", 86400], ["hour", 3600], ["minute", 60], ["second", 1],
  ];
  for (const [unit, size] of units) {
    if (abs >= size || unit === "second") {
      const val = Math.round(diffSec / size);
      return rtf ? rtf.format(val, unit) : (val < 0 ? `${Math.abs(val)} ${unit}s ago` : `in ${val} ${unit}s`);
    }
  }
  return d.toISOString();
}

function formatDate(raw, fmt) {
  const iso = String(raw);
  const d = new Date(iso.length === 10 ? `${iso}T00:00:00` : iso);
  if (Number.isNaN(d.getTime())) return iso;
  if (!fmt || fmt === "localized") return iso.replace("T", " ").replace(/ 00:00:00(\.0+)?$/, "");
  if (fmt === "distance") return formatDateDistance(d);
  const pad2 = (n) => String(n).padStart(2, "0");
  const locale = getLocale();
  const monthShort = new Intl.DateTimeFormat(locale, { month: "short" }).format(d);
  const monthLong = new Intl.DateTimeFormat(locale, { month: "long" }).format(d);
  const h24 = d.getHours();
  const h12 = h24 % 12 || 12;
  const ampm = h24 >= 12 ? "pm" : "am";
  return fmt.replace(/YYYY|YY|MMMM|MMM|MM|DD|HH|hh|mm|ss|A|a|\bD\b|\bh\b/g, (tok) => {
    switch (tok) {
      case "YYYY": return String(d.getFullYear());
      case "YY": return String(d.getFullYear()).slice(-2);
      case "MMMM": return monthLong;
      case "MMM": return monthShort;
      case "MM": return pad2(d.getMonth() + 1);
      case "DD": return pad2(d.getDate());
      case "D": return String(d.getDate());
      case "HH": return pad2(h24);
      case "hh": return pad2(h12);
      case "h": return String(h12);
      case "mm": return pad2(d.getMinutes());
      case "ss": return pad2(d.getSeconds());
      case "A": return ampm.toUpperCase();
      case "a": return ampm;
      default: return tok;
    }
  });
}

function formatNumber(num, fmt) {
  const locale = numberLocale();
  if (fmt === "percent") {
    const percent = num * (typeof num === "bigint" ? 100n : 100);
    return `${fixSpaces(percent.toLocaleString(locale, { maximumFractionDigits: 2 }))}\u00a0%`;
  }
  if (fmt === "plain") {
    return fixSpaces(num.toLocaleString(locale, { useGrouping: false, maximumFractionDigits: 4 }));
  }
  if (fmt === "compact") {
    return fixSpaces(new Intl.NumberFormat(locale, { notation: "compact", maximumFractionDigits: 2 }).format(num));
  }
  if (fmt === "dollar") {
    return fixSpaces(new Intl.NumberFormat(locale, { style: "currency", currency: "USD" }).format(num));
  }
  if (fmt === "euro") {
    return fixSpaces(new Intl.NumberFormat(locale, { style: "currency", currency: "EUR" }).format(num));
  }
  if (fmt && fmt.includes("%")) {
    const p = formatPrintf(num, fmt);
    if (p !== null) return p;
  }
  const isSmallInt = typeof num === "bigint"
    ? (num > -10000n && num < 10000n)
    : (Number.isInteger(num) && Math.abs(num) < 10000);
  if (isSmallInt && !document.documentElement?.dataset?.numbers) {
    return String(num);
  }
  return fixSpaces(num.toLocaleString(locale, { maximumFractionDigits: 4 }));
}

function show(value, column) {
  if (value === null || value === undefined) return "\u2014";
  if (column.col_type === "text") return String(value);
  const fmt = column.format;
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return "\u2014";
    return formatNumber(value, fmt);
  }
  // Rust serializes Int64/UInt64 as strings to preserve >2^53 precision; format via BigInt without precision loss.
  if (typeof value === "string" && NUMERIC.test(column.type) && /^-?\d+$/.test(value)) {
    return formatNumber(BigInt(value), fmt);
  }
  if (/^(timestamp|date)/.test(column.type) || column.col_type === "date" || column.col_type === "datetime") {
    return formatDate(value, fmt);
  }
  return String(value);
}

function renderCell(value, column) {
  const text = show(value, column);
  if (value == null) return text;
  const kind = column.col_type;
  if (kind === "link" || kind === "image") {
    const raw = String(value).trim();
    if (!raw) return text;
    let href;
    if (/^https?:\/\//i.test(raw)) {
      try {
        const url = new URL(raw);
        if (!["http:", "https:"].includes(url.protocol)) return text;
        href = url.href;
      } catch { return text; }
    } else if (kind === "link" && /^\/(?!\/)/.test(raw)) {
      href = raw;
    } else {
      return text;
    }
    if (kind === "image") return h("img", { loading: "lazy", src: href, height: 28, alt: colLabel(column) });
    return h("a", { href, target: "_blank", rel: "noopener noreferrer", onclick: (e) => e.stopPropagation() },
      column.display_text || text);
  }
  if (kind === "checkbox") return h("input", { type: "checkbox", checked: value === true, disabled: true, "aria-label": text });
  if (kind === "progress") {
    const low = column.min_value ?? 0, high = column.max_value ?? 100;
    if (Number.isFinite(Number(value)) && high > low) {
      const clamped = Math.min(high - low, Math.max(0, Number(value) - low));
      return h("progress", { value: clamped, max: high - low, "aria-label": text, title: text });
    }
  }
  if (["line_chart", "area_chart", "bar_chart"].includes(kind)) {
    let nums;
    try { nums = Array.isArray(value) ? value : JSON.parse(value); } catch { return text; }
    if (!Array.isArray(nums) || nums.length < 1 || nums.length > 500 || !nums.every(Number.isFinite)) return text;
    const lo = column.y_min ?? Math.min(...nums, 0), hi = column.y_max ?? Math.max(...nums, 0);
    const y = (v) => Math.min(24, Math.max(0, 24 - (v - lo) * 24 / (hi - lo || 1)));
    const svg = h("svg", { viewBox: "0 0 100 24", height: 24, width: 100, role: "img", "aria-label": text });
    if (kind === "bar_chart") {
      const step = 100 / nums.length;
      nums.forEach((v, i) => svg.append(h("rect", { x: i * step, y: Math.min(y(v), y(0)), width: step * 0.9,
        height: Math.abs(y(v) - y(0)), fill: "currentColor" })));
    } else {
      const line = nums.map((v, i) => `${i ? "L" : "M"}${100 * i / (nums.length - 1 || 1)},${y(v)}`).join("");
      if (kind === "area_chart") svg.append(h("path", { d: line + "L100,24L0,24Z", fill: "currentColor", opacity: 0.18 }));
      svg.append(h("path", { d: line, stroke: "currentColor", fill: "none" }));
    }
    return svg;
  }
  return text;
}

export { buildColumnFilterSpecs, cellClass, renderCell };
