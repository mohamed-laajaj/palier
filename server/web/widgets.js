// Controls. Each returns { node, update(props) } and calls ctx.send(value).
import { createFocusScope } from "./a11y.js";
import { french, h, inline, numberLocale } from "./dom.js";
import { stepped } from "./layout.js";

let serial = 0;

function field(props, control, id, extra = null) {
  const hidden = props.label_visibility && props.label_visibility !== "visible";
  const label = h("label", { for: id, class: hidden ? "hidden-label" : null }, ...inline(props.label));
  const help = props.help ? h("small", { class: "help" }, props.help) : null;
  return h("div", { class: "field" }, h("div", { class: "field-head" }, label, extra), control, help);
}

/** Send the first value at once, then at most one every 50 ms, and always the last. */
function throttled(send) {
  let resting = false;
  let waiting = null;
  let timer = null;
  function push(value) {
    if (resting) { waiting = { value }; return; }
    send(value);
    resting = true;
    timer = setTimeout(() => {
      timer = null;
      resting = false;
      const next = waiting;
      waiting = null;
      if (next) push(next.value);
    }, 50);
  }
  push.cancel = () => {
    clearTimeout(timer);
    timer = null;
    resting = false;
    waiting = null;
  };
  return push;
}

function selectbox(props, ctx) {
  const id = `c${++serial}`;
  const select = h("select", { id, onchange: () => ctx.send(select.value) });
  let options = null;
  const update = (next) => {
    const signature = JSON.stringify([next.options, next.value === null, next.placeholder]);
    if (signature !== options) {
      options = signature;
      const empty = next.value === null ? [h("option", { value: "", disabled: true },
        next.placeholder ?? (next.options.length ? (french() ? "Choisir une option" : "Choose an option")
          : (french() ? "Aucune option" : "No options")))] : [];
      select.replaceChildren(...empty, ...next.options.map((o) => h("option", { value: o }, o)));
    }
    select.value = next.value ?? "";
    select.disabled = next.disabled;
    select.setAttribute("aria-busy", String(Boolean(next.loading)));
  };
  update(props);
  return { node: field(props, h("div", { class: "select" }, select), id), update };
}

const MATERIAL_GLYPHS = {
  home: "🏠", search: "🔍", check: "✓", close: "×", add: "+", remove: "−",
  delete: "🗑", edit: "✎", download: "↓", upload: "↑", settings: "⚙",
  info: "ℹ", warning: "⚠", error: "✕", star: "★", favorite: "♥",
  thumb_up: "👍", thumb_down: "👎", refresh: "↻", arrow_forward: "→",
  arrow_back: "←", open_in_new: "↗", link: "🔗", filter_list: "⫶",
  visibility: "👁", lock: "🔒", person: "👤", mail: "✉", calendar_today: "📅",
};

function formatIcon(icon) {
  if (!icon) return "";
  const s = String(icon);
  const m = /^:material\/([a-z0-9_]+):$/i.exec(s);
  if (m) return MATERIAL_GLYPHS[m[1].toLowerCase()] ?? m[1].replace(/_/g, " ");
  return s;
}

function buttonClass(props) {
  const kind = props.type === "primary" ? "primary" : props.type === "tertiary" ? "tertiary" : "";
  return `button pal-btn ${kind} ${props.full_width ? "full-width" : ""}`.trim();
}

function multiselect(props, ctx) {
  const summary = h("summary");
  const list = h("div", { class: "choices", role: "group", "aria-label": props.label });
  const box = h("details", { class: "multi", "aria-label": props.label }, summary, list);
  let chosen = [];
  let scope = null;
  let renderedOptions = null;
  const syncLimit = () => {
    const full = props.max_selections != null && chosen.length >= props.max_selections;
    for (const label of list.children) {
      label.firstChild.disabled = props.disabled || (full && !label.firstChild.checked);
    }
  };
  const pick = (option, on) => {
    chosen = on ? [...chosen, option] : chosen.filter((o) => o !== option);
    summarize();
    syncLimit();
    ctx.send(chosen);
  };
  /** Each tag can be dropped with the pointer; the keyboard and screen readers use the list. */
  const summarize = () => {
    box.setAttribute("aria-label", props.label);
    summary.setAttribute("aria-label", `${props.label}: ${chosen.join(", ") || props.placeholder || (french() ? "aucune sélection" : "none")}`);
    const drop = (option) => (event) => {
      event.preventDefault(); // do not open the list
      if (props.disabled) return;
      pick(option, false);
      for (const label of list.children) if (label.textContent === option) label.firstChild.checked = false;
      syncLimit();
    };
    summary.replaceChildren(...(chosen.length
      ? chosen.map((o) => h("span", { class: "tag" }, o, h("i", { "aria-hidden": "true", onclick: drop(o) }, "×")))
      : [h("span", { class: "empty" }, props.placeholder ?? (french() ? "Choisir des options" : "Choose options"))]));
  };
  const update = (next) => {
    props = next;
    chosen = next.value;
    summary.setAttribute("aria-disabled", String(Boolean(next.disabled)));
    summary.setAttribute("aria-busy", String(Boolean(next.loading)));
    if (next.disabled) box.open = false;
    summarize();
    const sig = JSON.stringify(next.options);
    if (sig === renderedOptions) {
      const inputs = list.querySelectorAll("input");
      next.options.forEach((o, i) => {
        if (inputs[i]) {
          inputs[i].checked = chosen.includes(o);
          inputs[i].disabled = next.disabled;
        }
      });
      syncLimit();
      return;
    }
    renderedOptions = sig;
    const focused = [...list.querySelectorAll("input")].indexOf(document.activeElement);
    list.replaceChildren(...next.options.map((o) =>
      h("label", {}, h("input", {
        type: "checkbox", checked: chosen.includes(o), disabled: next.disabled,
        onchange: (event) => {
          // A label click in WebKit can leave focus on body. Keep Escape and
          // Tab inside the open menu, including across the server echo.
          const input = event.target;
          input.focus({ preventScroll: true });
          pick(o, input.checked);
        },
      }), o)));
    syncLimit();
    if (focused >= 0) list.querySelectorAll("input")[focused]?.focus();
  };
  summary.addEventListener("click", event => { if (props.disabled) event.preventDefault(); });
  box.addEventListener("keydown", event => {
    if (event.key !== "Escape" || !box.open) return;
    event.preventDefault();
    event.stopPropagation();
    box.open = false;
    summary.focus();
  });
  box.addEventListener("toggle", () => {
    if (box.open) {
      scope?.release();
      scope = createFocusScope(list, { triggerEl: summary, onEscape: () => { box.open = false; } });
    } else if (scope) {
      scope.release();
      scope = null;
    }
  });
  const onOutside = (event) => { if (!box.contains(event.target)) box.open = false; };
  document.addEventListener("pointerdown", onOutside);
  update(props);
  return {
    node: field(props, box, null),
    update,
    destroy() {
      scope?.release();
      scope = null;
      document.removeEventListener("pointerdown", onOutside);
    },
  };
}

function slider(props, ctx) {
  const id = `c${++serial}`;
  const send = throttled(ctx.send);
  const shown = h("output", { class: "slider-value" });
  let followingLink = false;
  const input = h("input", { type: "range", id, oninput: () => {
    followingLink = false;
    show();
    send(Number(input.value));
  } });
  const track = h("div", { class: "slider single" }, input);
  const node = field(props, track, id, shown);
  function show() {
    const value = Number(input.value);
    shown.textContent = value.toLocaleString(numberLocale(), {maximumFractionDigits: 20});
    const { min, max } = input;
    track.style.setProperty("--from", 0);
    track.style.setProperty("--to", max === min ? 0 : (value - min) / (max - min));
  }
  function cancelPending() {
    send.cancel();
    // History wins even with the pointer held. An older echo can still
    // precede the navigation response, so wait for actual input to resume.
    followingLink = true;
  }
  function update(next, discarded = false) {
    if (discarded) cancelPending();
    if (next.label !== props.label) node.querySelector("label").replaceChildren(...inline(next.label));
    props = next;
    Object.assign(input, { min: next.min, max: next.max, step: next.step, disabled: next.disabled });
    if (followingLink || document.activeElement !== input || !input.matches(":active")) input.value = next.value;
    show();
  }
  update(props);
  return { node, update, cancelPending, formatNumbers: show };
}

function textual(tag, type) {
  return (props, ctx) => {
    const id = `c${++serial}`;
    const isNumber = type === "number";
    const isTime = type === "time";
    const feedback = isNumber ? h("small", { id: id + "-error", class: "field-error", role: "alert", hidden: true }) : null;
    const read = () => (input.value === "" && (isNumber || type === "date" || isTime) ? null : isNumber ? Number(input.value) : input.value);
    const isAcceptable = () => {
      if (isNumber) {
        const n = input.valueAsNumber;
        let error = "";
        if (!Number.isFinite(n)) error = french() ? "Saisissez un nombre." : "Enter a number.";
        else if (props.min != null && n < props.min) error = `Minimum${french() ? " " : ""}: ${props.min}.`;
        else if (props.max != null && n > props.max) error = `Maximum${french() ? " " : ""}: ${props.max}.`;
        else if (props.integer && !Number.isSafeInteger(n)) error = french() ? "Saisissez un entier." : "Enter a whole number.";
        feedback.hidden = !error;
        feedback.textContent = error ? error + (french() ? " Résultats inchangés." : " Results unchanged.") : "";
        input.setAttribute("aria-invalid", String(Boolean(error)));
        return !error;
      }
      const v = input.validity;
      if (v) {
        // Off-step valid times/dates (e.g. 09:10 with step=900) must not be silently dropped.
        return !v.badInput && !v.rangeUnderflow && !v.rangeOverflow && !v.tooLong && !v.valueMissing && !v.customError;
      }
      return input.checkValidity();
    };
    let known = props.value ?? "";
    let composing = false;
    let destroyed = false;
    const commit = () => {
      if (destroyed || !input.isConnected || !isAcceptable() || String(input.value) === String(known)) return;
      known = input.value;
      ctx.send(read());
    };
    const input = h(tag, {
      id, type: tag === "input" ? (props.type === "password" ? "password" : type) : null, placeholder: props.placeholder,
      autocomplete: props.autocomplete,
      // Keep native HTML step="any" for numbers so typing off-step valid numbers (e.g. 12 on step=5)
      // never triggers browser stepMismatch; the -/+ stepper buttons use props.step via stepped().
      min: props.min, max: props.max, step: isNumber ? "any" : (isTime ? (props.step && props.step < 60 ? props.step : 60) : (props.step ?? null)),
      maxlength: props.max_chars,
      style: tag === "textarea" && props.height ? { height: `${props.height}px` } : null,
      "aria-describedby": feedback?.id,
      onchange: commit,
      oncompositionstart: () => { composing = true; },
      oncompositionend: () => { composing = false; },
      onblur: () => { if (isNumber) isAcceptable(); },
      oninput: event => {
        if (destroyed) return;
        if (feedback && !feedback.hidden) isAcceptable();
        // A form only updates its local draft. Firefox can skip change when
        // the same name is typed again after a programmatic reset on Enter.
        if (props.form && type === "text" && !event.isComposing) ctx.send(read());
      },
      onkeydown: (e) => {
        if (e.key === "Escape" && isNumber) { input.value = known; isAcceptable(); }
        if (e.key === "Enter" && (tag === "input" || e.metaKey || e.ctrlKey)) commit();
      },
    });
    let sent = []; // stepped values the server has not confirmed yet
    const update = (next, discarded = false) => {
      if (destroyed) return;
      props = next;
      if (discarded) sent = []; // those steps will never be confirmed
      for (const control of [input, ...steps]) control.disabled = next.disabled;
      if (tag === "textarea") input.style.height = next.height ? `${next.height}px` : "";
      const echo = sent.indexOf(String(next.value));
      const late = echo >= 0 && echo < sent.length - 1; // the answer to an earlier click: newer ones are on their way
      sent = late ? sent.slice(echo + 1) : [];
      if (late) return;
      const typing = input.isConnected && document.activeElement === input && (composing || String(input.value) !== String(known));
      known = next.value ?? "";
      if (!typing) {
        input.value = known;
        if (feedback && !feedback.hidden) isAcceptable();
      }
    };
    const step = (direction) => () => {
      if (destroyed || !input.isConnected) return;
      const before = input.value;
      input.value = stepped(Number(before || props.min || 0), direction, props);
      if (input.value === before || !isAcceptable()) return;
      // Sent as is: a value off the step grid (min 0, step 3, max 10) is still a valid one.
      known = input.value;
      sent = [...sent, known];
      ctx.send(read());
    };
    const steps = isNumber ? [["−", -1, french() ? "Diminuer" : "Decrease"], ["+", 1, french() ? "Augmenter" : "Increase"]].map(([sign, direction, verb]) =>
      h("button", { type: "button", "aria-label": `${verb} ${props.label}`, onclick: step(direction) }, sign)) : [];
    update(props);
    const node = field(props, isNumber ? h("div", { class: "stepper" }, input, ...steps) : input, id);
    if (feedback) node.append(feedback);
    return {
      node,
      update,
      destroy() {
        destroyed = true;
        sent = [];
        known = "";
        input.value = "";
      },
    };
  };
}

function toggle(kind) {
  return (props, ctx) => {
    const input = h("input", { type: "checkbox", role: kind === "toggle" ? "switch" : null, class: kind, onchange: () => ctx.send(input.checked) });
    const update = (next) => { input.checked = next.value; input.disabled = next.disabled; };
    update(props);
    return { node: h("label", { class: "check", title: props.help }, input, h("span", {}, ...inline(props.label))), update };
  };
}

function buttonParts(props) {
  return props.icon
    ? [h("span", { class: "btn-icon", "aria-hidden": "true" }, formatIcon(props.icon)), ...inline(props.label)]
    : inline(props.label);
}

function button(props, ctx) {
  const node = h("button", { type: props.submit ? "submit" : "button", class: buttonClass(props), title: props.help,
    onclick: () => { if (!props.disabled && !props.pending) ctx.send(true); } }, ...buttonParts(props));
  const error = props.command ? h("span", {role: "alert", id: `command-error-${++serial}`}) : null;
  const update = (next) => {
    props = next;
    node.className = buttonClass(next);
    // Keep keyboard focus while the user's own action is in flight.
    node.disabled = next.disabled && !next.pending;
    node.title = next.help || (next.disabled ? next.disabled_reason || "" : "");
    if (error) {
      node.setAttribute("aria-disabled", String(Boolean(next.pending || next.disabled)));
      node.setAttribute("aria-busy", String(Boolean(next.pending)));
      error.textContent = next.error || "";
      error.hidden = !next.error;
      if (next.error) node.setAttribute("aria-describedby", error.id);
      else node.removeAttribute("aria-describedby");
    }
    node.replaceChildren(...buttonParts(next));
  };
  update(props);
  return { node: error ? h("div", {class: "pal-command"}, node, error) : node, update };
}

function downloadButton(props, ctx) {
  let current = props;
  const node = h("button", {
    type: "button",
    class: buttonClass(props),
    title: props.help,
    onclick: () => {
      const a = document.createElement("a");
      // Resolve at click time, not when the Python element was mounted.
      const href = ctx.tableHref(current.table_id, current.format, {
        filename: current.filename,
        safe_formulas: current.safe_formulas,
        excel_types: current.excel_types,
      });
      if (!href) return;
      a.href = href;
      a.download = current.filename || "";
      document.body.append(a);
      a.click();
      a.remove();
    },
  }, ...buttonParts(props));
  const update = (next) => {
    current = next;
    node.className = buttonClass(next);
    node.disabled = next.disabled;
    node.replaceChildren(...buttonParts(next));
  };
  update(props);
  return { node, update };
}

function assetDownloadButton(props, ctx) {
  let current = props;
  const node = h("button", {
    type: "button",
    class: buttonClass(props),
    title: props.help,
    onclick: () => {
      const targetSid = ctx.sid();
      if (!targetSid || !current.ref) return;
      const a = document.createElement("a");
      a.href = `./asset/${targetSid}/${current.ref}`;
      a.download = current.filename || "";
      document.body.append(a);
      a.click();
      a.remove();
    },
  }, ...buttonParts(props));
  const update = (next) => {
    current = next;
    node.className = buttonClass(next);
    node.disabled = next.disabled;
    node.replaceChildren(...buttonParts(next));
  };
  update(props);
  return { node, update };
}


function dateRange(props, ctx) {
  const id = "c" + ++serial;
  const inputs = [0, 1].map(i => h("input", { id: i ? id + "-end" : id, type: "date",
    "aria-label": props.label + (i ? (french() ? " · Fin" : " · End") : (french() ? " · Début" : " · Start")),
    onchange() {
      const pair = inputs.map(el => el.value);
      const invalid = !pair[0] || !pair[1] || pair[1] < pair[0];
      inputs[1].setCustomValidity(invalid ? (french() ? "Plage invalide" : "Invalid range") : "");
      if (inputs.every(el => el.reportValidity())) ctx.send(pair);
    },
  }));
  function update(p) {
    inputs.forEach((el, i) => {
      el.setCustomValidity("");
      Object.assign(el, { min: p.min || "", max: p.max || "", value: p.value[i], disabled: p.disabled });
    });
  }
  update(props);
  return { node: field(props, h("div", { class: "row-flex" }, ...inputs), id), update };
}

function upload(props, ctx) {
  const id = "c" + ++serial;
  const note = h("small", { role: "status" });
  let active;
  let destroyed = false;
  const input = h("input", { id, type: "file", disabled: props.disabled, async onchange() {
    const file = input.files[0];
    if (!file) return;
    // The native input reflects a candidate, not the server's committed file.
    // Clear it before every exit (including local rejection and a stale receipt).
    input.value = "";
    const targetSid = ctx.sid();
    if (destroyed || !input.isConnected || !targetSid) return;
    const failure = message => {
      note.textContent = props.name
        ? message + (french() ? " Fichier actif : " : " Active file: ") + props.name
        : message;
    };
    if (file.size > props.max_bytes) {
      failure(french() ? "Fichier trop volumineux." : "File too large.");
      return;
    }
    const controller = active = new AbortController();
    note.textContent = props.name || "";
    const params = new URLSearchParams({ name: file.name, mime: file.type, control: ctx.id, token: props.token });
    input.disabled = true;
    try {
      const response = await fetch("./upload/" + targetSid + "?" + params, { method: "POST", body: file, signal: controller.signal });
      if (!response.ok) throw new Error("HTTP " + response.status);
      const receipt = await response.json();
      if (!controller.signal.aborted && ctx.send(receipt.id) === false) throw new Error("Retry");
    } catch (e) {
      if (!controller.signal.aborted) failure((french() ? "Échec de l’envoi : " : "Upload failed: ") + e.message);
    } finally { input.disabled = props.disabled; input.value = ""; }
  }});
  function update(next) { props = next; note.textContent = props.name || ""; input.disabled = props.disabled; }
  update(props);
  return { node: field(props, input, id, note), update, destroy() { destroyed = true; input.value = ""; active?.abort(); } };
}

export const widgets = {
  upload, date_range: dateRange, date_input: textual("input", "date"), text_area: textual("textarea", "text"),
  selectbox, multiselect, slider, button, toggle: toggle("toggle"),
  text_input: textual("input", "text"),
  number_input: textual("input", "number"),
  table_download: downloadButton,
  download_button: assetDownloadButton,
};
