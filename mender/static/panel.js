// Mender panel as a web component. Add to any page:
//   <script src="/mender/panel.js"></script>
// The app opens it from its own menu (for example Improve > Fix it):
//   window.Mender.open()                         // the report box
//   window.Mender.open({entity: "job:123", screen: "New jobs", item: "Acme, NLP Engineer"})
//   window.Mender.page("health")                 // health checks, "history", "models"
// Any element with data-mender-entity="type:id" gets a "Something wrong?" link that opens it prefilled
// (optional data-mender-screen, data-mender-label). <mender-panel floating> adds a floating button.
// Events: "mender-ready", and "mender-health" with detail.count (for a badge on the app's own menu).
// Optional script attributes: data-title (the panel's heading, for example the app's own "Improve" name;
// "with Mender, the handyman agent" is shown under it, so the agent is always named).
// Events: "mender-preview" with detail {on, page}: a proposed change the app can show live before Apply
// (detail.page is what the app's adapter put in the action's preview), and {on: false} to put the page back.
// Everything the AI wrote is shown with textContent, never as HTML. Nothing is sent anywhere outside
// the app: bug reports and prompts are only shown for the person to copy.
(function () {
  if (window.Mender) return;
  const script = document.currentScript;
  const BASE = (script && script.dataset.base) || "/mender";
  const TITLE = (script && script.dataset.title) || "Mender";
  // Mender is always named, whatever the app calls its own box.
  const BYLINE = "Mender, the handyman agent";
  const H = { "Content-Type": "application/json", "X-Mender": "1" };
  const css = `
  .mender-btn{position:fixed;right:18px;bottom:18px;z-index:99998;background:var(--mender-accent,#2f81f7);color:#fff;border:none;border-radius:20px;padding:9px 15px;font:13px system-ui,sans-serif;cursor:pointer;box-shadow:0 2px 8px #0005}
  .mender-panel{position:fixed;right:18px;bottom:18px;z-index:99999;width:min(460px,calc(100vw - 36px));max-height:min(680px,calc(100vh - 40px));overflow:auto;background:var(--mender-bg,#161b22);color:var(--mender-text,#e6edf3);border:1px solid var(--mender-border,#30363d);border-radius:10px;padding:14px;font:13px/1.45 system-ui,sans-serif;box-shadow:0 6px 24px #0007}
  .mender-panel h3{margin:0 0 8px;font-size:15px;display:flex;justify-content:space-between;align-items:center}
  .mender-panel textarea,.mender-panel select,.mender-panel input{width:100%;box-sizing:border-box;background:var(--mender-input,#0d1117);color:inherit;border:1px solid var(--mender-border,#30363d);border-radius:6px;padding:6px;font:inherit}
  .mender-panel textarea{min-height:80px}
  .mender-panel button{background:var(--mender-surface,#21262d);color:inherit;border:1px solid var(--mender-border,#30363d);border-radius:6px;padding:5px 11px;margin:6px 6px 0 0;cursor:pointer;font:inherit}
  .mender-panel button.primary{background:var(--mender-accent,#2f81f7);border-color:var(--mender-accent,#2f81f7);color:#fff}
  .mender-panel .muted{color:var(--mender-muted,#8b949e);font-size:12px}
  .mender-panel pre{white-space:pre-wrap;background:var(--mender-input,#0d1117);border-radius:6px;padding:8px;max-height:240px;overflow:auto;font-size:11px}
  .mender-panel .box{border:1px solid var(--mender-border,#30363d);border-radius:8px;padding:10px;margin-top:10px}
  .mender-panel .err{color:#f85149}
  .mender-panel .why{margin:8px 0;font-size:14px;border-left:3px solid var(--mender-accent,#2f81f7)}
  .mender-panel .nav button{margin-top:0}
  .mender-panel .warn{border:1px solid #d29922;background:#d2992218;border-radius:8px;padding:8px 10px;margin:8px 0}
  .mender-panel table.preview{border-collapse:collapse;width:100%;margin:6px 0;font-size:12px}
  .mender-panel table.preview td,.mender-panel table.preview th{border-bottom:1px solid var(--mender-border,#30363d);padding:4px 6px;text-align:left;vertical-align:top}
  .mender-bar{position:fixed;left:50%;bottom:20px;transform:translateX(-50%);z-index:99999;width:min(720px,calc(100vw - 32px));background:var(--mender-bg,#161b22);color:var(--mender-text,#e6edf3);border:2px solid var(--mender-accent,#2f81f7);border-radius:12px;padding:12px 16px;font:14px/1.45 system-ui,sans-serif;box-shadow:0 8px 30px #000a;display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px}
  .mender-bar .what{flex:1 1 300px;min-width:0}
  .mender-bar .tag{display:block;font-size:11px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;color:var(--mender-accent,#2f81f7);margin-bottom:2px}
  .mender-bar button{background:var(--mender-surface,#21262d);color:inherit;border:1px solid var(--mender-border,#30363d);border-radius:8px;padding:8px 16px;cursor:pointer;font:inherit}
  .mender-bar button.primary{background:var(--mender-accent,#2f81f7);border-color:var(--mender-accent,#2f81f7);color:#fff;font-weight:600}
  .mender-bar button.link{background:none;border:none;padding:4px;color:var(--mender-muted,#8b949e);text-decoration:underline;font-size:12px}
  .mender-bar .warn{flex-basis:100%;margin:0}
  .mender-bar .swatch,.mender-panel .swatch{display:inline-block;width:12px;height:12px;border-radius:3px;border:1px solid var(--mender-border,#30363d);margin-right:5px;vertical-align:middle}
  .mender-entity-link{background:none;border:none;color:var(--mender-muted,#8b949e);cursor:pointer;font-size:12px;padding:2px 4px;text-decoration:underline}`;
  const style = document.createElement("style"); style.textContent = css; document.head.appendChild(style);

  const el = (tag, props = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) { if (k === "on") Object.entries(v).forEach(([e, f]) => n.addEventListener(e, f)); else n[k] = v; }
    kids.flat().forEach(k => k != null && n.append(k));
    return n;
  };
  async function call(path, body, owner) {
    const headers = owner ? { ...H, "X-Mender-Owner": owner } : H;
    const r = await fetch(BASE + path, { method: body === undefined ? "GET" : "POST", headers, body: body === undefined ? undefined : JSON.stringify(body) });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || `Error ${r.status}`);
    return d;
  }
  const copy = (text, btn) => navigator.clipboard.writeText(text).then(() => { btn.textContent = "Copied"; });

  let panel = null, context = {}, info = {};
  call("/info").then(i => { info = i; }).catch(() => {});

  function render(title, ...kids) {
    const n = Mender.healthCount;
    const nav = el("div", { className: "nav" },
      el("button", { textContent: "Ask", title: "Ask for a change or report a problem", on: { click: () => form() } }),
      el("button", { textContent: n ? `Health checks: ${n} to look at` : "Health checks", title: "Plain checks of the app's data, no AI", on: { click: () => healthPage() } }),
      el("button", { textContent: "History", on: { click: () => historyPage() } }),
      el("button", { textContent: "AI models", on: { click: () => modelsPage() } }),
      info.can_unlock ? el("button", { textContent: "Level 4", on: { click: () => unlockPage() } }) : null);
    panel.replaceChildren(el("h3", {}, el("span", { textContent: title }),
      el("button", { textContent: "×", title: "Close", on: { click: () => { endPreview(); hideBar(); panel.style.display = "none"; } } })),
      title === "Mender" ? null : el("div", { className: "muted", style: "margin:-6px 0 8px", textContent: `with ${BYLINE}` }),
      nav, ...kids.flat().filter(k => k != null));
  }

  function form(note, text) {
    endPreview(); hideBar();
    const box = el("textarea", { placeholder: `What do you want changed or fixed? ${info.example || ""}`.trim(), value: text || "" });
    const send = el("button", { className: "primary", textContent: "Show me the change", on: { click: async () => {
      if (!box.value.trim()) return;
      render(TITLE, el("p", { textContent: "Working out the change. Most requests take a few seconds." }));
      try { show(await call("/reports", { text: box.value, context })); }
      catch (e) { form(e.message); }
    } } });
    render(TITLE,
      context.item || context.entity ? el("p", { className: "muted", textContent: `About: ${[context.screen, context.item || context.entity].filter(Boolean).join(", ")}` }) : null,
      box, send, el("p", { className: "muted", textContent: "You see the change on the page first. Nothing is saved until you click Apply." }),
      note ? el("p", { className: "err", textContent: note }) : null);
    box.focus();
  }

  // A proposed change shown before Apply: a before/after table, and the app's own live preview.
  let previewOn = false;
  function endPreview() {
    if (!previewOn) return;
    previewOn = false;
    window.dispatchEvent(new CustomEvent("mender-preview", { detail: { on: false } }));
  }
  const HEX = /^#[0-9a-f]{6}$/i;
  const cell = v => {
    const text = v == null || v === "" ? "(default)" : String(v);
    return el("td", {}, HEX.test(text) ? el("span", { className: "swatch", style: `background:${text}` }) : null, text);
  };
  function previewBox(pv, heads) {
    const [h1, h2] = heads || ["Now", "After"];
    if (!pv) return null;
    const rows = pv.rows || [];
    const kids = [];
    if (rows.length) kids.push(el("table", { className: "preview" },
      el("tr", {}, el("th", { textContent: "What" }), el("th", { textContent: h1 }), el("th", { textContent: h2 })),
      rows.map(r => el("tr", {}, el("td", { textContent: r.label }), cell(r.before), cell(r.after)))));
    if (pv.error) kids.push(el("p", { className: "muted", textContent: pv.error }));
    return kids.length ? el("div", {}, kids) : null;
  }
  // Full-page preview: the change is shown on the real page, with only a small bar: Apply or Go back.
  let bar = null;
  function hideBar() { if (bar) bar.style.display = "none"; }
  const brief = rows => {
    const out = el("span", {});
    rows.slice(0, 3).forEach((r, i) => {
      if (i) out.append("; ");
      out.append(r.label);
      if (r.before || r.after) {
        out.append(": ");
        [r.before, r.after].forEach((v, j) => {
          const t = v == null || v === "" ? "(default)" : String(v);
          if (j) out.append(" to ");
          if (HEX.test(t)) out.append(el("span", { className: "swatch", style: `background:${t}` }));
          out.append(t);
        });
      }
    });
    if (rows.length > 3) out.append(` and ${rows.length - 3} more`);
    return out;
  };
  function previewMode(r) {
    const p = r.proposal || {}, v = r.verification || {}, pv = v.preview || {};
    previewOn = true;
    window.dispatchEvent(new CustomEvent("mender-preview", { detail: { on: true, page: pv.page } }));
    panel.style.display = "none";
    if (!bar) { bar = el("div", { className: "mender-bar", role: "dialog" }); document.body.appendChild(bar); }
    const busy = b => { [...bar.querySelectorAll("button")].forEach(x => { x.disabled = true; }); b.textContent += "..."; };
    const apply = el("button", { className: "primary", textContent: p.exact === false ? "Apply anyway" : "Apply", on: { click: async () => {
      busy(apply); bar.style.display = "none"; ensurePanel(); await act(r, "apply"); } } });
    const back = el("button", { textContent: "Go back", title: "Nothing is saved; change your request", on: { click: async () => {
      busy(back); endPreview(); hideBar();
      try { await call(`/reports/${r.id}/dismiss`, {}); } catch (e) {}
      ensurePanel(); form("", r.text); } } });
    const details = el("button", { className: "link", textContent: "Details", on: { click: () => { hideBar(); ensurePanel(); show(r, "", true); } } });
    bar.replaceChildren(...[
      p.exact === false ? el("div", { className: "warn" }, el("b", { textContent: "Not exactly what you asked. " }),
        el("span", { textContent: p.difference || "" })) : null,
      el("div", { className: "what" }, el("div", { className: "tag", textContent: "Mender preview: not saved yet" }),
        (pv.rows || []).length ? brief(pv.rows) : el("span", { textContent: v.summary || "" })),
      details, back, apply].filter(Boolean));
    bar.style.display = "flex";
    apply.focus();
  }

  function notExact(p) {
    return p && p.exact === false ? el("div", { className: "warn" }, el("b", { textContent: "Not exactly what you asked. " }),
      el("span", { textContent: p.difference || "This is not exactly what you asked for." })) : null;
  }

  async function act(report, what, body) {
    endPreview();
    try {
      const r = await call(`/reports/${report.id}/${what}`, body || {});
      show(r); refreshHealth();
      // Lets the app refresh what a fix changed, for example reload after a change of colors.
      window.dispatchEvent(new CustomEvent("mender-changed", { detail: { step: what, status: r.status, report: r.id,
        action: (r.proposal || {}).action || (r.proposal || {}).kind || "" } }));
    }
    catch (e) {
      // Undo stopped because the setting changed since the fix: say what, and let the person decide.
      if (what === "undo" && /Undo anyway/.test(e.message) && confirm(e.message + "\n\nUndo anyway?"))
        return act(report, what, { force: true });
      show(report, e.message);
    }
  }

  // Level 4 is owner only: the passcode is asked once per page load and sent in a header.
  let ownerCodeMemo = "";
  function ownerCode() {
    // kept in this page's memory only: a reload asks again, nothing is stored in the browser
    if (!ownerCodeMemo) ownerCodeMemo = window.prompt("Owner passcode (level 4 builds are owner only)") || "";
    return ownerCodeMemo;
  }
  async function ownerAct(report, path) {
    try { show(await call(`/reports/${report.id}/${path}`, {}, ownerCode())); }
    catch (e) {
      if (/owner passcode/.test(e.message)) ownerCodeMemo = "";
      show(report, e.message);
    }
  }
  let poller = null;
  function pollBuild(id) {
    clearTimeout(poller);
    poller = setTimeout(async () => {
      try { const r = await call(`/reports/${id}`); if (panel.style.display !== "none") show(r); } catch (e) {}
    }, 3000);
  }
  function listBox(title, items) {
    return items && items.length ? el("div", {}, el("div", { className: "muted", textContent: title }),
      el("ul", { style: "margin:4px 0 8px;padding-left:20px" }, items.map(t => el("li", { textContent: t })))) : null;
  }
  function planBox(r) {
    const pl = r.plan, b = pl.budget || {};
    return el("div", { className: "box" }, el("b", { textContent: "Plan (nothing is built yet)" }), el("p", { textContent: pl.summary }),
      listBox("Files", pl.files), listBox("Steps", pl.steps), listBox("Tests", pl.tests), listBox("Risks", pl.risks),
      el("p", { className: "muted", textContent: `Budget: up to $${b.usd}, ${b.minutes} minutes, ${b.rounds} rounds. Built on a separate copy; your app is not touched until you merge.` }),
      r.build && r.build.state === "stopped" ? el("p", { className: "err", textContent: `Last try stopped: ${r.build.reason}` }) : null,
      el("button", { className: "primary", textContent: "Build it", on: { click: () => ownerAct(r, "build") } }),
      el("button", { textContent: "Dismiss", on: { click: () => ownerAct(r, "dismiss") } }));
  }
  function buildLog(b) {
    return el("pre", { textContent: (b.log || []).map(l => `${l.at}  ${l.text}`).join("\n") || "Starting..." });
  }
  function buildingBox(r) {
    const b = r.build || {};
    pollBuild(r.id);
    return el("div", { className: "box" }, el("b", { textContent: `Building: round ${b.round || 0}` }),
      el("p", { className: "muted", textContent: `Cost so far: $${(b.cost_usd || 0).toFixed(3)} (estimate)` }), buildLog(b),
      el("button", { textContent: "Stop", on: { click: () => ownerAct(r, "stop") } }));
  }
  function reviewBox(r) {
    const t = r.trial || {}, b = r.build || {}, rv = r.review, pv = r.preview;
    const cost = (r.build_spend || []).reduce((a, x) => a + (x.cost_usd || 0), 0);
    return el("div", { className: "box" }, el("b", { textContent: "Review the build" }), el("p", { textContent: r.plan ? r.plan.summary : "" }),
      el("p", { textContent: `${t.passed ? "Tests passed" : "Tests FAILED"} on the separate copy. ${t.diffstat ? t.diffstat.split("\n").pop() : ""}` }),
      el("p", { className: "muted", textContent: `Cost: about $${cost.toFixed(3)} (estimate). Branch ${t.branch}.` }),
      el("div", { className: "muted", textContent: "Changes:" }), el("pre", { textContent: t.diff || "" }),
      el("div", { className: "muted", textContent: "Build log:" }), buildLog(b),
      rv ? el("div", { className: "box" }, el("b", { textContent: `Second opinion: ${rv.verdict}` }),
        (rv.findings || []).map(f => el("p", { className: f.severity === "high" ? "err" : "muted", textContent: `${f.severity}: ${f.file ? f.file + ": " : ""}${f.text}` }))) : null,
      pv ? el("p", {}, el("span", { textContent: "Preview running: " }), el("a", { href: pv.url, target: "_blank", rel: "noopener", textContent: pv.url })) : null,
      !rv ? el("button", { textContent: "Second opinion", on: { click: () => ownerAct(r, "second-opinion") } }) : null,
      info.can_preview ? el("button", { textContent: pv ? "Stop preview" : "Preview it", on: { click: () => ownerAct(r, pv ? "preview/stop" : "preview") } }) : null,
      t.passed ? el("button", { className: "primary", textContent: "Merge into the app", on: { click: () => {
        if (confirm("Merge this build into the app? A restore point is taken first, and Undo reverts it.")) ownerAct(r, "apply"); } } }) : null,
      el("button", { textContent: "Discard", on: { click: () => ownerAct(r, "dismiss") } }));
  }

  function escalationBox(e) {
    const tools = Object.entries(e.handoff || {});
    const pick = el("select", {}, tools.map(([k, t]) => el("option", { value: k, textContent: t.label })));
    const how = el("p", { className: "muted" });
    const showHow = () => { const t = (e.handoff || {})[pick.value]; how.textContent = t ? t.how : ""; };
    pick.onchange = showHow; showHow();
    const b1 = el("button", { textContent: "Copy bug report" }), b2 = el("button", { className: "primary", textContent: "Copy prompt" });
    b1.onclick = () => copy(e.payload || e.bug_report, b1);
    b2.onclick = () => copy(((e.handoff || {})[pick.value] || {}).prompt || e.claude_code_prompt, b2);
    return el("div", { className: "box" }, el("b", { textContent: "Needs a person" }), el("p", { textContent: e.reason }),
      el("p", { className: "muted", textContent: "Exactly this text is what you would share. Personal data is masked" +
        (e.redacted && e.redacted.length ? ` (${e.redacted.join(", ")})` : "") + ". Nothing is sent anywhere; you copy it." }),
      el("pre", { textContent: e.payload || e.bug_report }), el("div", { className: "muted", textContent: "Fix it with:" }), pick, how, b1, b2);
  }

  function show(r, note, inPanel) {
    const p = r.proposal || {}, v = r.verification || {}, d = r.diagnosis || {}, route = r.route || {};
    // A change the app can show on its page is previewed there first, full screen, never only in a corner.
    if (!inPanel && !note && r.status === "proposed" && p.kind === "action" && v.preview && v.preview.page != null)
      return previewMode(r);
    const kids = [r.text && r.via !== "rules" ? el("p", {}, el("b", { textContent: "You asked: " }), el("span", { textContent: r.text }))
      : el("p", { textContent: (r.problem && r.problem.summary) || route.summary || r.text })];
    const why = d.cause || route.reason;
    if (why) kids.push(el("div", { className: "box why" }, el("b", { textContent: d.cause ? "Cause: " : "Why: " }),
      el("span", { textContent: why })));
    if (r.via === "rules") kids.push(el("p", { className: "muted", textContent: "Found by a health check, no AI used." }));
    if (r.status === "planned" && r.plan) {
      kids.push(planBox(r));
    } else if (r.status === "building") {
      kids.push(buildingBox(r));
    } else if (r.status === "tested" && p.build) {
      kids.push(reviewBox(r));
    } else if (r.status === "proposed" && p.kind === "action") {
      kids.push(el("div", { className: "box" }, el("b", { textContent: "Proposed change (not applied yet)" }), notExact(p),
        v.preview && (v.preview.rows || []).length ? null : el("p", { textContent: v.summary || "" }), previewBox(v.preview),
        el("p", { className: "muted", textContent: p.explanation || "" }),
        v.preview && v.preview.page != null ? el("button", { textContent: "Back to the preview", on: { click: () => previewMode(r) } }) : null,
        el("button", { className: "primary", textContent: p.exact === false ? "Apply anyway" : "Apply this change", on: { click: () => act(r, "apply") } }),
        el("button", { textContent: "Dismiss", on: { click: () => act(r, "dismiss") } })));
    } else if ((r.status === "proposed" || r.status === "tested") && p.kind === "code") {
      const t = r.trial;
      kids.push(el("div", { className: "box" }, el("b", { textContent: "Proposed code change (not applied yet)" }), notExact(p), el("p", { textContent: v.summary || "" }),
        el("p", { className: "muted", textContent: p.explanation || "" }),
        t ? el("p", { textContent: t.passed ? `Tried on a separate copy: tests passed. ${t.diffstat}` : "Tried on a separate copy: tests FAILED." }) : null,
        t ? el("pre", { textContent: t.passed ? t.diff : t.output }) : null,
        !t || !t.passed ? el("button", { className: "primary", textContent: t ? "Try again" : "Try it on a separate copy", on: { click: () => act(r, "try") } }) : null,
        t && t.passed ? el("button", { className: "primary", textContent: "Apply to the app", on: { click: () => act(r, "apply") } }) : null,
        el("button", { textContent: "Dismiss", on: { click: () => act(r, "dismiss") } })));
    } else if (r.status === "applied") {
      kids.push(el("div", { className: "box" }, el("b", { textContent: "Done" }),
        el("p", { textContent: r.fixed === true ? `Checked: the problem no longer happens. ${v.summary || ""}`.trim() : (v.summary || "Applied.") }),
        r.safety_note ? el("p", { textContent: r.safety_note }) : null,
        p.kind === "code" ? el("p", { className: "muted", textContent: "Restart the app to use the change." }) : null,
        el("button", { textContent: "Undo", on: { click: () => act(r, "undo") } })));
    } else if (r.status === "undone") {
      const rows = ((v.preview || {}).rows || []).map(x => ({ label: x.label, before: x.after, after: x.before }));
      kids.push(el("div", { className: "box" }, el("b", { textContent: "Undone: put back as it was" }),
        rows.length ? previewBox({ rows }, ["Was", "Back to"]) : el("p", { textContent: v.summary ? `Taken back: ${v.summary}` : "The change was taken back." }),
        r.safety_note ? el("p", { className: "muted", textContent: r.safety_note }) : null));
    } else if (r.status === "answered") {
      kids.push(el("div", { className: "box" }, el("b", { textContent: "Answer" }), el("p", { textContent: r.answer })));
    } else if (r.escalation) {
      kids.push(escalationBox(r.escalation));
    } else {
      kids.push(el("p", { className: "muted", textContent: `Status: ${r.status}` }));
    }
    kids.push(el("button", { textContent: "Ask something else", on: { click: () => { context = {}; form(); } } }));
    if (note) kids.push(el("p", { className: "err", textContent: note }));
    render(TITLE, kids);
  }

  async function healthPage(note) {
    let h;
    try { h = await call("/health"); } catch (e) { return form(e.message); }
    setCount(h.count);
    const rows = h.findings.map(f => {
      const help = helpBox(f);
      const toggle = el("button", { textContent: "Help", title: "What this means, what you can do, and what each button does",
        on: { click: () => { const open = help.style.display === "none"; help.style.display = open ? "block" : "none";
          toggle.textContent = open ? "Hide help" : "Help"; } } });
      return el("div", { className: "box" },
        el("b", { textContent: f.title }), f.detail ? el("p", { className: "muted", textContent: f.detail }) : null,
        toggle,
        f.fix ? el("button", { className: "primary", textContent: "Fix", on: { click: async () => {
          try { show(await call(`/health/${f.id}/fix`, {})); } catch (e) { healthPage(e.message); } } } }) : null,
        el("button", { textContent: "Report it", on: { click: () => { context = { entity: f.entity, item: f.title, screen: "Health" }; form(); } } }),
        el("button", { textContent: "Ignore", on: { click: async () => { await call(`/health/${f.id}/ignore`, {}); healthPage(); } } }),
        help);
    });
    render("Health checks", el("p", { className: "muted", textContent: "Plain checks of the app's data, no AI and no cost. " +
        `Click Help on an item to see what it means and what each button does. Last run: ${h.run_at || "never"}.` }),
      rows.length ? rows : el("p", { textContent: "No problems found." }),
      el("button", { textContent: "Run checks now", on: { click: async () => { await call("/health/run", {}); healthPage("Checked."); } } }),
      h.ignored ? el("button", { textContent: `Show ignored items again (${h.ignored})`, on: { click: async () => {
        await call("/health/unignore", {}); healthPage("Ignored items are back in the list (those still found)."); } } }) : null,
      note ? el("p", { className: "muted", textContent: note }) : null);
  }

  // Help for one health finding: what it means, what the person can do, and what each button will do.
  function helpBox(f) {
    const h = f.help || {};
    const buttons = [
      f.fix ? ["Fix", "Shows the one fix for this item first. Nothing changes until you click Apply, and you can undo it."] : null,
      ["Report it", "Opens the Ask box about this item. Say what you want, and Mender looks into it (one AI call, a few " +
        "cents at most), then explains it or proposes a fix. Nothing changes until you click Apply."],
      ["Ignore", "Hides this item from the list and from the count. Nothing in your data changes. " +
        "\"Show ignored items again\" at the bottom brings it back."],
    ].filter(Boolean);
    return el("div", { className: "box", style: "display:none" },
      el("b", { textContent: "What it means" }), el("p", { textContent: h.means || f.detail || f.title }),
      (h.how || []).length ? el("div", {}, el("b", { textContent: "What you can do yourself" }),
        el("ol", { style: "margin:4px 0 8px;padding-left:20px" }, h.how.map(t => el("li", { textContent: t })))) : null,
      el("b", { textContent: "What each button does" }),
      el("ul", { style: "margin:4px 0 0;padding-left:20px" }, buttons.map(([name, text]) =>
        el("li", {}, el("b", { textContent: name + ": " }), el("span", { textContent: text })))));
  }

  async function historyPage(note) {
    let d;
    try { d = await call("/history"); } catch (e) { return form(e.message); }
    const reset = info.can_reset ? el("button", { textContent: "Reset rules to defaults", on: { click: async () => {
      if (!confirm("Put every rule a fix can change back to the defaults? You can undo this.")) return;
      try { show(await call("/reset", {})); } catch (e) { historyPage(e.message); } } } }) : null;
    render("Fix history", el("p", { className: "muted", textContent: "Every applied fix and why. Undo one, or reset all rules (undoable)." }),
      reset, d.history.length ? d.history.map(h => el("div", { className: "box" },
        el("div", { textContent: `${h.event}: ${h.change}` }),
        el("div", { className: "muted", textContent: `${h.at} · because: ${h.because}${h.via === "rules" ? " · by a health check" : ""}` }),
        el("button", { textContent: "Open", on: { click: async () => show(await call(`/reports/${h.report}`)) } }))) :
        el("p", { textContent: "No fixes yet." }),
      note ? el("p", { className: "err", textContent: note }) : null);
  }

  async function modelsPage(note) {
    let m;
    try { m = await call("/models"); } catch (e) { return form(e.message); }
    const options = (selected, blank) => [blank ? el("option", { value: "", textContent: "(no fallback)" }) : null]
      .concat(m.catalog.map(c => el("option", { value: c.id, selected: c.id === selected,
        textContent: `${c.label} (${c.kind}${c.key_env && !c.key_present ? ", key missing" : ""})` })));
    const rows = Object.entries(m.steps).map(([step, s]) => {
      const select = el("select", {}, options(s.choice.id));
      [...select.options].forEach(o => { if (s.recommended.includes(o.value)) o.textContent = "★ " + o.textContent; });
      const name = el("input", { placeholder: "exact model name (optional)", value: s.choice.model || "" });
      const then = el("select", {}, options(s.choice.then ? s.choice.then.id : "", true));
      const warn = el("div", {}, s.warnings.map(w => el("p", { className: w.kind === "reliability" ? "err" : "muted", textContent: `${w.kind}: ${w.text}` })));
      const result = el("p", { className: "muted" });
      return el("div", { className: "box" }, el("b", { textContent: step }), el("div", { className: "muted", textContent: s.about }),
        select, name, el("div", { className: "muted", textContent: "If it fails, then use:" }), then, warn,
        el("button", { className: "primary", textContent: "Save", on: { click: async () => {
          try { await call("/models", { step, id: select.value, model: name.value, then: then.value }); modelsPage("Saved."); }
          catch (e) { modelsPage(e.message); } } } }),
        el("button", { textContent: "Test (one tiny call)", on: { click: async () => {
          result.textContent = "Testing...";
          try { result.textContent = (await call("/models/test", { id: select.value, model: name.value })).message; }
          catch (e) { result.textContent = e.message; } } } }), result);
    });
    const total = m.report_cost_estimate != null ? ` A typical report: about $${m.report_cost_estimate.toFixed(2)} (estimate).` : "";
    let sp = null;
    try { sp = await call("/spend"); } catch (e) {}
    const cap = el("input", { type: "number", min: "0", step: "1", placeholder: "no cap", value: sp && sp.cap_usd != null ? sp.cap_usd : "" });
    const spendBox = sp ? el("div", { className: "box" }, el("b", { textContent: "Spend this month" }),
      el("p", { textContent: `$${sp.cost_usd.toFixed(2)} for ${sp.reports} reports (${sp.calls} AI calls)${sp.cap_usd != null ? ` of a $${sp.cap_usd} cap` : ""}${sp.cap_reached ? ". Cap reached: no AI calls until you raise it." : "."}` }),
      el("p", { className: "muted", textContent: sp.note + (sp.unpriced_calls ? ` ${sp.unpriced_calls} calls had no known price.` : "") }),
      el("div", { className: "muted", textContent: "Monthly cap in dollars (empty for none):" }), cap,
      el("button", { textContent: "Save cap", on: { click: async () => {
        try { await call("/spend/cap", { cap_usd: cap.value === "" ? null : Number(cap.value) }); modelsPage("Cap saved."); }
        catch (e) { modelsPage(e.message); } } } })) : null;
    render("AI models", el("p", { className: "muted", textContent: "★ recommended. Every model can be chosen; costs are estimates. " +
      "Order: health checks first (no AI), then these models (the fallback when one fails), then a person." + total }),
      spendBox, rows, note ? el("p", { className: "muted", textContent: note }) : null);
  }

  // Level 4 unlock: a signed code from the app's owner, the checks, every warning ticked, "I understand".
  async function unlockPage(note, isError) {
    let u, rec;
    try { u = await call("/unlock"); rec = await call("/records"); } catch (e) { return form(e.message); }
    const check = rec.check.ok ? `${rec.check.count} records, chain intact.`
      : `Records chain broken at line ${rec.check.broken_at}: ${rec.check.reason}.`;
    const exportBtn = el("button", { textContent: "Export records", on: { click: () => {
      const blob = new Blob([JSON.stringify(rec, null, 1)], { type: "application/json" });
      const a = el("a", { href: URL.createObjectURL(blob), download: `${info.app || "app"}-records.json` });
      document.body.appendChild(a); a.click(); a.remove(); } } });
    const msg = note ? el("p", { className: isError ? "err" : "muted", textContent: note }) : null;
    if (u.active) {
      return render("Level 4", el("p", { textContent: `Unlocked for ${u.active.holder} until ${u.active.expires} (code ${u.active.code_id}).` }),
        el("p", { className: "muted", textContent: check }), exportBtn,
        el("button", { textContent: "Lock level 4 again", on: { click: async () => {
          try { await call("/lock", {}, ownerCode()); ownerCodeMemo = ""; info.builder = false; unlockPage("Locked."); }
          catch (e) { unlockPage(e.message, true); } } } }), msg);
    }
    const code = el("textarea", { placeholder: "Paste the unlock code from the app's owner (starts with M4-)" });
    const ticks = u.warnings.map(w => { const c = el("input", { type: "checkbox", value: w.id, style: "width:auto;margin-right:6px" });
      return { c, row: el("label", { style: "display:flex;align-items:flex-start;margin:6px 0" }, c, el("span", { textContent: w.text })) }; });
    const pass = el("input", { type: "password", placeholder: "Choose an owner passcode (10 characters or more)" });
    const typed = el("input", { placeholder: `Type: ${u.typed}` });
    const go = el("button", { className: "primary", textContent: "Unlock level 4", on: { click: async () => {
      go.disabled = true; go.textContent = "Checking (this runs the app's own tests, a few minutes)...";
      try {
        await call("/unlock", { code: code.value, passcode: pass.value, acks: ticks.filter(t => t.c.checked).map(t => t.c.value), typed: typed.value });
        ownerCodeMemo = pass.value; info.builder = true; unlockPage("Unlocked. Ask for something new in the Report box.");
      } catch (e) { go.disabled = false; go.textContent = "Unlock level 4"; msgBox.textContent = e.message; }
    } } });
    const msgBox = el("p", { className: "err" });
    render("Level 4: build new features", el("p", { className: "muted", textContent:
      "Level 4 lets Mender build new features on a separate copy, with your OK at every step. It needs an unlock code from the app's owner." }),
      code, el("b", { textContent: "Read and tick every warning:" }), ticks.map(t => t.row), pass, typed, go, msgBox,
      el("p", { className: "muted", textContent: check }), exportBtn, msg);
  }

  function ensurePanel() {
    if (!panel) { panel = el("div", { className: "mender-panel" }); document.body.appendChild(panel); }
    panel.style.display = "block";
  }
  function open(ctx) { context = ctx || {}; ensurePanel(); form(); }
  async function send(text, ctx) {  // the app's own box (for example Improve) hands a request straight in
    context = ctx || {}; ensurePanel();
    render(TITLE, el("p", { textContent: "Working out the change. Most requests take a few seconds." }));
    try { show(await call("/reports", { text, context })); } catch (e) { form(e.message); }
  }
  // After the app reloads to show a change, it can reopen the panel on that report ("Done", "Undone").
  async function openReport(id) {
    ensurePanel();
    try { show(await call(`/reports/${encodeURIComponent(id)}`), "", true); } catch (e) { form(e.message); }
  }
  function page(name) { endPreview(); ensurePanel(); ({ health: healthPage, history: historyPage, models: modelsPage, unlock: unlockPage }[name] || form)(); }

  function setCount(n) {
    Mender.healthCount = n || 0;
    window.dispatchEvent(new CustomEvent("mender-health", { detail: { count: Mender.healthCount } }));
  }
  function refreshHealth() { call("/health").then(h => setCount(h.count)).catch(() => {}); }

  function attachLinks(root) {
    const nodes = [];
    if (root.matches && root.matches("[data-mender-entity]")) nodes.push(root);
    if (root.querySelectorAll) nodes.push(...root.querySelectorAll("[data-mender-entity]"));
    nodes.forEach(node => {
      if (node.querySelector(":scope > .mender-entity-link")) return;
      node.appendChild(el("button", { className: "mender-entity-link", textContent: "Something wrong?", type: "button",
        on: { click: ev => { ev.stopPropagation(); open({ entity: node.dataset.menderEntity, screen: node.dataset.menderScreen || "",
          item: node.dataset.menderLabel || "" }); } } }));
    });
  }

  class MenderPanel extends HTMLElement {
    connectedCallback() {
      if (this.hasAttribute("floating") && !document.querySelector(".mender-btn")) {
        document.body.appendChild(el("button", { className: "mender-btn", textContent: TITLE,
          on: { click: () => (panel && panel.style.display !== "none") ? (panel.style.display = "none") : open() } }));
      }
    }
  }
  if (!customElements.get("mender-panel")) customElements.define("mender-panel", MenderPanel);

  const start = () => {
    if (!document.querySelector("mender-panel")) document.body.appendChild(document.createElement("mender-panel"));
    attachLinks(document);
    new MutationObserver(list => list.forEach(m => m.addedNodes.forEach(n => { if (n.nodeType === 1) attachLinks(n); })))
      .observe(document.body, { childList: true, subtree: true });
    refreshHealth();
    setInterval(refreshHealth, 60000);
  };
  window.Mender = { open, send, page, openReport, healthCount: 0, refreshHealth };
  if (document.body) start(); else document.addEventListener("DOMContentLoaded", start);
  window.dispatchEvent(new Event("mender-ready"));
})();
