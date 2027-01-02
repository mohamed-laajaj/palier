// The same state machine is used on the socket and on a reconnect.
import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { Views, reactiveSteps, reactiveLayout } from "../server/web/native.js";
import { metricDelta } from "../server/web/dom.js";

for (const delta of ["0", "−0,00 %", "0:00 vs 7", "0E-10", "Stable over 7 days"]) {
  assert.deepEqual(metricDelta({delta}), {text:delta, tone:"neutral"});
}
assert.deepEqual(metricDelta({delta:"-0:15"}), {text:"↓ 0:15", tone:"bad"});
assert.deepEqual(metricDelta({delta:"+0h30", delta_color:"inverse"}), {text:"↑ 0h30", tone:"bad"});
assert.deepEqual(metricDelta({delta:"−0 h 45", delta_color:"off"}), {text:"↓ 0 h 45", tone:"neutral"});

const live = {
  nodes: [{id:1,kind:"state"}, {id:2,kind:"derived",inputs:[1],last_ns:50},
    {id:3,kind:"derived",inputs:[2],last_ns:75}, {id:4,kind:"state"}],
  last: {evaluated:[2],changed:[1],skipped:[3]},
};
assert.deepEqual(reactiveSteps(live, "3").map(n => [n.id, n.decision, n.ns]),
  [[1,"input",0],[2,"equal",50],[3,"skipped",0]]);
assert.equal(reactiveSteps(live).length, 4);
assert.deepEqual(reactiveSteps(live, "2,4").map(n => n.id), [1,2,4]);
const nested = {...live, nodes: [{id:1,owner:7,inputs:[3]}, {id:2}, {id:3}, {id:4}],
  owners:[{id:7, guards:[2]}], domains:[{target:3,source:4}]};
const dag = reactiveLayout(reactiveSteps(nested, "1"));
// Guards set a rank; an options domain, even an acyclic one, is not a data dependency.
assert.deepEqual([...dag.nodes].map(([id,node])=>[id,node.rank]), [[1,1],[2,0],[3,0],[4,0]]);
assert.equal(dag.links.filter(e => e.structural).length,2);
assert.deepEqual(dag.links.filter(e => e.constraint).map(e => e.source.step.id), [4]);
assert.ok(dag.links.every(e=>e.constraint || e.source.x < e.target.x));

// Options may read their own bound state. The return link is a constraint,
// not a computation that must run before the state becomes available.
const feedback = {...live, nodes: [
  {id:6,kind:"derived",inputs:[5]}, {id:3,kind:"options",inputs:[2]},
  {id:1,kind:"state"}, {id:2,kind:"derived",inputs:[1]},
  {id:4,kind:"derived",inputs:[1,3]}, {id:5,kind:"derived",inputs:[4]},
], domains:[{target:1,source:3}]};
const chain = reactiveLayout(reactiveSteps(feedback,"6"));
assert.deepEqual([1,2,3,4,5,6].map(id=>chain.nodes.get(id).rank), [0,1,2,3,4,5]);
assert.deepEqual(reactiveSteps(feedback,"1").map(n=>n.id).sort(),[1,2,3]);
assert.equal(chain.links.length, 7);
const back = chain.links.find(e=>e.target.step.id===1);
assert.equal(back.source.step.id,3);
assert.ok(back.structural && back.constraint);
assert.ok(chain.links.every(e=>e.constraint || e.source.x < e.target.x));
const overlapping = reactiveLayout(reactiveSteps({...live, domains:[{target:2,source:1}]}));
assert.equal(overlapping.nodes.get(3).rank, 2);
assert.equal(overlapping.links.length, 2);
assert.ok(!overlapping.links.some(e => e.constraint));

globalThis.crypto ??= webcrypto;
const views = new Views(id => id === "k:filter");
const applied = [], sent = [];
let resets = 0;
const input = message => views.receive(message, item => applied.push(item), () => resets++);
const output = values => views.send(values, batch => sent.push(batch));
const stamp = revision => ({v: 1, generation: "one", revision});
const run = (busy, native, extra={}) => input({op:"run", run:{busy, native, ...extra}});
const snap = revision => input({op:"snapshot", run:{busy:false,native:stamp(revision)}});
const edit = {op:"set", id:"v:amount"};
const count = () => applied.filter(m => m.op === "set").length;

assert.equal(output({"k:save":true}),false);
assert.equal(sent.length,0);
snap(1);
output({"k:filter":"B"});
output({"k:filter":"A"});
assert.equal(sent.length, 1);
const event = sent[0].__palier_event__;
assert.equal(event.base, 1);
run(true, stamp(1));
output({"k:save":true});
output({"k:save":true});
input(edit);
assert.equal(count(), 0);
run(false, {...stamp(2), base:1, event:event.id});
assert.equal(count(), 1);
output(null);
assert.equal(sent[1].__palier_event__.base, 2);
assert.notEqual(sent[1].__palier_event__.id, event.id);
assert.equal(sent[1]["k:filter"], "A");
run(true, stamp(2));
output({"k:filter":"C"});
output({"k:save":true});
input(edit);
run(false, {...stamp(2), base:2, event:sent[1].__palier_event__.id}, {cancelled:true});
output(null);
assert.equal(sent.length, 3);
assert.equal(sent[2]["k:filter"], "C");
assert.equal(sent[2].__palier_event__.base, 2);
assert.ok(!("k:save" in sent[2]));
assert.equal(views.outgoing.length, 0);
assert.equal(count(), 1);
run(false, {...stamp(2), base:1});
assert.equal(resets, 1);
snap(2);
run(true, stamp(2));
input(edit);
run(false, {...stamp(4), base:3});
assert.equal(count(), 1);
assert.equal(resets, 2);
snap(3);
run(true, {...stamp(3), generation:"another"});
assert.equal(resets, 3);
snap(3);
output({"k:save":true});
output({"k:save":true});
run(true, stamp(3));
run(false, stamp(3), {rejected:"stale_view"});
assert.equal(views.pending, null);
assert.equal(resets, 4);
snap(4);
output(null);
assert.equal(sent.length, 4); // Never replay an action in a different snapshot.
input({op:"snapshot", run:{busy:false}});
input(edit);
assert.equal(output({"k:save":true}), false);
assert.equal(sent.length, 4);
assert.equal(count(), 2);

snap(5);
run(true, stamp(5));
input({op:"toast", body:"discarded"});
run(false, {...stamp(5),base:5}, {cancelled:true});
assert.ok(!applied.some(m => m.op === "toast"));
output({"k:pending":true});
run(true, stamp(5));
input(edit);
run(false, {...stamp(6),base:5});
assert.equal(resets, 5);
assert.equal(views.sent, null);
assert.equal(count(), 2);
const incompatible = [];
for (const native of [{...stamp(1),v:2},{...stamp(2),revision:"2"}, {...stamp(2),generation:null}]) {
  views.receive({op:"snapshot",run:{native}}, () => assert.fail("bad stamp"), reason => incompatible.push(reason));
}
assert.deepEqual(incompatible,["protocol_version","invalid_stamp","invalid_stamp"]);
assert.equal(event.v,1);
const {linkZoom, zoomed} = await import("../server/web/chart.js");
const data = {x:["A","B","C"], zoom_group:"test",series:[{values:[1,2,3],lows:[0,1,2]}]};
const windows = [];
const draw = (l,r) => windows.push([l,r]);
const root = linkZoom(data, draw);
const twin = linkZoom(data, (l,r) => draw(l,r));
const reversed = linkZoom({...data,x:["C","B","A"]}, () => assert.fail("incompatible domain"));
root.set(1,2);
assert.deepEqual(windows, [[1,2],[1,2]]);
root.close();
twin.set(0,0);
twin.set(-1,5);
assert.deepEqual(windows, [[1,2],[1,2],[0,0]]);
twin.close();
reversed.close();
const again = linkZoom(data, draw);
again.sync();
assert.deepEqual(windows.at(-1), [0,2]);
again.close();
assert.deepEqual(zoomed(data,1,2).series, [{values:[2,3],lows:[1,2]}]);
assert.equal(data.x.length,3);
assert.deepEqual(zoomed({...data,sizes:[8,5,4]},1,2).sizes,[5,4]);

// Even if no replayable input was queued, a command during a source reload is discarded.
snap(7);
run(true, stamp(7));
const beforeClick = sent.length;
assert.equal(output({"k:save":true}), false);
assert.equal(output({"k:save":true}), false);
run(false, {...stamp(8), base:7});
output(null);
assert.equal(sent.length, beforeClick);

const {sparkline} = await import("../server/web/chart.js");
globalThis.document = {
  createElementNS(namespace, tag) {
    assert.equal(namespace, "http://www.w3.org/2000/svg");
    return {tag, attrs:{}, children:[], setAttribute(name, val) { this.attrs[name] = val; },
      append(...nodes) { this.children.push(...nodes); }};
  }
};
for (const chart_type of ["line","area","bar"]) {
  const shape = sparkline({chart_type, chart_data:[-1, null, 2, NaN, 0]});
  assert.equal(shape.tag, "svg");
  assert.equal(shape.children.length, chart_type === "area" ? 2 : 1);
  assert.match(shape.children.at(-1).attrs.d, chart_type === "bar" ? /V/ : /L/);
  assert.ok(!shape.children[0].attrs.d.includes("NaN"));
}
assert.equal(sparkline({chart_data:[]}), null);
assert.equal(sparkline({chart_data:[2]}).children[0].tag, "circle");

const bursts = new Views(id => id.startsWith("filter"));
bursts.reset(stamp(1));
const edits = [];
bursts.send({filter1:1}, item => edits.push(item));
for (let i=0; i<100; i++) bursts.send({filter1:i}, item => edits.push(item));
bursts.send({filter2:"last"}, item => edits.push(item));
assert.equal(bursts.send({command:true}, item => edits.push(item)), false);
assert.deepEqual(bursts.outgoing, [{filter1:99, filter2:"last"}]);

// A background result may beat an event that is already on the wire. It
// doesn't acknowledge or rewrite that event, and never retries a command.
{
  const before = resets;
  input({op:"snapshot", run:{busy:false, native:stamp(7)}});
  output({"k:filter": "N"});
  const filter = sent.at(-1).__palier_event__;
  run(true, {...stamp(7), background:true});
  run(false, {...stamp(8), base:7, background:true});
  assert.equal(views.sent, filter.id);
  run(true, {...stamp(8), event:filter.id});
  run(false, {...stamp(9), base:8, event:filter.id});
  assert.equal(views.sent, null);
  assert.equal(resets, before);
  output({"k:save": true});
  const size = sent.length;
  run(true, {...stamp(9), background:true});
  run(false, {...stamp(10), base:9, background:true});
  run(false, stamp(10), {rejected:"stale_view"});
  output(null);
  assert.equal(resets, before + 1);
  assert.equal(sent.length, size);
  assert.equal(sent.at(-1).__palier_event__.base, 9);
}

// A resync hands the queued replayable filter snapshot to the reconnect handler
// while still resetting outgoing state and never queueing non-replayable actions.
{
  const handed = [];
  const v = new Views(id => id === "k:filter");
  v.receive({op:"snapshot", run:{busy:false, native:stamp(1)}}, () => {}, () => {});
  v.send({"k:filter":"A"}, () => {});
  v.send({"k:filter":"B"}, () => {});
  assert.equal(v.send({"k:action":true}, () => {}), false);
  v.receive({op:"run", run:{busy:false, native:{...stamp(9), base:8}}}, () => {}, (_r, queued) => handed.push(queued));
  assert.deepEqual(handed, [{"k:filter":"B"}]);
  assert.deepEqual(v.outgoing, []);
}

// Lot 0: the chat cursor is not a view revision. Feed both possible orderings
// of the server commit relative to chat_block_reserve, including a gap/replay.
{
  const { Conversations } = await import("../server/web/chat.js");
  const frames = [];
  globalThis.requestAnimationFrame = f => frames.push(f);
  const paint = () => frames.splice(0).forEach(f => f());
  globalThis.cancelAnimationFrame = () => {};
  Object.assign(globalThis.document, {
    createElement(tag) {
      return {tag, localName:tag, children: [], value:"", style:{setProperty(){}}, focus(){},
        attrs:{}, setAttribute(k,v) { this.attrs[k] = v; },
        addEventListener(key, fn) { this["on" + key] = fn; },
        append(...nodes) {
          for (const n of nodes) if (n?.tag) n.parent = this;
          this.children.push(...nodes);
        },
        insertBefore(node, anchor) {
          node.parent = this;
          this.children.splice(this.children.indexOf(anchor), 0, node);
        },
        replaceWith(next) {
          const index = this.parent.children.indexOf(this);
          assert.notEqual(index, -1);
          this.parent.children[index] = next;
          next.parent = this.parent;
        },
        remove() { this.parent.children.splice(this.parent.children.indexOf(this),1); },
        replaceChildren(...nodes) { this.scrollTop = 0; this.children = nodes; }};
    },
    createTextNode(data) { return {data, appendData(t) { this.data += t; }}; },
  });
  for (const early of [false, true]) {
    const controls = [];
    const chats = new Conversations(m => controls.push(m));
    const conversation = "local", run = "first";
    const view = chats.mount({conversation}, {});
    const parts = () => view.body.children[0]?.children ?? [];
    const emit = (op, seq, more) => chats.receive({op, seq, run, conversation, ...more});
    const slot = {block: "one", conversation, after_seq: 3};
    assert.equal(chats.receive({op: "set"}), false);
    emit("chat_start", 1, {question:"?", turn:"t"});
    emit("chat_delta", 2, {text:"before"});
    const element = {id:"table"};
    if (early) {
      view.slot(slot).append(element);
      assert.equal(parts().length, 2);
    }
    emit("chat_block_reserve", 3, {...slot, summary: "report"});
    emit("chat_delta", 4, {text:"after"});
    if (!early) view.slot(slot).append(element);
    const order = () => parts().map(n => n.children[0]?.children?.[0]?.data ?? n.children[0]);
    assert.deepEqual(order(), ["?", "before", element, "after"]);
    const before = parts()[1], after = parts()[3];
    emit("chat_delta", 4, {text:"duplicate"});
    emit("chat_delta", 5, {text:"!"});
    assert.equal(before, parts()[1]);
    assert.equal(after, parts()[3]);
    assert.deepEqual(order(), ["?", "before", element, "after!"]);
    emit("chat_delta", 7, {text:"gap"});
    emit("chat_end", 8, {status:"done"});
    assert.deepEqual(controls, [{op:"chat_resync"}]);
    const snapshot = structuredClone(chats.logs.get(conversation));
    snapshot.seq = 7;
    snapshot.turns[0].parts[2].text += " recovered";
    Object.assign(view.body, {scrollHeight: 900, clientHeight: 200, scrollTop: 125});
    if (early) view.body.onscroll();
    chats.receive({op:"chat_snapshot", chats:{[conversation]:snapshot}});
    emit("chat_delta", 7, {text:"recovered"});
    emit("chat_end", 8, {status:"done"});
    paint();
    assert.equal(view.body.scrollTop, early ? 125 : 900);
    assert.deepEqual(order(), ["?", "before", element, "after! recovered"]);
    const retained = parts()[1];
    emit("chat_freeze", 9, {block:"one"});
    assert.equal(parts()[1], retained);
    assert.equal(parts()[2].attrs.class, "chat-frozen");
    assert.equal(parts()[2].children[1].children[0], "report");
    assert.equal(view.slot(slot), null); // a late view cannot revive a frozen block
    assert.equal(parts()[3].children[0].children[0].data, "after! recovered");
    emit("chat_clear");
    assert.equal(chats.logs.size, 0);
    assert.deepEqual(order(), []);
    view.destroy();
    assert.equal(chats.views.size, 0);
  }

  {
    const chats = new Conversations(() => assert.fail("unexpected resync"));
    const view = chats.mount({conversation:"meta"}, {});
    const note = view.node.children.at(-1).children[1].children.at(-1).children[0];
    const emit = (op, seq, more) => chats.receive({op, seq, run:"r", conversation:"meta", ...more});
    const turn = () => chats.logs.get("meta").turns[0];
    const parts = () => view.body.children[0].children;
    emit("chat_start", 1, {question:"?", turn:"t"});
    emit("chat_status", 2, {message:"First"});
    emit("chat_source", 3, {label:"Ledger", url:"https://example.org/a", detail:"Local"});
    emit("chat_delta", 4, {text:"answer"});
    const text = parts()[1];
    emit("chat_status", 5, {message:"Second"});
    emit("chat_source", 6, {label:"<img>", url:"javascript:alert(1)"});
    assert.equal(note.textContent, "Second");
    assert.equal(parts()[1], text);
    assert.equal(parts().at(-1).tag, "footer");
    const items = parts().at(-1).children[1].children;
    assert.equal(items[0].children[0].attrs.href, "https://example.org/a");
    assert.equal(items[1].children[0], "<img>");
    assert.deepEqual(turn().parts, [{text:"answer"}]);
    const replay = structuredClone(chats.logs.get("meta"));
    chats.receive({op:"chat_snapshot", chats:{meta:replay}});
    assert.equal(note.textContent, "Second");
    assert.equal(parts().at(-1).tag, "footer");
    emit("chat_delta", 7, {text:"!"});
    emit("chat_end", 8, {status:"done"});
    assert.equal(turn().progress, undefined);
    assert.notEqual(note.textContent, "Second");
    assert.equal(turn().sources.length, 2);
    assert.equal(parts()[1].children[0].children[0].data, "answer!");
    assert.equal(parts().at(-1).tag, "footer");
    view.destroy();
  }

  {
    const sent = [];
    const chats = new Conversations(() => assert.fail("unexpected history gap"));
    const ctx = {captureIntent: () => value => sent.push(value)};
    const history = {items:[{id:"saved", title:"First"}], thread:"saved", title:"First", query:"", page:0};
    const view = chats.mount({conversation:"a", history}, ctx);
    const record = {turn:"logical", run:"run", question:"Archived", files:["orders.csv"], historical:true,
      parts:[{text:"intro"}, {block:"old", frozen:true, summary:"Six orders"},
        {proposal_id:"cmd", label:"Approve", title:"Order", detail:"", tone:"default", status:"unknown"}],
      status:"interrupted", sources:[{label:"Ledger", detail:"Local"}]};
    const restored = () => chats.receive({op:"chat_restore", conversation:"a", seq:1, run:"run", record});
    restored();
    restored();
    assert.equal(view.body.children.length, 1);
    const parts = view.body.children[0].children;
    assert.equal(parts[2].attrs.class, "chat-frozen");
    assert.equal(parts[2].children[1].children[0], "Six orders");
    assert.equal(parts[3].children.filter(n => n.tag === "button").length, 0);
    assert.equal(view.slot({conversation:"a", block:"old", after_seq:1}), null);
    const thread = view.node.children.at(-1).children.at(-1);
    assert.equal(thread.children.at(-2).hidden, true); // no retry of a stored reply
    parts.at(-1).onclick();
    assert.deepEqual(sent.pop(), {conversation:"a", action:"branch", thread:"saved", run:"run"});
    const nav = view.node.children.at(-1).children[0];
    const search = nav.children[0];
    search.children[0].value = "  100%  ";
    search.onsubmit({preventDefault(){}});
    assert.deepEqual(sent.pop(), {conversation:"a", action:"search", query:"100%"});
    view.update({conversation:"a", history:{...history, items:[{id:"other", title:"Second"}]}});
    nav.children[1].children[0].onclick();
    assert.deepEqual(sent.pop(), {conversation:"a", action:"open", thread:"other"});
    chats.receive({op:"chat_clear", conversation:"a"});
    view.destroy();
    chats.receive({op:"chat_restore", conversation:"b", seq:1, run:"r2", record:{
      turn:"t", run:"r2", question:"Another", historical:false, status:"running", parts:[{text:"live"}]}});
    const second = chats.mount({conversation:"b", history:{...history, thread:"other"}}, ctx);
    chats.receive({op:"chat_delta", conversation:"b", run:"r2", seq:2, text:" reply"});
    assert.equal(second.body.children[0].children[1].children[0].children[0].data, "live reply");
    assert.deepEqual([...chats.logs.keys()], ["b"]);
    assert.equal(chats.views.size, 1);
    second.destroy();
  }

  // A proposal is an ordered, inert preview until the turn ends. Only a
  // decision, not a command, preview or argument, goes back to Python.
  {
    const sent = [], replay = [];
    const chats = new Conversations(m => replay.push(m));
    let available = true;
    const view = chats.mount({conversation:"a"}, {
      captureIntent: () => available ? value => sent.push(value) : null,
    });
    const emit = (op, seq, more) => chats.receive({op, seq, run:"r", conversation:"a", ...more});
    const card = {proposal_id:"id", label:"Cancel", title:"Order", detail:[["Customer","<img>"]],
      tone:"danger", status:"proposed"};
    const parts = () => view.body.children[0].children;
    const buttons = () => parts()[3].children.at(-1).children;
    emit("chat_start", 1, {question:"?", turn:"t"});
    emit("chat_delta", 2, {text:"start"});
    emit("chat_block_reserve", 3, {block:"b", summary:"stats"});
    emit("chat_proposal", 4, card);
    emit("chat_delta", 5, {text:"end"});
    assert.equal(buttons()[0].disabled, true);
    buttons()[0].onclick();
    assert.equal(sent.length, 0);
    emit("chat_end", 6, {status:"done"});
    assert.equal(parts()[3].attrs["data-tone"], "danger");
    assert.equal(parts()[3].children[2].children[1].children[0], "<img>");
    const [before, block, , after] = parts().slice(1);
    const [confirm, decline, notice] = buttons();
    available = false;
    confirm.onclick();
    assert.ok(notice.textContent);
    available = true;
    confirm.onclick(); confirm.onclick(); decline.onclick();
    assert.deepEqual(sent, [{action:"confirm", run:"r", conversation:"a", proposal_id:"id"}]);
    emit("chat_decision", 7, {proposal_id:"id", status:"running"});
    assert.equal(parts()[3].attrs["data-status"], "running");
    emit("chat_start", 8, {question:"?", turn:"t2", run:"r2"});
    emit("chat_proposal", 9, {...card, proposal_id:"second", run:"r2"});
    emit("chat_decision", 10, {proposal_id:"id", status:"unknown"});
    assert.equal(parts()[3].children.at(-1).attrs.role, "alert");
    assert.equal(parts()[1], before);
    assert.equal(parts()[2], block);
    assert.equal(parts()[4], after);
    assert.equal(view.body.children[1].children[1].attrs["data-status"], "proposed");
    emit("chat_end", 11, {run:"r2", status:"done"});
    const reject = () => view.body.children[1].children[1].children.at(-1).children[1];
    const stale = reject();
    emit("chat_decision", 13, {proposal_id:"second", status:"rejected", run:"r2"});
    assert.deepEqual(replay, [{op:"chat_resync"}]);
    chats.receive({op:"chat_snapshot", chats:{a:structuredClone(chats.logs.get("a"))}});
    assert.equal(parts()[3].attrs["data-status"], "unknown");
    stale.onclick();
    reject().onclick();
    assert.deepEqual(sent.slice(1), [{action:"reject", run:"r2", conversation:"a", proposal_id:"second"}]);
    emit("chat_decision", 12, {proposal_id:"second", status:"rejected", run:"r2"});
    assert.equal(view.body.children[1].children[1].attrs["data-status"], "rejected");
    view.destroy();
    const archive = chats.mount({conversation:"a", read_only:true}, {});
    assert.equal(archive.node.children.length, 2);
    assert.equal(archive.node.children[0].children.length, 2);
    archive.destroy();
    const stored = chats.mount({conversation:"a", read_only:true,
      history:{thread:"t", title:"Archived", items:[]}}, {});
    function buttonsIn(node) {
      return (node.tag === "button" ? 1 : 0) +
        (node.children || []).reduce((n, child) => n + buttonsIn(child), 0);
    }
    assert.equal(stored.body.children.length, 2);
    assert.equal(buttonsIn(stored.node), 1); // export only: no branch, rename, delete, new or decision
    assert.equal(stored.node.children[0].children[1].tag, "button");
    stored.destroy();
  }

  // Disconnection is not proof of a rejected send. Only its own receipt
  // may remove the draft (and its warning), including after a reconnect.
  const { composer } = await import("../server/web/chat_input.js");
  const input = composer({conversation:"retry"}, {captureIntent: () => () => "my-intent"});
  const [, form, alert] = input.node.children;
  const draft = form.children.find(n => n.tag === "textarea");
  draft.value = "Keep this question";
  form.onsubmit({preventDefault() {}});
  input.disconnect();
  assert.ok(alert.textContent);
  input.accept({intent:"another-intent"});
  assert.equal(draft.value, "Keep this question");
  assert.ok(alert.textContent);
  input.accept({intent:"my-intent"});
  assert.equal(alert.textContent, "");
  assert.equal(draft.value, "");
  input.disconnect();
  assert.equal(alert.textContent, "");

  // Markdown parity primitives (PAL-063): headings, del, fenced code, scoped tables, split lists, task labels, safe links.
  globalThis.location = { href: "http://127.0.0.1/" };
  globalThis.document.documentElement = { dataset: { locale: "en" } };
  const { markdown } = await import("../server/web/dom.js");
  const blocks = markdown([
    "#### Deep",
    "",
    "~~old~~ **new** [bad](javascript:alert(1)) <script>x</script>",
    "",
    "```py",
    "a < b",
    "```",
    "",
    "| Col | Val |",
    "| :--- | ---: |",
    "| A | 1 |",
    "",
    "- [x] Done item",
    "- [ ] Open item",
    "3. Third",
  ].join("\n"));
  assert.equal(blocks[0].tag, "h4");
  assert.equal(blocks[1].children.find(n => n?.tag === "del")?.children[0], "old");
  assert.ok(!blocks[1].children.some(n => n?.tag === "a"));
  assert.equal(blocks[2].tag, "pre");
  assert.equal(blocks[2].children[0].children[0], "a < b");
  assert.equal(blocks[3].tag, "table");
  assert.deepEqual(
    blocks[3].children[0].children[0].children.map(th => th.attrs.scope),
    ["col", "col"],
  );
  assert.equal(blocks[4].tag, "ul");
  assert.equal(blocks[4].children[0].children[0].attrs["aria-label"], "Done");
  assert.equal(blocks[4].children[1].children[0].attrs["aria-label"], "To do");
  assert.equal(blocks[5].tag, "ol");
  assert.equal(blocks[5].attrs.start, "3");
}

// Chronological FIFO queue: filter edits must never jump ahead of queued actions,
// stale target bindings (A -> B -> A) must drop cleanly, and disconnect never replays actions.
{
  let binding = "1";
  const drops = [];
  const sentQ = [];
  const resyncs = [];
  const v = new Views(
    id => id === "k:filter",
    id => id === "k:b1" || id === "k:b2",
    id => (id === "k:b2" ? binding : "1"),
    (reason, key) => drops.push([reason, key]),
  );
  const st = r => ({ v: 1, generation: "g1", revision: r });
  const recv = m => v.receive(m, () => {}, (reason, queued) => resyncs.push([reason, queued]));
  const sendQ = payload => v.send(payload, frame => sentQ.push(frame));

  recv({ op: "snapshot", run: { busy: false, native: st(1) } });
  // b1 starts in flight; b2 queues; two filter edits coalesce AFTER b2.
  sendQ({ "k:b1": true });
  sendQ({ "k:b2": true });
  sendQ({ "k:filter": "first" });
  sendQ({ "k:filter": "last" });
  assert.equal(sentQ.length, 1);
  assert.ok("k:b1" in sentQ[0]);

  // Complete b1 -> b2 must dispatch BEFORE k:filter="last".
  recv({ op: "run", run: { busy: true, native: st(1) } });
  recv({ op: "run", run: { busy: false, native: { ...st(2), base: 1, event: sentQ[0].__palier_event__.id } } });
  sendQ(null);
  assert.equal(sentQ.length, 2);
  assert.ok("k:b2" in sentQ[1], "queued click b2 must run before later filter edit");

  // Complete b2 -> k:filter="last" dispatches next.
  recv({ op: "run", run: { busy: true, native: st(2) } });
  recv({ op: "run", run: { busy: false, native: { ...st(3), base: 2, event: sentQ[1].__palier_event__.id } } });
  sendQ(null);
  assert.equal(sentQ.length, 3);
  assert.equal(sentQ[2]["k:filter"], "last");
  recv({ op: "run", run: { busy: true, native: st(3) } });
  recv({ op: "run", run: { busy: false, native: { ...st(4), base: 3, event: sentQ[2].__palier_event__.id } } });

  // Target drift (A -> B -> A yields binding "1" -> "3"): queued b2 must drop with stale_binding.
  sendQ({ "k:b1": true });
  sendQ({ "k:b2": true }); // captured binding "1"
  binding = "3";
  recv({ op: "run", run: { busy: true, native: st(4) } });
  recv({ op: "run", run: { busy: false, native: { ...st(5), base: 4, event: sentQ[3].__palier_event__.id } } });
  sendQ(null);
  assert.equal(sentQ.length, 4, "drifted action must not be dispatched");
  assert.deepEqual(drops, [["stale_binding", "k:b2"]]);

  // Queue cap (4 actions) reports queue_full on the 5th queued click and resync drops queued actions.
  sendQ({ "k:b1": true });
  for (let i = 0; i < 4; i++) assert.notEqual(sendQ({ "k:b2": true }), false);
  assert.equal(sendQ({ "k:b2": true }), false);
  assert.deepEqual(drops[drops.length - 1], ["queue_full", "k:b2"]);
  sendQ({ "k:filter": "keep-only-filter" });
  recv({ op: "run", run: { busy: true, native: { v: 1, generation: "g2", revision: 1 } } });
  assert.equal(resyncs.length, 1);
  assert.deepEqual(resyncs[0][1], { "k:filter": "keep-only-filter" });
}

// Table column formatting, rich cell types, and strict URL XSS rejection in renderCell.
{
  const { cellClass, renderCell } = await import("../server/web/table.js");
  globalThis.document.documentElement = { dataset: { locale: "en", numbers: "en-US" } };
  const makeNode = (tag) => ({
    tag, attrs: {}, children: [], listeners: {},
    setAttribute(k, v) { this.attrs[k] = v; },
    addEventListener(k, fn) { this.listeners[k] = fn; },
    append(...nodes) { this.children.push(...nodes); },
  });
  globalThis.document.createElement = makeNode;
  globalThis.document.createElementNS = (_ns, tag) => makeNode(tag);

  assert.match(renderCell(1250.5, { name: "rev", type: "double", format: "euro" }), /€|EUR/);
  assert.match(renderCell(1250.5, { name: "rev", type: "double", format: "dollar" }), /\$/);
  assert.equal(renderCell(0.25, { name: "rate", type: "double", format: "percent" }), "25\u00a0%");
  assert.equal(renderCell(12500, { name: "n", type: "int64", format: "compact" }), "12.5K");
  assert.equal(renderCell(42, { name: "n", type: "int64", format: "%04d" }), "0042");

  // Explicit type="text" disables thousands grouping and right-alignment on numeric Arrow columns.
  assert.equal(renderCell(75001, { name: "zip", type: "int64", col_type: "text" }), "75001");
  assert.equal(renderCell("75001", { name: "zip", type: "int64", col_type: "text" }), "75001");
  assert.equal(cellClass({ name: "zip", type: "int64", col_type: "text" }), "cell");
  assert.equal(cellClass({ name: "rev", type: "int64" }), "cell number");

  const prog = renderCell(75, { name: "pct", type: "int64", col_type: "progress", min_value: 0, max_value: 100 });
  assert.equal(prog.tag, "progress");
  assert.equal(prog.value, 75);
  assert.equal(prog.attrs.max, 100);
  // Out-of-bounds progress values must clamp to [0, high - low].
  assert.equal(renderCell(-10, { name: "pct", type: "int64", col_type: "progress", min_value: 0, max_value: 100 }).value, 0);
  assert.equal(renderCell(150, { name: "pct", type: "int64", col_type: "progress", min_value: 0, max_value: 100 }).value, 100);

  const chk = renderCell(true, { name: "ok", type: "bool", col_type: "checkbox" });
  assert.equal(chk.tag, "input");
  assert.equal(chk.checked, true);
  assert.equal(chk.disabled, true);

  for (const col_type of ["line_chart", "area_chart", "bar_chart"]) {
    const spark = renderCell([1, 4, 2, 5], { name: "trend", type: "string", col_type, y_min: 0, y_max: 10 });
    assert.equal(spark.tag, "svg");
    assert.ok(spark.children.length >= 1);
  }

  const safeLink = renderCell("https://example.com/inv/42", {
    name: "url", label: "Invoice", type: "string", col_type: "link", display_text: "Open",
  });
  assert.equal(safeLink.tag, "a");
  assert.equal(safeLink.attrs.href, "https://example.com/inv/42");
  assert.equal(safeLink.attrs.rel, "noopener noreferrer");
  assert.equal(safeLink.children[0], "Open");

  // Same-origin relative path is allowed for links, never for images (prevents auto-fetched same-origin GETs).
  const relLink = renderCell("/orders/7", { name: "url", type: "string", col_type: "link" });
  assert.equal(relLink.tag, "a");
  assert.equal(relLink.attrs.href, "/orders/7");
  assert.equal(typeof renderCell("/export?ref=abc", { name: "img", type: "string", col_type: "image" }), "string");

  const safeImg = renderCell("https://example.com/pic.png", {
    name: "avatar", label: "Photo", type: "string", col_type: "image",
  });
  assert.equal(safeImg.tag, "img");
  assert.equal(safeImg.attrs.alt, "Photo");

  for (const payload of [
    "",
    "   ",
    "Paris",
    "//evil.example/x.png",
    "javascript:alert(1)",
    "JAVASCRIPT:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "vbscript:msgbox(1)",
    "file:///etc/passwd",
  ]) {
    const linkOut = renderCell(payload, { name: "url", type: "string", col_type: "link", display_text: "Click" });
    assert.equal(typeof linkOut, "string", `unsafe/non-URL link payload must render as plain text: ${payload}`);
    const imgOut = renderCell(payload, { name: "img", type: "string", col_type: "image" });
    assert.equal(typeof imgOut, "string", `unsafe/non-URL image payload must render as plain text: ${payload}`);
  }
}

// Per-column filter serialization, numeric bounds, French decimal comma, and delimiter safety.
{
  const { buildColumnFilterSpecs } = await import("../server/web/table.js");
  const cols = [
    { name: "region", label: "Region", type: "string" },
    { name: "zip", label: "ZIP", type: "int64", col_type: "text" },
    { name: "revenue", label: "Net revenue", type: "double" },
    { name: "qty", type: "int64" },
  ];

  // Text contains escapes operator prefixes with '~', exact uses '=', col_type="text" uses text mode even on int64.
  const f1 = new Map([
    [0, { text: "=North", exact: false }],
    [1, { text: "75001", exact: true }],
    [2, { min: "100,5", max: "500.25" }],
    [3, { min: "10", max: "10" }],
  ]);
  const r1 = buildColumnFilterSpecs(f1, cols);
  assert.deepEqual(r1.specs, ["0:~=North", "1:=75001", "2:>=100.5", "2:<=500.25", "3:=10"]);
  assert.deepEqual(r1.chips.map(c => c.text), [
    "Region ~ =North",
    "ZIP = 75001",
    "Net revenue: 100.5 \u2013 500.25",
    "qty = 10",
  ]);
  assert.equal(r1.invalid.size, 0);
  assert.deepEqual([...r1.activeColumns], [0, 1, 2, 3]);

  // Invalid numeric values, inverted min > max, and server delimiter collisions (;; or ,<col>:<val>) fail closed.
  const f2 = new Map([
    [0, { text: "foo;;bar", exact: false }],
    [1, { text: "Paris, 2:100", exact: false }],
    [2, { min: "500", max: "100" }],
    [3, { min: "abc", max: "20" }],
  ]);
  const r2 = buildColumnFilterSpecs(f2, cols);
  assert.deepEqual(r2.specs, ["3:<=20"]);
  assert.deepEqual([...r2.invalid].sort(), ["0:text", "1:text", "2:max", "2:min", "3:min"]);
}
