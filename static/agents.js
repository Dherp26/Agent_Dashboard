// Copyright (c) 2026 Siddharta. MIT License — see LICENSE.
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const ago = (t) => {
  if (!t) return "";
  const s = Math.max(0, Date.now() / 1000 - t);
  return s < 60 ? "just now" : s < 3600 ? `${Math.floor(s / 60)}m ago` : s < 86400 ? `${Math.floor(s / 3600)}h ago` : `${Math.floor(s / 86400)}d ago`;
};
const inline = (s) => s.replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/`([^`\n]+)`/g, "<code>$1</code>");
// Minimal markdown: headings, bold, code, and pipe tables (agents report findings as tables).
const md = (t) => {
  const lines = esc(t).split("\n"), out = [];
  for (let i = 0; i < lines.length; i++) {
    const l = lines[i];
    if (/^\s*\|.*\|\s*$/.test(l) && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1] || "")) {
      const cells = (row) => row.trim().replace(/^\||\|$/g, "").split("|").map((c) => inline(c.trim()));
      let html = `<table class="mdt"><tr>${cells(l).map((c) => `<th>${c}</th>`).join("")}</tr>`;
      i += 2;
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) { html += `<tr>${cells(lines[i]).map((c) => `<td>${c}</td>`).join("")}</tr>`; i++; }
      out.push(html + "</table>");
      i--;
      continue;
    }
    out.push(l.replace(/^### (.*)$/, "<h3>$1</h3>").replace(/^## (.*)$/, "<h2>$1</h2>").replace(/^# (.*)$/, "<h2>$1</h2>"));
  }
  return inline(out.join("\n")).replace(/<\/table>\n/g, "</table>").replace(/<\/h([23])>\n/g, "</h$1>");
};
const CFG = typeof window.BOARD_CONFIG === "object" ? window.BOARD_CONFIG : { repos: [], defaultRepo: "", ticketExample: "PROJ-123" };
const REPOS = CFG.repos;
document.getElementById("tr-repo").innerHTML = REPOS.map((r) => `<option>${r}</option>`).join("");
const SCHED = [[0, "Schedule: off"], [30, "every 30 min"], [60, "every hour"], [180, "every 3 h"], [1440, "daily"]];

const state = { data: null, open: null, runs: [], runId: null, drafts: {} };

async function api(path, opts = {}) {
  const res = await fetch(path, { ...opts, headers: { "Content-Type": "application/json", "X-Board-Token": window.BOARD_TOKEN } });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.error || `HTTP ${res.status}`);
  return body;
}

function status(a) {
  if (a.running.length) return ["running", "RUNNING"];
  if (!a.last) return ["", "IDLE"];
  return [a.last.status, a.last.status === "done" ? "IDLE · LAST OK" : a.last.status.toUpperCase()];
}

function lastBlock(a, cls = "preview") {
  if (!a.last) return `<div class="last muted">No runs yet.</div>`;
  const l = a.last;
  return `<div class="last"><div class="meta"><span>${ago(l.createdAt)}</span>${l.secs != null ? `<span>${l.secs}s</span>` : ""}
    ${l.cost != null ? `<span>$${l.cost.toFixed(2)}</span>` : ""}<span>“${esc((l.input || "").slice(0, 60))}”</span></div>
    <div class="${cls}">${md(l.preview || (l.status === "running" || l.status === "queued" ? "Working…" : "(no output)"))}</div>
    <button class="open" data-open="${a.id}">Open runs</button></div>`;
}

function saveDrafts() {
  for (const el of document.querySelectorAll("[data-draft]")) state.drafts[el.dataset.draft] = el.value;
}

function render() {
  const d = state.data;
  if (!d) return;
  saveDrafts();
  $("#stats").textContent = `${d.running}/${d.maxParallel} running · $${d.cost24h.toFixed(2)} spent in 24h`;
  const sup = d.agents.find((a) => a.id === "supervisor");
  const [sc, sl] = status(sup);
  $("#supervisor").innerHTML = `
    <div style="display:flex;flex-direction:column;gap:8px;min-width:0">
      <div class="top" style="display:flex;gap:8px;align-items:center"><span class="name"><b>${esc(sup.name)}</b></span><span class="pill ${sc}">${sl}</span></div>
      <div class="muted small">${esc(sup.about)}</div>
      <textarea data-draft="supervisor" placeholder="Ask about the other agents, e.g. 'Did the Ticket Planner's plan check the API side?'">${esc(state.drafts.supervisor || "")}</textarea>
      <div class="actions-row">
        <button class="primary" data-run="supervisor" ${sup.running.length ? "disabled" : ""}>Ask supervisor</button>
        <button data-audit="1" ${sup.running.length ? "disabled" : ""}>Audit all runs (24h)</button>
        ${schedSelect(sup)}
        <button data-open="supervisor">Open runs</button>
      </div>
    </div>
    <div style="min-width:0">${sup.last ? `<div class="muted small" style="margin-bottom:6px">Last answer · ${ago(sup.last.createdAt)}${sup.last.cost != null ? ` · $${sup.last.cost.toFixed(2)}` : ""}</div>
      <div class="preview">${md(sup.last.preview || "Working…")}${(sup.last.preview || "").length >= 280 ? "…" : ""}</div>` : `<div class="muted">No supervisor runs yet. "Audit all runs" checks what every agent did in the last 24 hours.</div>`}</div>`;

  $("#grid").innerHTML = d.agents.filter((a) => a.id !== "supervisor").map((a) => {
    const [c, l] = status(a);
    return `<section class="card agent"><div class="top"><span class="name">${esc(a.name)}</span><span class="pill ${c}">${l}</span></div>
      <div class="about">${esc(a.about)}</div>
      <textarea data-draft="${a.id}" placeholder="${esc(a.input)}">${esc(state.drafts[a.id] || "")}</textarea>
      <div class="row">
        ${a.repo ? `<select data-repo="${a.id}">${REPOS.map((r) => `<option ${state.drafts["repo:" + a.id] === r ? "selected" : ""}>${r}</option>`).join("")}</select>` : ""}
        <span class="grow"></span>
        <button class="primary" data-run="${a.id}" ${a.running.length ? "disabled" : ""}>${a.running.length ? "Running…" : "Run"}</button>
      </div>
      <div class="row">${schedSelect(a)}</div>
      ${lastBlock(a)}</section>`;
  }).join("");
}

function schedSelect(a) {
  return `<select data-sched="${a.id}" title="Run automatically">${SCHED.map(([m, t]) => `<option value="${m}" ${a.schedule === m ? "selected" : ""}>${t}</option>`).join("")}</select>`;
}

// ------------------------------------------------------------------ task runner

const STAGES = ["plan", "build", "review", "fix", "pr"];
const ACTIVE = ["queued", "setup", "planning", "building", "reviewing", "fixing", "drafting"];

function stageChain(t) {
  const done = t.stages || [];
  return `<span class="chain">${done.map((s) => `<span class="st ${s.ok === false ? "error" : s.ok ? "done" : "running"}" title="${esc(s.stage)}${s.secs != null ? " · " + s.secs + "s" : ""}">${esc(s.stage)}</span>`).join("→")}${ACTIVE.includes(t.status) ? `<span class="st running">${esc(t.status)}…</span>` : ""}</span>`;
}

function renderTasks() {
  const tasks = state.tasks || [];
  $("#tr-list").innerHTML = tasks.length ? `<table class="mdt tr-table"><tr><th>Task</th><th>Branch → targets</th><th>Status</th><th>Pipeline</th><th>Cost</th><th></th></tr>
    ${tasks.map((t) => `<tr><td>${esc(t.text.slice(0, 70))}<div class="muted small">${ago(t.createdAt)} · ${esc(t.repo)}</div></td>
      <td><code>${esc(t.branch)}</code> → ${t.targets.map((x) => `<code>${esc(x)}</code>`).join(" ")}</td>
      <td><span class="pill ${esc(t.status)}">${esc(t.status)}</span>${t.reviewClean === false && t.status === "ready" ? ` <span class="pill error" title="review still asks for changes">review open</span>` : ""}</td>
      <td>${stageChain(t)}</td><td>${t.cost ? "$" + t.cost.toFixed(2) : ""}</td>
      <td><button data-task="${esc(t.id)}">Open</button></td></tr>`).join("")}</table>`
    : `<div class="muted small">No tasks yet.</div>`;
}

// ---- new task: confirm where it goes (Fix Version popup)

function taskDialog() {
  let d = document.getElementById("task-dialog");
  if (!d) { d = document.createElement("dialog"); d.id = "task-dialog"; document.body.appendChild(d); }
  return d;
}

const relTag = (b) => ((b || "").match(/\d+\.\d+\.\d+(?:_RC\d+)?(?:_\d+\.\d+\.\d+(?:_RC\d+)?)?/) || [""])[0];

async function startTask() {
  const text = $("#tr-text").value.trim(), repo = $("#tr-repo").value;
  if (!text) return alert("Write the ticket key (and any notes) first.");
  const dlg = taskDialog();
  dlg.innerHTML = `<div class="tdlg"><h2>Where does this go?</h2><div class="muted">Reading the ticket's Fix Version…</div></div>`;
  dlg.showModal();
  let info;
  try { info = await api("/api/tasks/lookup", { method: "POST", body: JSON.stringify({ text, repo }) }); }
  catch (e) { info = { baseError: e.message, recent: [], fixVersions: [], branch: "" }; }
  renderTaskDialog(dlg, { text, repo, skipPlan: $("#tr-skip-plan").checked, info });
}

function renderTaskDialog(dlg, ctx) {
  const i = ctx.info;
  const spec = i.base ? i.base.replace(/^(release|hotfix)\//, "") : "";
  dlg.innerHTML = `<form class="tdlg" method="dialog">
    <h2>Where does ${esc(i.ticket || "this task")} go?</h2>
    ${i.summary ? `<div class="muted">${esc(i.summary)}${i.status ? " · " + esc(i.status) : ""}</div>` : ""}
    <div class="small">Fix Version on the ticket: ${(i.fixVersions || []).length ? i.fixVersions.map((v) => `<code>${esc(v)}</code>`).join(" ") : "<i>none</i>"}</div>
    ${i.baseError ? `<div class="warn small">${esc(i.baseError)}</div>` : ""}
    <label>Base (Fix Version) <input name="base" value="${esc(spec)}" placeholder="e.g. 1.4.0_RC1 or 1.4" autocomplete="off"></label>
    <div class="chips">${(i.recent || []).map((r) => `<button type="button" class="chip" data-chip="${esc(r)}">${esc(r)}</button>`).join("")}</div>
    <div class="resolved small"></div>
    <label>New branch <input name="branch" value="${esc(i.branch || "")}" placeholder="e.g. PROJ-123" autocomplete="off"></label>
    <label>PR targets <span class="muted small">comma-separated; empty = the base</span><input name="targets" autocomplete="off"></label>
    <label class="small inline"><input type="checkbox" name="skipPlan" ${ctx.skipPlan ? "checked" : ""}> Skip plan</label>
    <div class="row-end"><button type="button" data-dlg="cancel">Cancel</button>
      <button type="button" class="primary" data-dlg="ok" disabled>${ctx.skipPlan ? "Confirm" : "Confirm & plan"}</button></div>
  </form>`;
  const f = dlg.querySelector("form"), ok = dlg.querySelector('[data-dlg="ok"]'), out = dlg.querySelector(".resolved");
  let resolved = null, timer = null;
  const check = async () => {
    resolved = null; ok.disabled = true;
    const base = f.base.value.trim();
    if (!base) { out.innerHTML = `<span class="err">Choose where it goes.</span>`; return; }
    try {
      const r = await api(`/api/branches?${new URLSearchParams({ repo: ctx.repo, base, targets: f.targets.value.trim() })}`);
      const bad = [...r.base, ...r.targets].find((x) => x.error);
      if (bad) { out.innerHTML = `<span class="err">${esc(bad.spec)}: ${esc(bad.error)}</span>`; return; }
      const b = r.base[0].branch, tg = r.targets.length ? r.targets.map((x) => x.branch) : [b];
      const fv = i.fixVersions || [], tag = relTag(b);
      const mismatch = fv.length && tag && !fv.includes(tag);
      out.innerHTML = `base <code>${esc(b)}</code> → targets ${tg.map((x) => `<code>${esc(x)}</code>`).join(" ")}`
        + (mismatch ? `<div class="warn">The ticket's Fix Version is ${esc(fv.join(", "))}, but this goes to ${esc(tag)}. Fix the ticket or the target.</div>` : "");
      resolved = { base: b, targets: tg };
      ok.disabled = !f.branch.value.trim();
    } catch (e) { out.innerHTML = `<span class="err">${esc(e.message)}</span>`; }
  };
  const later = () => { clearTimeout(timer); timer = setTimeout(check, 350); };
  f.base.oninput = later; f.targets.oninput = later;
  f.branch.oninput = () => { ok.disabled = !resolved || !f.branch.value.trim(); };
  f.skipPlan.onchange = () => { ok.textContent = f.skipPlan.checked ? "Confirm" : "Confirm & plan"; };
  dlg.querySelectorAll("[data-chip]").forEach((c) => { c.onclick = () => { f.base.value = c.dataset.chip; check(); }; });
  dlg.querySelector('[data-dlg="cancel"]').onclick = () => dlg.close();
  ok.onclick = async () => {
    if (!resolved) return;
    ok.disabled = true;
    try {
      const { task } = await api("/api/tasks", { method: "POST", body: JSON.stringify({
        text: ctx.text, repo: ctx.repo, base: resolved.base, branch: f.branch.value.trim(), targets: resolved.targets,
        skipPlan: f.skipPlan.checked, fixVersions: i.fixVersions || [] }) });
      dlg.close();
      $("#tr-text").value = "";
      await refresh();
      openTask(task.id);
    } catch (e) { out.innerHTML = `<span class="err">${esc(e.message)}</span>`; ok.disabled = false; }
  };
  if (f.base.value) check(); else out.innerHTML = `<span class="err">Choose where it goes.</span>`;
}

// ---- Jira settings

async function renderJiraButton() {
  try {
    const s = await api("/api/jira");
    state.jira = s;
    const b = $("#tr-jira");
    b.textContent = s.configured ? "Jira: set up" : "Jira: not set up";
    b.classList.toggle("on", !!s.configured);
  } catch (e) { /* server down: refresh() reports it */ }
}

function openJiraDialog() {
  const cur = state.jira || {};
  const dlg = taskDialog();
  dlg.innerHTML = `<form class="tdlg" method="dialog">
    <h2>Jira</h2>
    <p class="small muted">Used to read a ticket's Fix Version and text when you start a task. Saved only on this machine,
      in ~/.config/pr-review/jira.json (chmod 600). The token is never shown again.</p>
    <label>Jira site <input name="site" value="${esc(cur.site || "")}" placeholder="your-company.atlassian.net" autocomplete="off"></label>
    <label>Your Atlassian email <input name="email" value="${esc(cur.email || "")}" placeholder="you@company.com" autocomplete="off"></label>
    <label>API token <input name="token" type="password" autocomplete="new-password"
      placeholder="${cur.hasToken ? "saved (leave empty to keep)" : "create one at id.atlassian.com → Security → API tokens"}"></label>
    <label>Test with a ticket <input name="key" placeholder="e.g. PROJ-123" autocomplete="off"></label>
    <div class="resolved small"></div>
    <div class="row-end">${cur.configured ? `<button type="button" data-dlg="remove">Remove</button><span style="flex:1"></span>` : ""}
      <button type="button" data-dlg="cancel">Close</button><button type="button" data-dlg="test">Test</button>
      <button type="button" class="primary" data-dlg="save">Save</button></div>
  </form>`;
  const f = dlg.querySelector("form"), out = dlg.querySelector(".resolved");
  const show = (html) => { out.innerHTML = html; };
  dlg.querySelector('[data-dlg="cancel"]').onclick = () => dlg.close();
  dlg.querySelector('[data-dlg="save"]').onclick = async () => {
    try {
      await api("/api/jira", { method: "POST", body: JSON.stringify({ site: f.site.value, email: f.email.value, token: f.token.value }) });
      f.token.value = ""; f.token.placeholder = "saved (leave empty to keep)";
      show(`<span class="okmsg">Saved. Type a ticket key and press Test.</span>`);
      renderJiraButton();
    } catch (e) { show(`<span class="err">${esc(e.message)}</span>`); }
  };
  dlg.querySelector('[data-dlg="test"]').onclick = async () => {
    if (!f.key.value.trim()) return show(`<span class="err">Type a ticket key to test.</span>`);
    show("Reading…");
    try {
      const i = await api("/api/jira/test", { method: "POST", body: JSON.stringify({ key: f.key.value }) });
      show(`<span class="okmsg">${esc(i.key)}: ${esc(i.summary)}</span><br>Fix Version: ${i.fixVersions.length ? i.fixVersions.map((v) => `<code>${esc(v)}</code>`).join(" ") : "<i>none</i>"} · ${esc(i.status || "")}`);
    } catch (e) { show(`<span class="err">${esc(e.message)}</span>`); }
  };
  const rm = dlg.querySelector('[data-dlg="remove"]');
  if (rm) rm.onclick = async () => {
    if (!confirm("Remove the Jira settings?")) return;
    await api("/api/jira", { method: "POST", body: JSON.stringify({ remove: true }) });
    dlg.close(); renderJiraButton();
  };
  if (!dlg.open) dlg.showModal();
}

// ---- ready to push

state.pushSel = {};

function selFor(t) {
  if (!state.pushSel[t.id]) {
    const ups = t.upstream || t.targets.map((b) => ({ branch: b, target: true }));
    state.pushSel[t.id] = { on: false, targets: new Set(ups.filter((u) => u.target && !u.conflict && !u.drags && !u.error).map((u) => u.branch)) };
  }
  return state.pushSel[t.id];
}

function readyCard(t) {
  const s = selFor(t), pr = t.pr || {};
  const commits = (t.commits || "").split("\n").filter(Boolean).length;
  const ups = (t.upstream || t.targets.map((b) => ({ branch: b, target: true }))).map((u) => {
    const note = u.error ? `<span class="err" title="${esc(u.error)}">check failed</span>`
      : u.conflict ? `<span class="warn">conflict → needs ${esc(t.branch)}_2</span>`
      : u.drags ? `<span class="warn">drags ${u.drags} other commit(s) → needs a _2 cherry-pick</span>`
      : `<span class="okmsg">clean</span>`;
    return `<label class="up"><input type="checkbox" data-up="${esc(t.id)}" value="${esc(u.branch)}" ${s.targets.has(u.branch) ? "checked" : ""}>
      <code>${esc(u.branch)}</code>${u.target ? "" : ` <span class="muted small">upstream</span>`} ${note}</label>`;
  }).join("");
  return `<div class="card ready-card"><label class="rc-head"><input type="checkbox" data-pick="${esc(t.id)}" ${s.on ? "checked" : ""}>
      <b>${esc(pr.title || t.text.slice(0, 80))}</b></label>
    <div class="muted small">${esc(t.repo)} · <code>${esc(t.branch)}</code> from <code>${esc(t.base)}</code> · ${commits} commit(s) ·
      review ${t.reviewClean === false ? `<span class="warn">still asks for changes</span>` : "clean"}${t.cost ? " · $" + t.cost.toFixed(2) : ""}</div>
    <div class="ups">${ups}</div>
    <div class="actions-row"><button data-task="${esc(t.id)}">Open (edit PR text)</button><button data-recheck="${esc(t.id)}">Recheck targets</button>
      <button data-discard="${esc(t.id)}">Discard</button></div></div>`;
}

function renderReady() {
  const ready = (state.tasks || []).filter((t) => t.status === "ready");
  const box = $("#ready-push");
  if (!ready.length) { box.innerHTML = ""; return; }
  box.innerHTML = `<h2 class="section-title">Ready to push (${ready.length}) <span class="muted small">tick tasks and targets, then push. Nothing has left your machine yet.</span>
      <button class="primary" id="push-selected">Push selected</button></h2>
    <div class="ready-cards">${ready.map(readyCard).join("")}</div>`;
}

async function pushSelected() {
  const plan = (state.tasks || []).filter((t) => t.status === "ready" && state.pushSel[t.id]?.on)
    .map((t) => ({ t, targets: [...state.pushSel[t.id].targets] }));
  if (!plan.length) return alert("Tick at least one task.");
  const empty = plan.find((p) => !p.targets.length);
  if (empty) return alert(`Tick at least one target for ${empty.t.branch}.`);
  const risky = plan.flatMap((p) => (p.t.upstream || []).filter((u) => p.targets.includes(u.branch) && (u.conflict || u.drags))
    .map((u) => `${p.t.branch} → ${u.branch}`));
  const list = plan.map((p) => `${p.t.branch} → ${p.targets.join(", ")}`).join("\n");
  if (!confirm(`Push and open these PRs? This is visible to the team.\n\n${list}${risky.length ? `\n\nWarning, these conflict or drag other commits:\n${risky.join("\n")}` : ""}`)) return;
  const failed = [];
  for (const p of plan) {
    try {
      await api(`/api/tasks/${p.t.id}/push`, { method: "POST", body: JSON.stringify({ title: p.t.pr?.title, description: p.t.pr?.description, targets: p.targets }) });
      delete state.pushSel[p.t.id];
    } catch (e) { failed.push(`${p.t.branch}: ${e.message}`); }
  }
  if (failed.length) alert("Some pushes failed:\n" + failed.join("\n"));
  refresh();
}

async function taskOpOn(tid, op, body = {}) {
  try {
    await api(`/api/tasks/${tid}/${op}`, { method: "POST", body: JSON.stringify(body) });
    refresh();
  } catch (e) { alert(e.message); }
}

async function openTask(tid) {
  state.open = null;
  state.task = tid;
  $("#drawer").classList.remove("hidden");
  $("#layout").classList.add("with-drawer");
  $("#run-list").innerHTML = "";
  await loadTask();
}

async function loadTask() {
  if (!state.task) return;
  const t = await api(`/api/tasks/${state.task}`);
  $("#drawer-title").textContent = `Task ${t.branch} · ${t.status}`;
  const view = $("#run-view");
  const keep = {};
  view.querySelectorAll("[data-keep]").forEach((el) => { keep[el.dataset.keep] = el.value; });
  const stages = (t.stages || []).map((s, i) => `<details ${i === t.stages.length - 1 ? "open" : ""}><summary><span class="pill ${s.ok === false ? "error" : s.ok ? "done" : "running"}">${esc(s.stage)}</span>
      <span class="muted small">${esc(s.model || "")}${s.secs != null ? " · " + s.secs + "s" : ""}${s.cost != null ? " · $" + s.cost.toFixed(2) : ""}</span></summary>
      <div class="txt">${md(s.output || "Working…")}</div></details>`).join("");
  let action = "";
  if (ACTIVE.includes(t.status) && t.status !== "queued") {
    action = `<div class="followup"><div class="actions-row"><button class="danger" data-task-op="stop">Stop</button>
      <span class="muted small">Stops the running stage; Retry continues later.</span></div></div>`;
  } else if (t.status === "plan-ready") {
    action = `<div class="followup"><div class="muted small">The plan is above. Answer its questions and add notes, then approve, or ask for changes.</div>
      <textarea data-keep="planAnswer" placeholder="Answers to the plan's questions, notes, or what should change…">${esc(keep.planAnswer || "")}</textarea>
      <div class="actions-row"><button class="primary" data-task-op="approve">Approve plan & build</button><button data-task-op="revise">Revise plan</button>
      <button data-task-op="discard">Discard</button></div></div>`;
  } else if (t.status === "needs-input") {
    action = `<div class="followup"><div class="muted small">The implementer needs answers before writing code (questions are in the build stage above).</div>
      <textarea data-keep="answer" placeholder="Answer every question…">${esc(keep.answer || "")}</textarea><button class="primary" data-task-op="answer">Send answers and continue</button></div>`;
  } else if (t.status === "ready" || t.status === "pushed") {
    const pr = t.pr || {};
    action = `<div class="followup"><div><b>Commits</b><pre>${esc(t.commits || "")}</pre></div>
      <input data-keep="title" value="${esc(keep.title ?? pr.title ?? "")}" placeholder="PR title">
      <textarea data-keep="desc" rows="14">${esc(keep.desc ?? pr.description ?? "")}</textarea>
      <input data-keep="targets" value="${esc(keep.targets ?? t.targets.join(", "))}" placeholder="targets, comma-separated">
      <div class="muted small">Worktree: <code>${esc(t.worktree || "")}</code></div>
      ${(t.prs || []).map((p) => `<div>${p.ok ? `✅ <a href="${esc(p.url)}" target="_blank">${esc(p.target)}</a>` : `❌ ${esc(p.target)}: ${esc(p.error)}`}</div>`).join("")}
      <div class="actions-row"><button data-task-op="pr">Save PR text</button><button class="primary" data-task-op="push">${t.status === "pushed" ? "Open PR(s) for these targets" : "Push branch + create PR(s)"}</button>
      ${t.status === "ready" ? `<button data-task-op="discard">Discard</button>` : ""}</div></div>`;
  } else if (t.status === "failed") {
    action = `<div class="followup"><div class="error-text">${esc(t.error || "")}</div><div class="actions-row">
      <button class="primary" data-task-op="retry">Retry</button><button data-task-op="discard">Discard</button></div></div>`;
  }
  view.innerHTML = `<div class="run-meta"><span class="pill ${esc(t.status)}">${esc(t.status)}</span><span>${esc(t.repo)}</span>
      <span>${esc(t.base)} → ${esc(t.branch)}</span>${t.cost ? `<span>$${t.cost.toFixed(2)}</span>` : ""}<span class="muted">${esc(t.id)}</span></div>
    <div class="turn you"><div class="who">task</div><div class="txt">${md(t.text)}</div></div>${stages}${action}`;
}

async function taskOp(op) {
  const v = (k) => $(`#run-view [data-keep="${k}"]`)?.value || "";
  const body = op === "answer" ? { text: v("answer") }
    : op === "approve" || op === "revise" ? { text: v("planAnswer") }
    : op === "pr" ? { title: v("title"), description: v("desc") }
    : op === "push" ? { title: v("title"), description: v("desc"), targets: v("targets").split(",") } : {};
  if (op === "revise" && !v("planAnswer").trim()) return alert("Write what should change in the plan.");
  if (op === "stop" && !confirm("Stop this task now?")) return;
  if (op === "push" && !confirm(`Push branch and open PR(s) to ${v("targets")}? This is visible to the team.`)) return;
  if (op === "discard" && !confirm("Remove the worktree and the local branch?")) return;
  try {
    await api(`/api/tasks/${state.task}/${op}`, { method: "POST", body: JSON.stringify(body) });
    $("#run-view").innerHTML = "";
    await loadTask();
    refresh();
  } catch (e) { alert(e.message); }
}

async function refresh() {
  try {
    state.data = await api("/api/agents");
    render();
    state.tasks = (await api("/api/tasks")).tasks;
    renderTasks();
    renderReady();
    if (!state.jira) renderJiraButton();
    if (state.task && !document.activeElement?.dataset?.keep) await loadTask();
    if (state.open) await loadRuns(false);
  } catch (e) {
    $("#stats").textContent = "Server unreachable: " + e.message;
  }
}

async function run(aid, extra = {}) {
  saveDrafts();
  const text = aid === "supervisor" && extra.audit ? "" : (state.drafts[aid] || "").trim();
  try {
    const { run } = await api(`/api/agents/${aid}/run`, { method: "POST", body: JSON.stringify({ text, repo: state.drafts["repo:" + aid], ...extra }) });
    state.drafts[aid] = "";
    await refresh();
    openDrawer(aid, run.id);
  } catch (e) {
    alert(e.message);
  }
}

// ------------------------------------------------------------------ drawer

async function openDrawer(aid, runId = null) {
  state.task = null;
  state.open = aid;
  state.runId = runId;
  const a = state.data.agents.find((x) => x.id === aid);
  $("#drawer-title").textContent = a ? a.name : aid;
  $("#drawer").classList.remove("hidden");
  $("#layout").classList.add("with-drawer");
  await loadRuns(true);
}

function closeDrawer() {
  state.open = null;
  state.task = null;
  $("#drawer").classList.add("hidden");
  $("#layout").classList.remove("with-drawer");
}

async function loadRuns(pickFirst) {
  const { runs } = await api(`/api/agents/${state.open}/runs`);
  state.runs = runs;
  if (pickFirst && !state.runId && runs.length) state.runId = runs[0].id;
  $("#run-list").innerHTML = runs.map((r) => `<div class="run-item ${r.id === state.runId ? "active" : ""}" data-run-id="${r.id}">
    <span class="pill ${esc(r.status)}">${esc(r.status)}</span><div class="when">${ago(r.createdAt)}</div>
    <div>${esc((r.input || "").slice(0, 50))}</div></div>`).join("") || `<div class="muted small" style="padding:10px">No runs.</div>`;
  renderRun();
}

function renderRun() {
  const r = state.runs.find((x) => x.id === state.runId);
  const view = $("#run-view");
  const draft = view.querySelector("textarea")?.value || "";
  if (!r) { view.innerHTML = `<div class="muted">Pick a run.</div>`; return; }
  const live = r.status === "running" || r.status === "queued";
  const thread = (r.thread || []).map((t) => `<div class="turn ${t.role === "you" ? "you" : ""}"><div class="who">${t.role === "you" ? "you" : esc(r.name)}</div>
    <div class="txt">${md(t.text || "")}</div></div>`).join("");
  view.innerHTML = `<div class="run-meta"><span class="pill ${esc(r.status)}">${esc(r.status)}</span><span>${esc(r.repo || "")}</span>
      <span>started ${ago(r.startedAt || r.createdAt)}</span>${r.secs != null ? `<span>${r.secs}s</span>` : ""}${r.turns != null ? `<span>${r.turns} turns</span>` : ""}
      ${r.cost != null ? `<span>$${r.cost.toFixed(2)}</span>` : ""}<span class="muted">${esc(r.id)}</span></div>
    ${thread}${live ? `<div class="turn"><div class="who">${esc(r.name)}</div><div class="txt muted">Working… (refreshes every 4 s)</div></div>` : ""}
    ${r.session && !live ? `<div class="followup"><textarea placeholder="Follow up in the same session…">${esc(draft)}</textarea>
      <button class="primary" data-followup="${r.id}">Continue</button></div>` : ""}`;
}

async function followup(rid) {
  const text = $("#run-view textarea").value.trim();
  if (!text) return;
  const r = state.runs.find((x) => x.id === rid);
  try {
    const { run } = await api(`/api/agents/${state.open}/run`, { method: "POST", body: JSON.stringify({ text, repo: r.repo, followupOf: rid }) });
    state.runId = run.id;
    await loadRuns(false);
    refresh();
  } catch (e) {
    alert(e.message);
  }
}

// ------------------------------------------------------------------ events

document.addEventListener("click", (ev) => {
  const t = ev.target.closest("button,[data-run-id]");
  if (!t) return;
  if (t.dataset.run) return run(t.dataset.run);
  if (t.dataset.audit) return run("supervisor", { audit: true });
  if (t.dataset.open) return openDrawer(t.dataset.open);
  if (t.dataset.runId) { state.runId = t.dataset.runId; loadRuns(false); return; }
  if (t.dataset.followup) return followup(t.dataset.followup);
  if (t.dataset.task) return openTask(t.dataset.task);
  if (t.dataset.taskOp) return taskOp(t.dataset.taskOp);
  if (t.id === "tr-start") return startTask();
  if (t.id === "push-selected") return pushSelected();
  if (t.id === "tr-jira") return openJiraDialog();
  if (t.dataset.recheck) return taskOpOn(t.dataset.recheck, "upstream");
  if (t.dataset.discard) { if (confirm("Remove the worktree and the local branch?")) taskOpOn(t.dataset.discard, "discard"); return; }
  if (t.id === "drawer-close") return closeDrawer();
  if (t.id === "btn-refresh") return refresh();
});

document.addEventListener("change", async (ev) => {
  const t = ev.target;
  if (t.dataset.pick) { state.pushSel[t.dataset.pick].on = t.checked; return; }
  if (t.dataset.up) { const s = state.pushSel[t.dataset.up]; t.checked ? s.targets.add(t.value) : s.targets.delete(t.value); return; }
  if (t.dataset.repo) state.drafts["repo:" + t.dataset.repo] = t.value;
  if (t.dataset.sched) {
    const minutes = +t.value;
    if (minutes && !confirm(`Run "${t.dataset.sched}" automatically ${t.selectedOptions[0].text}? Each run costs API usage.`)) { refresh(); return; }
    try { await api(`/api/agents/${t.dataset.sched}/schedule`, { method: "POST", body: JSON.stringify({ minutes }) }); } catch (e) { alert(e.message); }
    refresh();
  }
});

document.addEventListener("input", (ev) => { if (ev.target.dataset.draft) state.drafts[ev.target.dataset.draft] = ev.target.value; });



refresh();
setInterval(() => {
  const a = document.activeElement;
  if (a?.dataset?.draft || a?.dataset?.keep || a?.id?.startsWith("tr-")) { if (state.open) loadRuns(false); return; }  // don't re-render under the cursor
  refresh();
}, 4000);
