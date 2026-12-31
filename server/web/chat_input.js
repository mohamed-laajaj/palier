import { french, h } from "./dom.js";

const tr = (a, b) => french() ? a : b;
const bytes = value => new TextEncoder().encode(value).length;

export function icon(path) {
  return h("svg", {width: 17, height: 17, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor",
    "stroke-width": 1.8, "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true"},
    h("path", {d: path}));
}

// File objects stay in the local draft until the server echoes this exact
// intent. A rejected view, a disconnect or a different tab cannot consume it.
export function composer(props, ctx, stopRun) {
  const {conversation, max_files: maxFiles, max_bytes: limit} = props;
  let files = [], active, progress, pending, submitted, transfer;
  const draft = h("textarea", {rows: 1, "aria-label": tr("Question", "Message"),
    placeholder: props.placeholder || tr("Posez une question…", "Ask a question…"),
    oninput: () => { error(""); resize(); controls(); },
    onkeydown: e => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing && !e.repeat) {
        e.preventDefault();
        submit();
      }
    },
  });
  const picker = h("input", {type: "file", multiple: true, hidden: true, onchange() {
    const next = [...files, ...picker.files];
    picker.value = "";
    if (next.length > maxFiles || next.reduce((n, file) => n + file.size, 0) > limit) {
      error(tr(`Maximum : ${maxFiles} fichiers, ${limit.toLocaleString("fr-FR")} octets au total.`,
               `Limit: ${maxFiles} files, ${limit.toLocaleString("en")} bytes in total.`));
      return;
    }
    error("");
    files = next;
    renderFiles();
    controls();
    draft.focus();
  }});
  const attachLabel = tr("Joindre des fichiers", "Attach files");
  const attach = h("button", {type: "button", class: "chat-quiet chat-attach", "aria-label": attachLabel,
    title: attachLabel, onclick: () => picker.click()}, icon("M20 11 11 20a6 6 0 0 1-8-8l9-9a4 4 0 0 1 6 6l-9 9a2 2 0 0 1-3-3l9-9"));
  const fileList = h("div", {class: "chat-files"});
  function renderFiles() {
    fileList.replaceChildren(...files.map((file, i) => h("button", {
      type: "button", class: "chat-file", "aria-label": tr("Retirer ", "Remove ") + file.name,
      title: file.name, onclick() {
        files = files.filter((_, n) => n !== i);
        error(""); renderFiles(); controls(); draft.focus();
      },
    }, h("span", {}, file.name), icon("M7 7l10 10M17 7 7 17"))));
  }
  const alert = h("div", {role: "alert", class: "field-error"});
  function error(message) { alert.textContent = message; }
  const send = h("button", {type: "submit", class: "pal-btn primary chat-send"},
    tr("Envoyer", "Send"), icon("M4 12h16M13 5l7 7-7 7"));
  const stop = h("button", {type: "button", class: "pal-btn chat-send", onclick: () => {
    transfer?.abort();
    if (active) stopRun(active);
    draft.focus();
  }}, icon("M6 6h12v12H6z"), tr("Arrêter", "Stop"));
  const note = h("span", {role: "status", class: "chat-note"});
  const prompts = h("div", {class: "chat-suggestions"}, ...(props.suggestions || []).map(text =>
    h("button", {type: "button", class: "chat-suggest", onclick: () => {
      if (draft.value.trim()) return;
      draft.value = text;
      resize();
      submit();
    }}, text, icon("M6 18 18 6M7 6h11v11"))));
  const form = h("form", {class: "chat-compose", onsubmit: e => { e.preventDefault(); submit(); }},
    maxFiles ? [picker, fileList] : null, draft,
    h("div", {class: "chat-actions"}, maxFiles ? attach : null, note, send, stop));
  const node = h("div", {class: "chat-composer"}, prompts, form, alert);

  function resize() {
    draft.style.height = "auto";
    draft.style.height = draft.scrollHeight + "px";
  }
  function controls() {
    const locked = Boolean(transfer || pending);
    const unavailable = locked || props.disabled || Boolean(active);
    send.disabled = Boolean(unavailable || !draft.value.trim());
    stop.hidden = !(active || transfer);
    send.hidden = !stop.hidden;
    attach.disabled = locked || files.length >= maxFiles;
    for (const choice of fileList.children) choice.disabled = locked;
    prompts.hidden = !props.suggestions?.length || Boolean(draft.value.trim() || files.length || active || pending);
    for (const prompt of prompts.children) prompt.disabled = Boolean(unavailable);
    note.textContent = transfer ? tr("Envoi des fichiers…", "Uploading files…")
      : pending ? tr("Envoi…", "Sending…")
      : active ? progress || tr("Réponse en cours…", "Responding…")
      : props.context === "loading" ? tr("Chargement du contexte…", "Loading context…")
      : props.context === "oversized" ? tr("Le contexte dépasse 8 Kio. Réduisez la sélection.",
                                            "Context exceeds 8 KiB. Reduce the selection.")
      : props.context === "unsupported" ? tr("Valeur incompatible dans le contexte du chat. Vérifiez capture=.",
                                              "Unsupported chat context value. Check capture=.")
      : props.disabled ? tr("Contexte indisponible. Vérifiez les données.", "Context unavailable. Check the data.")
      : "";
  }

  const changed = () => error(tr("La vue a changé. Vérifiez votre message avant de le renvoyer.",
                                  "The view changed. Check your message before sending again."));
  async function submit() {
    const text = draft.value.trim();
    if (active || pending || transfer || props.disabled || !text) return;
    if (bytes(text) > 8192) {
      error(tr("Question trop longue (8 Kio maximum).", "Message too long (8 KiB maximum)."));
      return;
    }
    const dispatch = ctx.captureIntent();
    if (!dispatch) return changed();
    error("");
    const original = draft.value, attached = files, receipts = [];
    draft.focus({preventScroll: true});
    const controller = new AbortController();
    if (attached.length) transfer = controller;
    controls();
    try {
      for (const file of attached) {
        const params = new URLSearchParams({control: ctx.id, token: conversation, name: file.name, mime: file.type});
        const response = await fetch("./upload/" + ctx.sid() + "?" + params,
          {method: "POST", body: file, signal: controller.signal});
        if (!response.ok) throw new Error("upload");
        receipts.push((await response.json()).id);
      }
      if (controller.signal.aborted) return;
      const intent = dispatch({conversation, action: "send", text, files: receipts});
      if (!intent) return changed();
      pending = intent;
      submitted = {intent, original, attached};
    } catch {
      if (!controller.signal.aborted) error(tr("Envoi impossible. Votre brouillon est conservé.",
                                               "Could not send. Your draft has been kept."));
    } finally {
      transfer = null;
      controls();
    }
  }

  controls();
  return {
    node,
    update(next) { props = next; controls(); },
    running(run, message) { active = run; progress = message; controls(); },
    accept(turn) {
      if (pending === turn.intent) pending = null;
      if (!submitted || submitted.intent !== turn.intent) return;
      if (draft.value === submitted.original) { draft.value = ""; resize(); }
      if (files === submitted.attached) { files = []; renderFiles(); }
      submitted = pending = null;
      error("");
      controls();
    },
    request(action, run) {
      if (transfer || pending) return;
      const intent = ctx.captureIntent()?.({conversation, action, run});
      if (!intent) return changed();
      pending = intent;
      controls();
    },
    disconnect() {
      if (pending) error(tr("Envoi non confirmé. Vérifiez la conversation avant de réessayer.",
                            "Send not confirmed. Check the conversation before retrying."));
      else if (transfer) error(tr("Transfert interrompu. Votre brouillon est conservé.",
                                  "Transfer interrupted. Your draft has been kept."));
      transfer?.abort();
      pending = null;
      controls();
    },
    destroy() { transfer?.abort(); },
  };
}
