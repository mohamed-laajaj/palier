/* The editable state is a small, local profile. No data or filter values leave
   the live app. Both comparison states use that same frame and native session. */
(() => {
  const $ = selector => document.querySelector(selector);
  const all = selector => [...document.querySelectorAll(selector)];
  const frame = $("#app");
  const offline = document.documentElement.hasAttribute("data-offline");
  const t = StudioText.text;
  StudioText.collect(document.body);
  const preferred = new URLSearchParams(location.search).get("lang");
  StudioText.change(preferred || "en");
  const preset = name => ({
    ...Identity.initial, ...Identity.examples[name], logo: name === "default" ? null : Logo.example(name),
    series: Identity.series.Default, states: Identity.states, numbers: "auto",
  });
  const labels = {success:StudioText.text("Positive"), error:StudioText.text("Negative"), warning:StudioText.text("Warning"), info:"Information"};
  let profile = preset("default"), baseline, project, original;
  let mode = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  let before = false, explicit = false, ready = false, busy = false, invalid = false;
  let history = [], future = [], editing = null, scheduled = 0, logoTicket = 0;
  let saved = "", warning = "";
  let encodedProfile, encodedSheet;
  function stylesheet() {
    if (profile !== encodedProfile) {
      encodedSheet = Identity.stylesheet(profile);
      encodedProfile = profile;
    }
    return encodedSheet;
  }
  const dirty = () => !!baseline && stylesheet() !== baseline;

  function message(text = "") {
    $("#notice").textContent = text || (explicit
      ? StudioText.text("This page sets its own theme in Python. Preview and download are available, but a project theme would not apply.")
      : warning);
    $("#notice").hidden = !$("#notice").textContent;
  }
  function controls() {
    const changed = dirty();
    if (offline) {
      $("#save").textContent = t("Download CSS");
      $("#save").disabled = invalid || !ready;
      $("#undo").disabled = !history.length;
      $("#redo").disabled = !future.length;
      $("#download").disabled = invalid;
      $("#status").textContent = invalid ? t("Invalid color") : t("Offline preview");
      $("#location").textContent = t('Download the CSS file and set theme = "theme.css" in the [ui] section of palier.toml.');
      return;
    }
    $("#undo").disabled = busy || !history.length;
    $("#redo").disabled = busy || !future.length;
    $("#save").disabled = busy || invalid || !ready || !changed || explicit || before;
    $("#save").title = before ? StudioText.text("Switch to After to save") :
      project ? StudioText.text("Apply to project · ") + project.destination : "";
    $("#restore").hidden = !project?.canRestore;
    $("#restore").disabled = busy;
    $("#download").disabled = invalid || !project;
    $("#status").textContent = busy ? StudioText.text("Saving…") : invalid ? StudioText.text("Invalid color") : !ready ? StudioText.text("Opening…") :
      before ? StudioText.text("Project theme") : changed ? StudioText.text("Unsaved · entire project") : saved || StudioText.text("Live preview");
    $("#status").dataset.saved = String(!changed && !before && !!saved);
    if (project) $("#location").textContent = project.canRestore
      ? StudioText.text("Theme saved to ") + project.name + StudioText.text(". Restore returns to the configuration at the start of this session.")
      : StudioText.text("Saving creates ") + project.destination + StudioText.text(" and updates [ui] in palier.toml for pages that inherit the theme.");
  }
  function pressed(group, value) {
    for (const button of group.querySelectorAll("button"))
      button.setAttribute("aria-pressed", String(button.value === value));
  }
  function preview() {
    pressed($("#mode"), mode);
    pressed($("#compare"), before ? "before" : "after");
    controls();
    if (!ready || scheduled) return;
    scheduled = requestAnimationFrame(() => {
      scheduled = 0;
      // The unedited state is always the actual project, not a reconstruction.
      const css = before || !dirty() ? (project.canRestore && !explicit ? project.css : null) : stylesheet();
      if (offline) {
        const doc = frame.contentDocument;
        doc.documentElement.dataset.theme = mode;
        doc.documentElement.lang = document.documentElement.lang;
        doc.querySelector("#theme").textContent = before ? baseline : stylesheet();
        for (const label of doc.querySelectorAll("[data-label]")) label.textContent = t(label.dataset.label);
        const locale = profile.numbers === "auto" ? doc.documentElement.lang : profile.numbers;
        for (const number of doc.querySelectorAll("[data-value]")) {
          number.textContent = Number(number.dataset.value).toLocaleString(locale);
        }
        return;
      }
      frame.contentWindow.postMessage({type:"palier:preview", css, mode}, project.app);
    });
  }
  function contrasts() {
    const palettes = [false, true].map(dark => Identity.palette(profile, dark));
    const checks = [
      [StudioText.text("Text"), p => [p.ink, p.paper]],
      [StudioText.text("Secondary text"), p => [p.dim, p.faint]],
      [StudioText.text("Header"), p => [p.headerText, p.header]],
      [StudioText.text("Button"), p => [p.fg, p.brand]],
      [StudioText.text("Link"), p => [p.text, p.paper]],
      [StudioText.text("Line"), p => [p.chart, p.paper], 3],
      [StudioText.text("Series · minimum"), p => [profile.series.map((_,i) => p.roles["series-"+(i+1)])
        .sort((a,b) => Identity.ratio(a,p.paper) - Identity.ratio(b,p.paper))[0], p.paper], 3],
      ...Object.entries(labels).map(([role,label]) => [label, p => [p.roles[role], p.paper]]),
    ];
    let count = 0;
    $("tbody").replaceChildren(...checks.map(([name, pair, limit = 4.5]) => {
      const row = document.createElement("tr");
      const title = document.createElement("th");
      title.scope = "row";
      title.textContent = name;
      row.append(title);
      for (const p of palettes) {
        const [fg,bg] = pair(p);
        const ratio = Identity.ratio(fg,bg);
        if (ratio >= limit) count++;
        const cell = row.insertCell();
        const sample = document.createElement("span");
        sample.style.backgroundColor = fg;
        cell.title = fg + StudioText.text(" on ") + bg;
        cell.append(sample, (Math.floor(ratio*10)/10).toFixed(1).replace(".", document.documentElement.lang === "fr" ? "," : ".") + ":1");
      }
      return row;
    }));
    $(".contrast").classList.toggle("warn", count !== checks.length*2);
    $("#score").textContent = count + " / " + checks.length*2;
  }
  let shownLogo;
  function logoPreview(logo) {
    if (shownLogo === logo) return;
    shownLogo = logo;
    const img = $("#logo img");
    $("#suggestions").hidden = !logo;
    $("#logo svg").toggleAttribute("hidden", !!logo);
    $("#logo span").hidden = !!logo;
    img.hidden = !logo;
    if (!logo) return;
    if (img.src !== logo.src) img.src = logo.src;
    img.style.backgroundColor = logo.transparent && Identity.ink(logo.foreground) === "#000000" ? "#1d2739" : "#ffffff";
    $("#suggestions span").replaceChildren(...logo.colors.map(color => {
      const b = document.createElement("button");
      b.style.background = color;
      b.title = StudioText.text("Use ") + color;
      b.setAttribute("aria-label", b.title);
      b.onclick = () => edit({color, manualColor:true});
      return b;
    }));
  }
  function render() {
    for (const key of ["name","face","font","numbers","color"]) {
      if ($("#"+key).value !== profile[key]) $("#"+key).value = profile[key];
    }
    if (!invalid && document.activeElement !== $("#hex")) $("#hex").value = profile.color;
    $("#hex").setAttribute("aria-invalid", String(invalid));
    $("#local").hidden = profile.font !== "local";
    for (const el of all("[data-prop]")) pressed(el, profile[el.dataset.prop]);
    for (const b of all("[data-example]")) {
      const item = Identity.examples[b.dataset.example] || Identity.initial;
      b.setAttribute("aria-pressed", String(profile.color === item.color && profile.name === item.name));
    }
    $("#palette").value = Object.keys(Identity.series).find(k =>
      Identity.series[k].every((v,i) => v === profile.series[i])) || "";
    all("#series input").forEach((el,i) => { el.value = profile.series[i]; });
    for (const role in labels) $("#"+role).value = profile.states[role];
    logoPreview(profile.logo);
    contrasts();
    preview();
  }
  function edit(changes, field = null) {
    if (busy) return;
    if (!field || field !== editing) {
      history.push(profile);
      if (history.length > 50) history.shift();
    }
    editing = field;
    future = [];
    if ("color" in changes) invalid = false;
    profile = {...profile, ...changes};
    before = false;
    message();
    render();
  }
  function travel(from, to) {
    if (!from.length || busy) return;
    logoTicket++;
    editing = null;
    to.push(profile);
    profile = from.pop();
    before = invalid = false;
    message();
    render();
  }
  $("#undo").onclick = () => travel(history, future);
  $("#redo").onclick = () => travel(future, history);
  addEventListener("keydown", event => {
    if (event.defaultPrevented || (!event.metaKey && !event.ctrlKey) || event.altKey || event.target.matches("input,select")) return;
    if (event.key.toLowerCase() === "z") {
      event.preventDefault();
      $(event.shiftKey ? "#redo" : "#undo").click();
    }
  });
  document.addEventListener("focusout", () => { editing = null; });
  for (const b of all("[data-example]")) b.onclick = () => { logoTicket++; edit(preset(b.dataset.example)); };
  for (const b of all("[data-prop] button")) b.onclick = () => edit({[b.parentElement.dataset.prop]:b.value});
  for (const b of all("#mode button")) b.onclick = () => { mode = b.value; preview(); };
  for (const b of all("#compare button")) b.onclick = () => { before = b.value === "before"; preview(); };
  for (const b of all("#device button")) b.onclick = () => {
    pressed($("#device"), b.value);
    $("main").classList.toggle("mobile", b.value === "mobile");
  };
  for (const b of all(".tabs button")) b.onclick = () => {
    $(".workspace").dataset.tab = b.dataset.tab;
    for (const el of all(".tabs button")) el.setAttribute("aria-pressed", String(el === b));
  };
  for (const key of ["name","face"]) $("#"+key).oninput = e => edit({[key]:e.target.value}, key);
  for (const key of ["font","numbers"]) $("#"+key).onchange = e => edit({[key]:e.target.value});
  $("#hex").oninput = event => {
    const color = Identity.hex(event.target.value);
    invalid = !color;
    if (color) edit({color, manualColor:true}, "hex");
    else {
      event.target.setAttribute("aria-invalid","true");
      message(StudioText.text("Enter a three- or six-digit color, such as #2859A8."));
      controls();
    }
  };
  $("#hex").onblur = () => {
    if (!invalid) $("#hex").value = profile.color;
  };
  $("#color").oninput = e => edit({color:Identity.hex(e.target.value), manualColor:true}, "color");
  $("#palette").onchange = e => edit({series: Identity.series[e.target.value]});
  function picker(name, change) {
    const input = document.createElement("input");
    input.type = "color";
    input.title = name;
    input.setAttribute("aria-label", name);
    input.oninput = () => change(Identity.hex(input.value));
    input.onchange = () => { editing = null; };
    return input;
  }
  for (let i=0; i<8; i++) $("#series").append(picker(StudioText.text("Series ")+(i+1), color => {
    const series = [...profile.series];
    series[i] = color;
    edit({series}, "series"+i);
  }));
  for (const [key,label] of Object.entries(labels)) {
    const row = document.createElement("label");
    const input = picker(label, color => edit({states:{...profile.states,[key]:color}}, key));
    input.id = key;
    row.append(input, label);
    $("#states").append(row);
  }
  async function loadLogo(file) {
    if (!file) return;
    const job = ++logoTicket;
    try {
      const logo = await Logo.read(file);
      if (job === logoTicket) edit({logo, color:profile.manualColor ? profile.color : logo.colors[0] || profile.color});
    } catch (error) {
      if (job === logoTicket) message(error.message);
    }
  }
  $("#logo").onclick = () => $("#file").click();
  $("#file").onchange = e => { loadLogo(e.target.files[0]); e.target.value = ""; };
  $("#logo").ondragover = e => { e.preventDefault(); $("#logo").classList.add("over"); };
  $("#logo").ondragleave = () => $("#logo").classList.remove("over");
  $("#logo").ondrop = e => { e.preventDefault(); $("#logo").ondragleave(); loadLogo(e.dataTransfer.files[0]); };
  $("#remove-logo").onclick = () => { logoTicket++; edit({logo:null}); $("#logo").focus(); };
  $("#download").onclick = () => {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([stylesheet()], {type:"text/css;charset=utf-8"}));
    a.download = project.destination;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
  };
  async function loadProfile(data) {
    let next = preset(data.name === "contrast" ? "contrast" : "default");
    warning = "";
    if (data.css) {
      try {
        const parsed = Identity.parse(data.css);
        const logo = parsed.logo ? await Logo.read(parsed.logo) : null;
        next = {...next, ...parsed, logo, manualColor:true};
      } catch {
        warning = StudioText.text("Unrecognized theme. Create a new one without overwriting the original.");
      }
    } else if (!["default","contrast"].includes(data.name)) {
      warning = StudioText.text("Before shows your project theme. Edits start from Default in a new file.");
    }
    return next;
  }
  async function write(restore) {
    if (busy || (!restore && $("#save").disabled)) return;
    busy = true;
    $("aside").inert = true;
    controls();
    try {
      const response = await fetch(restore ? "/restore" : "/save", {
        method:"POST", headers:{"Content-Type":"text/css", "X-Palier-Studio":project.revision},
        body:restore ? "" : stylesheet(),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(t(result.error) || StudioText.text("Save rejected."));
      project = {...project, ...result};
      if (restore) {
        profile = original;
        history = [];
        future = [];
        invalid = false;
      }
      baseline = stylesheet();
      saved = restore ? StudioText.text("Original theme restored") : StudioText.text("Saved · ") + project.name;
      warning = "";
      before = false;
      editing = null;
      message();
    } catch (error) { message(error.message); }
    finally { busy = false; $("aside").inert = false; render(); }
  }
  $("#save").onclick = () => offline ? $("#download").click() : write(false);
  $("#copy").onclick = async () => {
    try {
      await navigator.clipboard.writeText(stylesheet());
      message(t("CSS copied"));
    } catch { message(t("Cannot copy. Download the CSS file instead.")); }
  };
  $("#import").onclick = () => $("#sheet").click();
  $("#sheet").onchange = async event => {
    const file = event.target.files[0];
    event.target.value = "";
    if (!file) return;
    const job = ++logoTicket;
    try {
      if (file.size > 1048576) throw new Error(t("Theme too large."));
      const parsed = Identity.parse(await file.text());
      const logo = parsed.logo ? await Logo.read(parsed.logo) : null;
      if (job === logoTicket) edit({...preset("default"), ...parsed, logo, manualColor:true});
    } catch (error) { message(error.message); }
  };
  $("#restore").onclick = () => write(true);
  addEventListener("message", event => {
    if (!project || event.origin !== project.app || event.source !== frame.contentWindow) return;
    if (event.data?.type === "palier:ready") {
      ready = true;
      explicit = event.data.explicit;
      message();
      preview();
    } else if (event.data?.type === "palier:mode") {
      mode = event.data.dark ? "dark" : "light";
      pressed($("#mode"), mode);
    }
  });
  function language(locale) {
    StudioText.change(locale);
    for (const [role, key] of Object.entries({success:"Positive",error:"Negative",warning:"Warning",info:"Information"})) {
      labels[role] = t(key);
      const input = $("#"+role);
      input.title = t(key);
      input.setAttribute("aria-label", t(key));
      input.parentNode.lastChild.data = t(key);
    }
    all("#series input").forEach((input,i) => {
      input.title = t("Series ")+(i+1);
      input.setAttribute("aria-label", input.title);
    });
  }
  $("#language").onchange = event => {
    language(event.target.value);
    saved = "";
    message();
    render();
  };

  function standalone() {
    // All markup is fixed. Apply generated CSS as text, never raw imported markup.
    project = {name:"default", destination:"theme.css"};
    baseline = stylesheet();
    frame.onload = () => { ready = true; render(); };
    frame.srcdoc = `<!doctype html><meta charset="utf-8"><style id="theme"></style>
      <style>
        body { margin:0; background:var(--pal-ground); color:var(--pal-text); font:16px var(--pal-font-sans); }
        header { padding:18px 6%; display:flex; align-items:center; background:var(--pal-header-bg); color:var(--pal-header-text); }
        main { padding:5%; max-width:860px; margin:auto; }
        section { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:14px; }
        article { padding:calc(var(--pal-space)*5); background:var(--pal-surface); border:1px solid var(--pal-border); border-radius:var(--pal-radius-card); }
        h1 { font-size:clamp(22px,4vw,36px); }
        strong { display:block; font-size:clamp(20px,4vw,32px); margin-top:10px; }
        figure { display:flex; height:170px; gap:5%; align-items:end; margin:24px 0; border-bottom:1px solid var(--pal-border); }
        i { flex:1; background:var(--ligne-chart); border-radius:var(--pal-radius) var(--pal-radius) 0 0; }
        article+article+article { grid-column:1/-1; }
        small { color:var(--pal-success); }
        summary { cursor:pointer; color:var(--pal-accent); }
        @media(max-width:350px) { section { grid-template-columns:1fr; } }
      </style><header class="pal-header"><b id="brand">Palier</b></header>
      <main><h1 data-label="Sales"></h1><section><article><span data-label="Revenue"></span><strong><span data-value="12345.67"></span> €</strong><small>+12%</small></article>
      <article><span data-label="Orders"></span><strong data-value="1420"></strong><small>+8%</small></article>
      <article><b data-label="First half"></b><figure>${[38,58,50,73,68,92].map(h=>'<i style="height:'+h+'%"></i>').join("")}</figure>
      <details><summary data-label="View details"></summary>38 · 58 · 50 · 73 · 68 · 92</details></article></section></main>`;
    render();
  }
  async function start() {
    if (offline) return standalone();
    $("aside").inert = true;
    project = await (await fetch("/project")).json();
    language(preferred || project.locale);
    $("#filename").textContent = project.script;
    document.title = project.script + " · Palier Studio";
    profile = await loadProfile(project);
    original = project.canRestore ? await loadProfile(project.original) : profile;
    baseline = stylesheet();
    message();
    render();
    frame.src = project.app + "/";
    $("aside").inert = false;
    setTimeout(() => { if (!ready) message(StudioText.text("The app has not responded yet. Check the terminal or reload Studio.")); }, 15000);
  }
  start().catch(() => message(StudioText.text("Studio is unavailable. Restart palier theme with the script path.")));
})();
