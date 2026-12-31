// Decisions of the interface, without any DOM, so that they can be tested alone.

/** Controls that read well side by side in one row. */
const COMPACT = new Set([
  "selectbox", "multiselect", "slider", "number_input", "text_input",
  "toggle",
]);
const QUIET = new Set(["title"]);
const MAX_IN_BAR = 4;

/**
 * "bar": a few filters, laid out in a row above the page. "side": anything richer, in a side panel.
 * Once the page has settled, a control that appears or goes away must not move the whole page:
 * the count is then ignored, and "side" never goes back to "bar".
 */
export function sidebarMode(kinds, previous = "bar", settled = false) {
  if (previous === "side") return "side";
  const controls = kinds.filter((kind) => COMPACT.has(kind)).length;
  const simple = kinds.every((kind) => COMPACT.has(kind) || QUIET.has(kind));
  return simple && (settled || controls <= MAX_IN_BAR) ? "bar" : "side";
}

/** The next value of a number field, within its bounds and without 0.30000000000000004. */
export function stepped(value, direction, { step, min, max }) {
  const moved = value + direction * (Number(step) || 1);
  const clean = Number.isInteger(moved) ? moved : Number(moved.toPrecision(12));
  return Math.min(max ?? Infinity, Math.max(min ?? -Infinity, clean));
}

/** What the dates of an axis stand for: whole months, whole days, or moments. */
export function dateGrain(dates) {
  if (!dates.every((x) => x === null || !/T(?!00:00:00)/.test(x))) return "moment";
  return dates.length > 1 && dates.every((x) => x !== null && x.slice(8, 10) === "01") ? "month" : "day";
}
