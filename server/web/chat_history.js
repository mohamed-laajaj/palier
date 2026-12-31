// The directory contains only bounded metadata, never another thread's turns.
// All management actions use the same one-shot view admission as chat sends.
import { french, h } from "./dom.js";
import { icon } from "./chat_input.js";

const tr = (fr, en) => french() ? fr : en;
const fork = () => icon("M6 4v16m0-5c0-6 12 0 12-10m-4 3 4-4 4 4");
const quiet = (label, onclick, symbol) => h("button",
  {type:"button", class:"chat-quiet", onclick}, symbol || null, label);

export function historyPanel(props, ctx) {
  // A fatal archive has no session left to accept even a navigation intent.
  if (props.read_only) return null;
  let directory = props.history;
  const notice = h("small", {class:"chat-history-notice", role:"alert"});
  function request(action, fields = {}) {
    const sent = ctx.captureIntent()?.({conversation:props.conversation, action, ...fields});
    notice.textContent = sent ? "" : tr("Vue en cours de mise à jour. Action non envoyée.",
                                        "View updating. Action not sent.");
    return sent;
  }

  const name = tr("Conversations", "Conversations");
  const create = quiet(tr("Nouvelle conversation", "New conversation"), () => request("new"),
    icon("M5 12h14M12 5v14"));
  const nav = h("nav", {class:"chat-library", "aria-label":name});
  const toggle = quiet(name, () => {
    const open = nav.toggleAttribute("data-open");
    toggle.setAttribute("aria-expanded", String(open));
  }, icon("M4 5h16M4 12h16M4 19h16"));
  toggle.setAttribute("aria-expanded", "false");
  const searchLabel = tr("Rechercher", "Search");
  const query = h("input", {type:"search", maxlength:128, value:directory.query,
    "aria-label":searchLabel, placeholder:searchLabel,
    oninput: () => { if (!query.value && directory.query) request("search", {query:""}); }});
  const search = h("form", {class:"chat-search", role:"search", onsubmit: e => {
    e.preventDefault();
    request("search", {query:query.value.trim()});
  }}, query, h("button", {type:"submit", class:"chat-quiet", "aria-label":searchLabel},
    icon("M16.5 16.5 21 21M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0")));
  const list = h("div", {class:"chat-threads"});
  const pages = h("div", {class:"chat-pages"});
  nav.append(search, list, pages);

  const heading = h("h3");
  const tools = h("div", {class:"chat-thread-tools"});
  const title = h("input", {type:"text", required:true, maxlength:128,
    "aria-label":tr("Titre de la conversation", "Conversation title"),
    onkeydown:e => { if (e.key === "Escape") rename.hidden = true; }});
  const rename = h("form", {class:"chat-rename", hidden:true, onsubmit:e => {
    e.preventDefault();
    const text = title.value.trim();
    if (text && request("rename", {thread:directory.thread, title:text})) rename.hidden = true;
  }}, title, h("button", {class:"pal-btn", type:"submit"}, tr("Enregistrer", "Save")),
    quiet(tr("Annuler", "Cancel"), () => { rename.hidden = true; }));
  const open = thread => request("open", {thread});

  function update(next) {
    directory = next;
    const {thread, parent, items, page, more, offset, older} = next;
    const blank = tr("Nouvelle conversation", "New conversation");
    heading.textContent = next.title || tr("Commencer un échange", "Start a conversation");
    list.replaceChildren(...items.map(item => h("button", {type:"button", class:"chat-thread-link",
      "aria-current":item.id === thread ? "true" : null, onclick:() => open(item.id)},
      item.parent ? fork() : null, h("span", {}, item.title || blank))));
    if (!items.length) list.append(h("small", {class:"muted"}, next.query
      ? tr("Aucun résultat", "No matches") : tr("Aucune conversation enregistrée", "No saved conversations")));
    pages.replaceChildren();
    if (page) pages.append(quiet(tr("Précédentes", "Previous"),
      () => request("search", {query:next.query, page:page - 1})));
    if (more) pages.append(quiet(tr("Suivantes", "Next"),
      () => request("search", {query:next.query, page:page + 1})));
    tools.replaceChildren();
    if (parent) tools.append(quiet(tr("Fil d’origine", "Parent thread"), () => open(parent), fork()));
    if (older) tools.append(quiet(tr("Plus anciens", "Older turns"), () => request("older")));
    if (offset) tools.append(quiet(tr("Plus récents", "Newer turns"), () => request("newer")));
    if (thread) tools.append(quiet(tr("Renommer", "Rename"), () => {
      title.value = next.title;
      rename.hidden = false;
      title.focus();
      title.select();
    }), quiet(tr("Supprimer", "Delete"), () => {
      if (confirm(tr("Supprimer ce fil ? Les actions déjà lancées ne seront pas annulées.",
                     "Delete this thread? Actions already started will not be undone.")))
        request("delete", {thread});
    }));
    if (next.conflict) notice.textContent = tr("Enregistrement impossible. Rouvrez le fil avant de poursuivre.",
                                              "Could not save. Reopen this thread to continue.");
  }

  update(directory);
  return {
    heading, update,
    branch: turn => quiet(tr("Brancher", "Branch"), () =>
      request("branch", {thread:directory.thread, run:turn.run}), fork()),
    wrap: (title, [head, ...rest]) => [
      h("div", {class:"chat-library-head"}, h("h3", {}, title), toggle, create),
      notice,
      h("div", {class:"chat-workspace"}, nav,
        h("div", {class:"chat-thread"}, head, tools, rename, ...rest)),
    ],
  };
}
