// The transcript follows its own cursor. Only explicit user intentions
// and interactive block mounts participate in a dashboard transaction.
import { french, h } from "./dom.js";
import { composer, icon } from "./chat_input.js";
import { historyPanel } from "./chat_history.js";
import { expired, outcome, proposalCard, Reply, saveTranscript, sources } from "./chat_text.js";

// The same label is in the service journal, never the reason itself.
const quote = reference => `${french() ? "Référence :" : "Reference:"} ${reference}`;

export class Conversations {
  constructor(control) {
    this.control = control;
    this.logs = new Map();
    this.views = new Map();
    this.waiting = false;
  }

  disconnect() {
    for (const view of this.views.values()) view.disconnect();
  }

  receive(event) {
    const {op, conversation, run, seq} = event;
    if (!op?.startsWith("chat_")) return false;
    if (op === "chat_snapshot") {
      this.logs = new Map(Object.entries(event.chats));
      this.waiting = false;
      for (const [id, view] of this.views) view.draw(this.logs.get(id));
      return true;
    }
    if (op === "chat_clear") {
      this.logs.delete(conversation);
      this.views.get(conversation)?.draw();
      return true;
    }
    if (this.waiting) return true;
    const log = this.logs.get(conversation) ?? {seq: 0, turns: []};
    if (seq <= log.seq) return true;
    if (seq !== log.seq + 1) {
      this.waiting = true;
      this.control({op: "chat_resync"});
      return true;
    }
    const last = log.turns.at(-1), view = this.views.get(conversation);
    if (op === "chat_restore") {
      log.turns.push(event.record);
      this.logs.set(conversation, log);
      view?.replay(event.record);
    } else if (op === "chat_start") {
      const removed = last?.turn === event.turn ? log.turns.pop()
        : log.turns.length === 16 ? log.turns.shift() : null;
      if (removed) view?.drop(removed);
      const turn = {turn: event.turn, question: event.question, intent: event.intent,
        files: event.files || [], run, status: "running", parts: []};
      log.turns.push(turn);
      this.logs.set(conversation, log);
      view?.start(turn);
    } else if (op === "chat_freeze") {
      const part = log.turns.find(t => t.run === run)?.parts.find(p => p.block === event.block);
      if (part) {
        part.frozen = true;
        view?.freeze(part);
      }
    } else if (op === "chat_decision") {
      // Commands outlive their response. Never redirect a late receipt to
      // the last question, or redraw other cards, tables and text.
      const turn = log.turns.find(t => t.run === run);
      const part = turn?.parts.find(p => p.proposal_id === event.proposal_id);
      if (part) {
        part.status = event.status;
        part.reference = event.reference;
        view?.proposal(turn, part);
      }
    } else if (last?.run !== run || last.status !== "running") {
      return true;
    } else if (op === "chat_proposal") {
      const {proposal_id, label, title, detail, tone, status} = event;
      const part = {proposal_id, label, title, detail, tone, status};
      last.parts.push(part);
      view?.proposal(last, part);
    } else if (op === "chat_status") {
      last.progress = event.message;
      view?.progress(run, last.progress);
    } else if (op === "chat_source") {
      const {label, detail, url} = event;
      (last.sources ??= []).push({label, detail, url});
      view?.cite(last.sources);
    } else if (op === "chat_delta") {
      const tail = last.parts.at(-1);
      if (tail?.text != null) tail.text += event.text;
      else last.parts.push({text: event.text});
      view?.append(event.text);
    } else if (op === "chat_block_reserve") {
      const part = {block: event.block, after_seq: seq, summary: event.summary};
      last.parts.push(part);
      view?.reserve(part);
    } else if (op === "chat_end") {
      last.status = event.status;
      last.reference = event.reference;
      delete last.progress;
      view?.finish(last);
    } else return true;
    log.seq = seq;
    return true;
  }

  mount(props, ctx) {
    const {conversation} = props;
    const title = props.title || (french() ? "Conversation" : "Chat");
    const slots = new Map(), turns = new Map(), cards = new Map();
    const log = () => this.logs.get(conversation);
    const input = composer(props, ctx, run => this.control({op: "chat_stop", conversation, run}));
    let current, tail, footer, following = true, frame = null;
    const body = h("div", {class: "chat-log", role: "region", "aria-label": title, tabindex: "0",
      style: {"--chat-height": (props.height || 440) + "px"},
      onscroll: () => { following = body.scrollHeight - body.scrollTop - body.clientHeight < 28; }});
    const save = h("button", {type: "button", class: "chat-quiet", onclick: () =>
      saveTranscript(props.history?.title || title, log()?.turns ?? [])}, icon("M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5"),
      french() ? "Exporter" : "Export");
    const reset = h("button", {type: "button", class: "chat-quiet", onclick: () => {
      if (confirm(french() ? "Effacer cette conversation ?" : "Clear this conversation?"))
        input.request("clear");
    }}, french() ? "Effacer" : "Clear");
    const retry = h("button", {type: "button", class: "chat-quiet", onclick: () => {
      const last = log()?.turns.at(-1);
      if (last) input.request("regenerate", last.run);
    }}, icon("M3 11a9 9 0 1 1 2.4 7M3 4v7h7"), french() ? "Régénérer" : "Regenerate");
    const archive = props.history ? historyPanel(props, ctx) : null;
    const head = h("div", {class: "chat-head"}, archive?.heading || h("h3", {}, props.history?.title || title), save,
      props.read_only || archive ? null : reset);
    const contents = [head, body, props.read_only ? [] : [retry, input.node]].flat();
    const node = h("section", {class: "pal-chat"}, archive ? archive.wrap(title, contents) : contents);
    input.node.hidden = Boolean(props.history?.offset || props.history?.conflict);

    function follow() {
      if (frame !== null || !following) return;
      frame = requestAnimationFrame(() => {
        frame = null;
        if (following) body.scrollTop = body.scrollHeight;
      });
    }
    function controls(active, message) {
      save.hidden = reset.hidden = !turns.size;
      retry.hidden = !turns.size || Boolean(active || props.history?.conflict || log()?.turns.at(-1)?.historical);
      input.running(active, message);
    }

    // A view transaction can arrive before its chat reservation. In that case
    // place its subtree into a detached host, never at the end of the transcript.
    const host = ({block, after_seq}) => {
      if (!slots.has(block) && log()?.seq >= after_seq &&
          !log().turns.some(t => t.parts.some(p => p.block === block && !p.frozen))) return null;
      if (!slots.has(block)) slots.set(block, {seq: after_seq, node: h("div", {
        class: "stack pal-chat-slot", role: "group",
        "aria-label": french() ? "Analyse interactive" : "Interactive analysis",
        "data-placeholder": french() ? "Préparation de l’analyse…" : "Preparing analysis…",
      })});
      const slot = slots.get(block);
      return slot.seq === after_seq ? slot.node : null;
    };
    const seal = () => {
      tail?.seal();
      tail = null;
    };
    const add = node => footer ? current.insertBefore(node, footer) : current.append(node);
    const proposal = (turn, part) => {
      const previous = cards.get(part);
      const card = proposalCard(part);
      if (part.reference) card.append(h("small", {class: "muted"}, quote(part.reference)));
      let enable;
      if (part.status === "proposed" && !props.read_only) {
        const notice = h("small", {role: "alert"});
        const decide = action => {
          if (apply.disabled || cards.get(part)?.card !== card || turn.status !== "done") return;
          const send = this.waiting ? null : ctx.captureIntent();
          if (!send?.({conversation, run: turn.run, proposal_id: part.proposal_id, action})) {
            notice.textContent = french() ? "Vue en cours de mise à jour. Décision non envoyée."
                                          : "View updating. Decision not sent.";
            return;
          }
          notice.textContent = "";
          apply.disabled = reject.disabled = true;
        };
        const disabled = turn.status !== "done";
        const apply = h("button", {type: "button", class: "pal-btn primary", disabled,
          onclick: () => decide("confirm")}, french() ? "Appliquer" : "Apply");
        const reject = h("button", {type: "button", class: "pal-btn", disabled,
          onclick: () => decide("reject")}, french() ? "Refuser" : "Decline");
        if (disabled) enable = () => { apply.disabled = reject.disabled = false; };
        card.append(h("div", {class: "chat-decide"}, apply, reject, notice));
      }
      cards.set(part, {card, enable});
      if (previous) previous.card.replaceWith(card);
      else { seal(); add(card); }
      follow();
    };
    const cite = items => {
      const next = sources(items);
      if (footer) footer.replaceWith(next);
      else current.append(next);
      footer = next;
      follow();
    };
    const append = text => {
      if (!tail) {
        tail = new Reply();
        add(tail.node);
      }
      tail.append(text);
      follow();
    };
    const reserve = part => {
      seal();
      add(part.frozen ? expired(part) : host(part));
      follow();
    };
    const freeze = part => {
      const slot = slots.get(part.block);
      if (!slot) return;
      slot.node.replaceWith(expired(part));
      slots.delete(part.block);
    };
    const drop = turn => {
      turns.get(turn.run)?.remove();
      turns.delete(turn.run);
      for (const part of turn.parts) {
        if (part.block) slots.delete(part.block);
        if (part.proposal_id) cards.delete(part);
      }
    };
    const start = (turn, replay = false) => {
      input.accept(turn);
      current = h("article", {class: "chat-turn"},
        h("div", {class: "chat-question"}, turn.question,
          turn.files?.length ? h("small", {}, turn.files.join(" · ")) : null));
      turns.set(turn.run, current);
      body.append(current);
      tail = footer = null;
      if (!replay) following = true;
      if (turn.sources?.length) cite(turn.sources);
      controls(turn.run, turn.progress);
      follow();
    };
    const finish = turn => {
      seal();
      if (turn.status === "done") for (const part of turn.parts) cards.get(part)?.enable?.();
      if (outcome(turn.status)) {
        const status = turn.reference ? `${outcome(turn.status)} · ${quote(turn.reference)}` : outcome(turn.status);
        add(h("small", {class: "muted", role: "status"}, status));
      }
      if (archive && !props.read_only) current.append(archive.branch(turn));
      controls(null);
      follow();
    };
    const replay = turn => {
      start(turn, true);
      for (const part of turn.parts) {
        if (part.text != null) append(part.text);
        else if (part.proposal_id) proposal(turn, part);
        else reserve(part);
      }
      if (turn.status !== "running") finish(turn);
    };
    // Only a snapshot or clear rebuilds the log. Freezing, retrying and
    // trimming leave all other text, controls and focused tables in place.
    const draw = log => {
      // Replaying history isn't a new question. Replacing children briefly
      // collapses the scroller and can reset its position even without follow().
      const reading = following ? null : body.scrollTop;
      const kept = new Set();
      body.replaceChildren();
      turns.clear();
      cards.clear();
      current = tail = footer = null;
      for (const turn of log?.turns ?? []) {
        for (const part of turn.parts) if (part.block && !part.frozen) kept.add(part.block);
        replay(turn);
      }
      for (const [id, slot] of slots) {
        if (!kept.has(id) && slot.seq <= (log?.seq ?? 0)) slots.delete(id);
      }
      if (!current) {
        following = true;
        controls(null);
      } else if (reading !== null) body.scrollTop = reading;
    };
    this.views.set(conversation, {draw, start, append, reserve, freeze, finish, drop, cite, proposal, replay,
      progress: input.running, disconnect: input.disconnect});
    draw(log());
    return {
      node, body,
      slot: p => p.conversation === conversation ? host(p) : null,
      update: next => {
        props = next;
        input.update(next);
        archive?.update(next.history);
        input.node.hidden = Boolean(next.history?.offset || next.history?.conflict);
        if (next.history?.conflict) retry.hidden = true;
      },
      destroy: () => {
        input.destroy();
        if (frame !== null) cancelAnimationFrame(frame);
        this.views.delete(conversation);
        slots.clear();
        cards.clear();
      },
    };
  }
}
