// Chat text is data, never application HTML. Stream into a text node; seal
// each line once, including inside an unclosed fence. No network-capable images.
import { colAlign, french, h, inline, isTableSep, splitTableRow } from "./dom.js";

const marks = line => line.length > 4096 ? [line] : inline(line, false);
const cells = (tag, row, align) => h("tr", {}, ...align.map((side, i) =>
  h(tag, {style: {textAlign: side || "left"}}, ...marks(row[i] ?? ""))));

export class Reply {
  constructor() {
    this.node = h("div", {class: "markdown pal-chat-answer"});
    this.lines = 0;
  }

  append(text) {
    // Limit generated markup, not delivered text, for pathological output.
    if (this.plain) return this.plain.appendData(text);
    let pos = 0;
    while (pos < text.length) {
      if (this.lines >= 2048) {
        this.plain = document.createTextNode(text.slice(pos));
        this.node.append(h("p", {class: "text"}, this.plain));
        return;
      }
      const end = text.indexOf("\n", pos);
      const chunk = text.slice(pos, end < 0 ? text.length : end);
      if (chunk || this.code) {
        if (!this.raw) {
          this.raw = document.createTextNode("");
          if (this.code) this.code.append(this.raw);
          else {
            this.line = h("p", {}, this.raw);
            this.node.append(this.line);
          }
        }
        this.raw.appendData(chunk);
      }
      if (end < 0) break;
      this.seal(true);
      pos = end + 1;
    }
  }

  seal(newline = false) {
    const raw = this.raw, line = this.line;
    this.raw = this.line = null;
    this.lines++;
    const value = raw?.data.replace(/\r$/, "") || "";
    if (this.code) {
      if (/^\s*```\s*$/.test(value)) {
        raw.remove();
        this.code = null;
      } else if (newline) raw.appendData("\n");
      return;
    }
    const header = this.header;
    this.header = null;
    if (!value.trim()) {
      line?.remove();
      this.list = this.table = this.quote = null;
      return;
    }
    // A delimiter following a header is the sole one-line lookbehind.
    if (header && value.length < 4096 && isTableSep(value) && splitTableRow(value).length === header.cells.length) {
      this.align = splitTableRow(value).map(colAlign);
      this.table = h("tbody");
      header.line.replaceWith(h("div", {class: "pal-chat-table"}, h("table", {class: "md-table"},
        h("thead", {}, cells("th", header.cells, this.align)), this.table)));
      line.remove();
      return;
    }
    if (this.table && value.includes("|") && value.length <= 4096) {
      this.table.append(cells("td", splitTableRow(value), this.align));
      line.remove();
      return;
    }
    this.table = null;
    if (value.startsWith(">")) {
      this.list = null;
      if (!this.quote) {
        this.quote = h("blockquote");
        line.replaceWith(this.quote);
      } else {
        line.remove();
        this.quote.append("\n");
      }
      this.quote.append(...marks(value.replace(/^>\s?/, "")));
      return;
    }
    this.quote = null;
    const item = /^\s*([-*]|\d+\.)\s+(.+)$/.exec(value);
    if (item) {
      const tag = item[1].endsWith(".") ? "ol" : "ul";
      if (this.list?.localName !== tag) {
        const start = tag === "ol" ? item[1].slice(0, -1) : null;
        this.list = h(tag, start && start !== "1" ? {start} : {});
        line.replaceWith(this.list);
      } else line.remove();
      this.list.append(h("li", {}, ...marks(item[2])));
      return;
    }
    this.list = null;
    const heading = /^(#{1,6})\s+(.+)$/.exec(value);
    if (value.startsWith("```")) {
      this.code = h("code");
      line.replaceWith(h("pre", {}, this.code));
    } else if (heading) {
      line.replaceWith(h("h" + Math.min(6, heading[1].length + 2), {}, ...marks(heading[2])));
    } else if (/^(-{3,}|\*{3,})$/.test(value.trim())) {
      line.replaceWith(h("hr"));
    } else {
      if (value.includes("|") && value.length <= 4096) {
        const cells = splitTableRow(value);
        if (cells.length <= 32) this.header = {line, cells};
      }
      if (value.length <= 4096 && /[`*_~[:$]/.test(value)) line.replaceChildren(...marks(value));
    }
  }
}

export const expired = part => h("div", {class: "chat-frozen"},
  h("strong", {}, french() ? "Analyse figée" : "Frozen analysis"),
  h("p", {}, part.summary || (french() ? "Ce bloc n’est plus interactif." : "This block is no longer interactive.")));

// Labels and details are plain text, not Markdown, even in a saved transcript.
function citation({label, detail, url}) {
  let name = label;
  if (typeof url === "string" && url.length <= 2048 && /^https?:\/\/[^/\\?#\s]/i.test(url)
      && !/[\\\s\x00-\x1f\x7f]/.test(url)) {
    try {
      const link = new URL(url);
      if (link.hostname && !link.username && !link.password) {
        name = h("a", {href: link.href, rel: "noopener noreferrer", target: "_blank"}, label);
      }
    } catch { /* An invalid URL leaves the attribution intact. */ }
  }
  return h("li", {}, name, detail ? h("small", {}, detail) : null);
}

export function sources(items) {
  return h("footer", {class: "chat-sources"}, h("strong", {}, items.length === 1 ? "Source" : "Sources"),
    h("ol", {}, ...items.map(citation)));
}
export const outcome = status => ({
  interrupted: french() ? "Réponse interrompue" : "Response stopped",
  failed: french() ? "Échec de la réponse" : "Response failed",
  incomplete: french() ? "Réponse incomplète" : "Incomplete response",
  refused: french() ? "Réponse refusée" : "Response refused",
  running: french() ? "Réponse en cours" : "Responding",
})[status] || "";

// Shared by the live card and the offline transcript. Never put the proposal
// ID in the DOM. Only the live conversation attaches decision controls.
export function proposalCard({label, title, detail, tone, status}) {
  const fr = french();
  const badge = {
    proposed: fr ? "À confirmer" : "Awaiting decision",
    running: fr ? "En cours" : "In progress",
    done: fr ? "Appliquée" : "Applied",
    rejected: fr ? "Refusée" : "Declined",
    expired: fr ? "Expirée" : "Expired",
    failed: fr ? "Échec" : "Failed",
    unknown: fr ? "Issue indéterminée" : "Outcome unknown",
  }[status];
  const message = {
    failed: fr ? "La commande a échoué. Aucune nouvelle tentative n’a été lancée."
               : "The command failed. No retry was started.",
    unknown: fr ? "L’action a peut-être déjà eu lieu. Vérifiez le résultat avant toute nouvelle opération."
                : "This action may have taken effect. Verify the result before taking any further action.",
  }[status];
  const fields = Array.isArray(detail)
    ? h("dl", {}, ...detail.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]))
    : h("p", {}, detail);
  return h("section", {class: "chat-action", "data-status": status, "data-tone": tone, "aria-label": label},
    h("div", {class: "chat-action-head"}, h("strong", {}, title || label),
      h("span", {role: "status"}, badge)),
    title && title !== label ? h("p", {}, label) : null,
    detail?.length ? fields : null,
    message ? h("p", {role: "alert"}, message) : null);
}

// Build a fresh, inert document. Never serialize the running application,
// interactive blocks, file contents, capture, or model/transport identifiers.
export function transcriptHTML(title, turns) {
  const page = h("main", {}, h("h1", {}, title));
  for (const turn of turns) {
    page.append(h("h2", {}, turn.question));
    if (turn.files?.length) page.append(h("small", {}, turn.files.join(" · ")));
    for (const part of turn.parts) {
      if (part.proposal_id) page.append(proposalCard(part));
      else if (part.text == null) page.append(expired(part));
      else {
        const reply = new Reply();
        reply.append(part.text);
        reply.seal();
        page.append(reply.node);
      }
    }
    if (outcome(turn.status)) page.append(h("small", {}, outcome(turn.status)));
    if (turn.sources?.length) page.append(sources(turn.sources));
  }
  return `<!doctype html><html lang="${french() ? "fr" : "en"}"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<meta name="viewport" content="width=device-width, initial-scale=1">${h("title", {}, title).outerHTML}
<style>body{font:16px/1.6 system-ui;color:#151e30;margin:3rem auto;padding:0 6%;max-width:72ch;overflow-wrap:anywhere}
h1{font-size:1.55rem}h2{font-size:1.15rem;border-top:1px solid #dfe4ec;padding-top:1.4rem;margin-top:2rem}
small{color:#58657a}pre,blockquote{white-space:pre-wrap;background:#f4f7fb;padding:1rem}
.chat-frozen{background:#f4f7fb;border-left:3px solid #8092aa;padding:.7rem 1rem}
.chat-action{border:1px solid #cdd6df;padding:1rem;margin:1rem 0;break-inside:avoid}
.chat-action-head{display:flex;flex-wrap:wrap;gap:.5rem;justify-content:space-between}
.chat-action [role=status]{font-size:.9em;font-weight:600}.chat-action p,.chat-action dl{margin:.5rem 0 0}
.chat-action[data-tone=danger]{border-left:3px solid #a64440}.chat-action [role=alert]{color:#923731}
.chat-action dl{display:grid;grid-template-columns:1fr 2fr;gap:.3rem}.chat-action dd{margin:0}
.chat-frozen p,footer ol{margin:.25rem 0}footer{margin-top:1rem;font-size:.9em}footer small{display:block}
table{border-collapse:collapse}th,td{border-bottom:1px solid #dfe4ec;padding:.4rem;text-align:left}</style>
<body>${page.outerHTML}</body></html>`;
}

export function saveTranscript(title, turns) {
  const url = URL.createObjectURL(new Blob([transcriptHTML(title, turns)], {type: "text/html;charset=utf-8"}));
  h("a", {download: "conversation.html", href: url}).click();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
}
