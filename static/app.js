/**
 * PR Review Board. Created by Siddharta. MIT License, see LICENSE.
 */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const ago = (t) => {
  const s = Math.max(0, Date.now() / 1000 - t);
  return s < 60 ? "just now" : s < 3600 ? `${Math.floor(s / 60)}m ago` : s < 86400 ? `${Math.floor(s / 3600)}h ago` : `${Math.floor(s / 86400)}d ago`;
};

const state = {
  board: null,     // {prs: [...]}
  detail: null,    // /api/pr response
  repo: null, id: null,
  anchor: null,    // {file, line}
  notesInline: true,
  pollTimer: null,
};

async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: { "Content-Type": "application/json", "X-Board-Token": window.BOARD_TOKEN, ...(opts.headers || {}) },
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok && res.status !== 409) throw new Error(body.error || `HTTP ${res.status}`);
  return { status: res.status, body };
}

// ------------------------------------------------------------------ routing

function parseHash() {
  const h = location.hash.replace(/^#/, "");
  let m = h.match(/^pr-(\d+)$/);
  if (m) return { repo: window.BOARD_CONFIG.defaultRepo, id: +m[1] };
  m = h.match(/^([\w-]+)\/(\d+)$/);
  if (m) return { repo: m[1], id: +m[2] };
  return null;
}

async function route() {
  const r = parseHash();
  clearInterval(state.pollTimer);
  if (!r) {
    state.detail = null; state.repo = state.id = null;
    renderPanel();
    return renderBoard();
  }
  state.repo = r.repo; state.id = r.id; state.anchor = null;
  $("#content").innerHTML = `<div class="muted">Loading ${esc(r.repo)} #${r.id}… (first load fetches and diffs the branch)</div>`;
  renderTabs();
  try {
    const { body } = await api(`/api/pr/${r.repo}/${r.id}`);
    if (parseHash()?.id !== r.id) return;
    state.detail = body;
    renderDetail();
    renderPanel();
    state.pollTimer = setInterval(poll, 5000);
  } catch (e) {
    $("#content").innerHTML = `<div class="card"><div class="head err">Could not load PR: ${esc(e.message)}</div></div>`;
  }
}

// ------------------------------------------------------------------ board + tabs

async function loadBoard(force = false) {
  if (state.approving) return;  // a refresh mid-approval would bring back the PRs being approved
  try {
    const { body } = await api(`/api/board${force ? "?force=1" : ""}`);
    state.board = body;
  } catch (e) {
    state.board = { prs: [], error: e.message };
  }
  renderTabs();
  const al = document.getElementById("agents-link");
  if (al) al.innerHTML = `← Agents${state.board?.readyTasks ? ` <span class="badge new" title="tasks ready to push">${state.board.readyTasks} to push</span>` : ""}`;
  if (!parseHash()) renderBoard();
}

function aiBadge(ai) {
  if (!ai) return "";
  if (ai.state === "running") return `<span class="ai running" title="AI ${esc(ai.kind)} in progress">AI reviewing…</span>`;
  if (ai.state === "off") return `<span class="ai pending" title="${esc(ai.why || "")}">AI off</span>`;
  if (ai.state === "pending") return `<span class="ai pending" title="Not reviewed at this commit yet">AI queued</span>`;
  if (ai.state === "error") return `<span class="ai error" title="${esc(ai.why || "Review failed, see the PR panel")}">AI failed</span>`;
  const counts = Object.entries(ai.counts || {}).map(([k, n]) => `${n} ${k}`).join(", ");
  const via = ai.copiedFrom ? ` ↺#${ai.copiedFrom}` : ai.deltaOf ? ` Δ#${ai.deltaOf}` : "";
  const label = (ai.findings ? `AI: ${ai.findings} (${counts})` : "AI: clean") + via;
  return `<span class="ai done ${esc(ai.worst || "clean")}" title="${esc(ai.verdict || "")}">${esc(label)}</span>`;
}

// One verdict per PR: safe only when the AI asks for no closer look, CI passed and the PR is not a draft.
function reReviewButton(p) {
  const ai = p.ai;
  if (!ai || !["pending", "error", "done"].includes(ai.state)) return "";
  const label = ai.state === "pending" ? "▶ Review now" : "↻ Re-review";
  return `<button class="re-review" data-repo="${esc(p.repo)}" data-id="${p.id}" data-group="${esc(p.group || "")}"
    data-done="${ai.state === "done" ? 1 : ""}"
    title="Run the automatic AI review of this commit now (uses tokens; posted to Bitbucket when AI comments is on)">${label}</button>`;
}

async function reReview(btn) {
  if (btn.dataset.done && !confirm(`#${btn.dataset.id} already has an AI review of this commit. Run a fresh one `
      + "(uses tokens) and post it to Bitbucket again when AI comments is on?")) return;
  btn.disabled = true;
  btn.textContent = "Starting…";
  try {
    const { status } = await api("/api/review", { method: "POST",
      body: JSON.stringify({ repo: btn.dataset.repo, pr: +btn.dataset.id, group: btn.dataset.group, auto: true }) });
    btn.textContent = status === 409 ? "Already running" : "Reviewing…";
  } catch (e) {
    btn.disabled = false;
    btn.textContent = "↻ Re-review";
    alert(`Could not start the review: ${e.message}`);
    return;
  }
  setTimeout(() => loadBoard(), 1500);
}

function safety(p) {
  const ai = p.ai;
  if (ai?.state === "off") return { level: "unknown", label: "Safe? review it yourself", reasons: [ai.why] };
  if (!ai || ai.state === "pending") return { level: "unknown", label: "Safe? not checked yet", reasons: ["AI has not reviewed this commit yet"] };
  if (ai.state === "running") return { level: "unknown", label: "Safe? AI reviewing", reasons: ["AI review in progress"] };
  if (ai.state === "error") return { level: "unsafe", label: "Not safe: AI failed", reasons: ["AI review failed, check the PR yourself"] };
  const reasons = [];
  if (ai.human?.kind !== "ready-to-approve") reasons.push(`AI: ${ai.human?.why || "needs a closer look"}`);
  if (p.ci === "failed") reasons.push("CI failed");
  else if (p.ci !== "successful") reasons.push(`CI not green yet (${p.ci || "unknown"})`);
  if (p.draft) reasons.push("PR is a draft");
  if (reasons.length) return { level: "unsafe", label: "✗ Not safe to approve", reasons };
  return { level: "safe", label: "✓ Safe to approve", reasons: [`AI: ${ai.human.why}`, "CI passed"] };
}

function safetyBadge(p) {
  const s = safety(p);
  return `<span class="safe-badge ${s.level}" title="${esc(s.reasons.join("\n"))}">${esc(s.label)}</span>`;
}

function safetyBanner(p) {
  const s = safety(p);
  const mine = p.myState === "approved" ? ` <span class="small muted">(you already approved)</span>` : "";
  return `<div class="safe-banner ${s.level}"><div class="safe-title">${esc(s.label)}${mine}</div>
    <ul>${s.reasons.map((r) => `<li>${esc(r)}</li>`).join("")}</ul>
    <div class="small muted">${state.board?.autoApprove ? "Auto approve is ON: a safe PR is approved automatically (never merged)."
      : "AI advice only. You still decide and approve yourself."}</div></div>`;
}

async function toggleAuto(field) {
  const now = !!{ enabled: state.board?.auto, post_comments: state.board?.autoComment, auto_approve: state.board?.autoApprove,
    teams_notify: state.board?.teamsOn }[field];
  if (field === "teams_notify" && !state.board?.teams) {
    alert("No Teams webhook saved. Put the Workflows webhook URL on one line in ~/.config/pr-review/teams_webhook "
      + "(chmod 600), then turn this on.");
    return;
  }
  if (field === "auto_approve" && state.board && !("autoApprove" in state.board)) {
    alert("The running server is older than this page and does not know auto approve. Stop it and run ./start.sh again.");
    return;
  }
  if (field === "post_comments" && !now && !confirm("Post AI review comments on Bitbucket from your account automatically?")) return;
  if (field === "auto_approve" && !now && !confirm("Approve on Bitbucket from your account, automatically, every PR shown as \"Safe to approve\" " +
      "(AI ready-to-approve with no blocker/major, CI green, not a draft)? It never merges. Needs Auto AI review ON.")) return;
  const { body: saved } = await api("/api/autoreview", { method: "POST", body: JSON.stringify({ [field]: !now }) });
  if (!(field in saved)) alert("The server did not save this setting. Restart it with ./start.sh.");
  loadBoard();
}

async function openEmailDialog() {
  const { body: cur } = await api("/api/email");
  let dlg = document.getElementById("email-dialog");
  if (!dlg) { dlg = document.createElement("dialog"); dlg.id = "email-dialog"; document.body.appendChild(dlg); }
  const v = (k, d = "") => esc(cur[k] || d);
  dlg.innerHTML = `
    <form method="dialog" class="email-form">
      <h2>Email notifications</h2>
      <p class="small muted">Sent when a PR needs your check, is ready for your approval, or its AI review keeps failing.</p>
      <label>Send notifications to <span class="muted">(comma-separated for several)</span>
        <input name="to" type="text" required value="${v("to")}" placeholder="you@example.com"></label>
      <fieldset><legend>Sending account (SMTP)</legend>
        <label>SMTP server <input name="smtp_url" required value="${v("smtp_url", "smtps://smtp.gmail.com:465")}"></label>
        <label>SMTP user <input name="user" required value="${v("user")}" placeholder="sender@gmail.com" autocomplete="off"></label>
        <label>App password <input name="password" type="password" autocomplete="new-password"
          placeholder="${cur.hasPassword ? "saved (leave empty to keep)" : "16-character app password"}"></label>
        <label>From address <input name="from" required value="${v("from")}" placeholder="sender@gmail.com"></label>
        <p class="small muted">Gmail: use an App Password (Google Account → Security → 2-Step Verification → App passwords),
          not your normal password. Saved only on this machine in ~/.config/pr-review/email.json (chmod 600).</p>
      </fieldset>
      <div class="email-msg small"></div>
      <div class="email-actions">
        ${cur.configured ? `<button value="remove" class="danger" type="button" data-act="remove">Remove</button>` : ""}
        <span style="flex:1"></span>
        <button type="button" data-act="cancel">Close</button>
        <button type="button" data-act="test" ${cur.configured ? "" : "disabled"}>Send test email</button>
        <button type="button" data-act="save" class="ok">Save</button>
      </div>
    </form>`;
  const form = dlg.querySelector("form"), msg = dlg.querySelector(".email-msg");
  const show = (t, bad) => { msg.textContent = t; msg.className = "email-msg small " + (bad ? "err" : "okmsg"); };
  dlg.querySelector('[data-act="cancel"]').onclick = () => dlg.close();
  dlg.querySelector('[data-act="save"]').onclick = async () => {
    const data = Object.fromEntries(new FormData(form));
    const res = await fetch("/api/email", { method: "POST", headers: { "Content-Type": "application/json", "X-Board-Token": window.BOARD_TOKEN }, body: JSON.stringify(data) });
    const out = await res.json().catch(() => ({}));
    if (!res.ok) return show(out.error || `HTTP ${res.status}`, true);
    show("Saved. Press “Send test email” to check it.");
    dlg.querySelector('[data-act="test"]').disabled = false;
    form.password.value = ""; form.password.placeholder = "saved (leave empty to keep)";
    loadBoard();
  };
  dlg.querySelector('[data-act="test"]').onclick = async () => {
    show("Sending…");
    const res = await fetch("/api/email/test", { method: "POST", headers: { "Content-Type": "application/json", "X-Board-Token": window.BOARD_TOKEN }, body: "{}" });
    const out = await res.json().catch(() => ({}));
    res.ok ? show("Test email sent. Check the inbox (and spam).") : show(out.error || `HTTP ${res.status}`, true);
  };
  const rm = dlg.querySelector('[data-act="remove"]');
  if (rm) rm.onclick = async () => {
    if (!confirm("Remove the email settings? Notifications stop until you set them up again.")) return;
    await api("/api/email", { method: "POST", body: JSON.stringify({ remove: true }) });
    dlg.close(); loadBoard();
  };
  dlg.showModal();
}

function renderTabs() {
  const prs = state.board?.prs || [];
  $("#tabs").innerHTML = prs.map((p) => {
    const active = p.repo === state.repo && p.id === state.id ? " active" : "";
    const short = p.repo === window.BOARD_CONFIG.defaultRepo ? "" : p.repo.split("-")[0] + " ";
    return `<a class="tab${active}" href="#${p.repo}/${p.id}" title="${esc(p.title)}"><span class="dot ${esc(p.ci)}"></span>${esc(short)}#${p.id}${p.ai?.state === "running" ? " ⟳" : p.ai?.worst === "blocker" || p.ai?.worst === "major" ? " !" : ""}</a>`;
  }).join("");
}

function isReady(p) {
  return safety(p).level === "safe" && p.myState !== "approved";
}

function readySection(ready) {
  if (!ready.length) return "";
  const rows = ready.map((p) => `
    <label class="card board-item ready-item">
      <input type="checkbox" class="ready-pick" data-repo="${esc(p.repo)}" data-id="${p.id}">
      <div><div class="t">#${p.id} ${esc(p.title)}</div>
      <div class="m">${esc(p.repo)} · ${esc(p.author)} · ${esc(p.source)} → ${esc(p.dest)}</div>
      <div class="m why">AI: ${esc(p.ai.human.why)}</div></div>
      <div class="r">${safetyBadge(p)}${aiBadge(p.ai)}${reReviewButton(p)}<span class="ci ${esc(p.ci)}">${esc(p.ci)}</span>
        <a href="#${p.repo}/${p.id}" class="small">open</a></div>
    </label>`).join("");
  return `
    <div class="ready-head"><h2>Ready to approve <span class="muted small">(AI found nothing that needs a closer look; you still decide)</span></h2>
      <span><button id="ready-all" class="link">select all</button>
      <button id="ready-approve" class="ok" disabled>Approve selected</button></span></div>
    <div class="board-list ready-list">${rows}</div>
    <h2>Other PRs</h2>`;
}

async function approveSelected() {
  const picks = [...document.querySelectorAll(".ready-pick:checked")].map((c) => ({ repo: c.dataset.repo, id: +c.dataset.id }));
  if (!picks.length) return;
  const list = picks.map((p) => `${p.repo} #${p.id}`).join("\n");
  if (!confirm(`Approve these ${picks.length} PR(s) on Bitbucket as you?\n\n${list}\n\nDid you read each AI summary?`)) return;
  state.approving = true;
  $("#ready-approve").disabled = true;
  $("#ready-approve").textContent = "Approving…";
  const byRepo = {};
  for (const p of picks) (byRepo[p.repo] ||= []).push(p.id);
  const failed = [];
  for (const [repo, ids] of Object.entries(byRepo)) {
    try {
      const { body } = await api("/api/actions", { method: "POST", body: JSON.stringify({ repo, prs: ids, action: "approve", requireSafe: true }) });
      for (const r of body.results || []) {
        if (!r.ok) { failed.push(`${repo} #${r.pr}: ${r.detail}`); continue; }
        const p = (state.board?.prs || []).find((x) => x.repo === repo && x.id === r.pr);
        if (p) p.myState = "approved";  // leave "Ready to approve" now, without waiting for Bitbucket's list to catch up
      }
    } catch (e) { failed.push(`${repo}: ${e.message} (refresh to see whether it was approved)`); }
  }
  state.approving = false;
  if (!parseHash()) renderBoard();
  if (failed.length) alert("Some PRs were not approved (each one is re-checked on Bitbucket right before approving):\n" + failed.join("\n"));
  loadBoard(true);
}

const hhmmss = (t) => t ? new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "never";

function checkedText(b) {
  const recent = (b.changes || []).filter((c) => Date.now() / 1000 - c.at < 600);
  const last = recent.length ? ` · <span class="small" title="${esc(recent.map((c) => `${hhmmss(c.at)} ${c.text}`).join("\n"))}">latest change ${esc(hhmmss(recent[0].at))}: ${esc(recent[0].text)}</span>` : "";
  return `checked ${esc(hhmmss(b.checkedAt))}, watching for updates every ${b.watchEvery || 30}s (↻ re-checks now)${last}`;
}

function renderBoard() {
  const b = state.board;
  if (!b) { $("#content").innerHTML = `<div class="muted">Loading PRs waiting for your review…</div>`; return; }
  const ready = (b.prs || []).filter(isReady);
  const prs = (b.prs || []).filter((p) => !isReady(p));
  const rows = prs.map((p) => `
    <a class="card board-item" href="#${p.repo}/${p.id}">
      <span class="dot ${esc(p.ci)}" style="width:9px;height:9px;border-radius:50%;display:inline-block"></span>
      <div><div class="t">#${p.id} ${esc(p.title)}</div>
      <div class="m">${esc(p.repo)} · ${esc(p.author)} · ${esc(p.source)} → ${esc(p.dest)} · updated ${esc(p.updated.slice(0, 10))}</div></div>
      <div class="r">${p.draft ? `<span class="badge grey">draft</span>` : ""}${safetyBadge(p)}${aiBadge(p.ai)}${reReviewButton(p)}<span class="ci ${esc(p.ci)}">${esc(p.ci)}</span>${p.myState ? `<span class="badge new">${esc(p.myState)}</span>` : ""}</div>
    </a>`).join("");
  $("#content").innerHTML = `
    <div class="pr-head"><h1>Waiting for your review</h1>
      <div class="sub">Open PRs where you are a reviewer · ${checkedText(b)} ·
        <button id="btn-auto" class="auto-toggle ${b.auto ? "on" : "off"}" title="Review every new PR / new commit automatically">Auto AI review: ${b.auto ? "ON" : "OFF"}</button>
        <button id="btn-auto-comment" class="auto-toggle ${b.autoComment ? "on" : "off"}" title="Post the AI review as Bitbucket comments (summary + inline on added lines)">AI comments: ${b.autoComment ? "ON" : "OFF"}</button>
        <button id="btn-auto-approve" class="auto-toggle ${b.autoApprove ? "on" : "off"}" title="Approve (never merge) every PR shown as Safe to approve, once per commit">Auto approve if safe: ${b.autoApprove ? "ON" : "OFF"}</button>
        <button id="btn-teams" class="auto-toggle ${b.teams && b.teamsOn ? "on" : "off"}" title="Post review results and auto-approvals to the Teams channel of your Workflows webhook">Teams: ${!b.teams ? "not set up" : b.teamsOn ? "ON" : "OFF"}</button>
        <button id="btn-email" class="auto-toggle ${b.email ? "on" : "off"}" title="Where AI review notifications are emailed">Email: ${b.email ? "set up" : "not set up"}</button>${b.error ? ` · <span class="err">${esc(b.error)}</span>` : ""}</div></div>
    <div class="ai-settings">
      <label class="model-pick" title="Claude model for AI reviews and Ask agent. A commit already reviewed is not reviewed again; use Re-run review">AI review model
        <select id="review-model">${modelOptions(b.reviewModel)}</select></label>
      ${limitButton(b.usage)}
    </div>
    ${limitBanner(b.usage)}
    ${readySection(ready)}
    <div class="board-list">${rows || `<div class="muted">${ready.length ? "Nothing else waiting." : "Nothing waiting. Open any PR by number above."}</div>`}</div>`;
  const pickCount = () => { const n = document.querySelectorAll(".ready-pick:checked").length;
    const btn = $("#ready-approve"); if (btn) { btn.disabled = !n; btn.textContent = n ? `Approve selected (${n})` : "Approve selected"; } };
  for (const c of document.querySelectorAll(".ready-pick")) c.onchange = pickCount;
  if ($("#ready-all")) $("#ready-all").onclick = (e) => { e.preventDefault();
    const all = [...document.querySelectorAll(".ready-pick")]; const on = all.some((c) => !c.checked);
    all.forEach((c) => { c.checked = on; }); pickCount(); };
  if ($("#ready-approve")) $("#ready-approve").onclick = (e) => { e.preventDefault(); approveSelected(); };
  $("#btn-auto").onclick = (e) => { e.preventDefault(); toggleAuto("enabled"); };
  $("#btn-auto-comment").onclick = (e) => { e.preventDefault(); toggleAuto("post_comments"); };
  $("#btn-auto-approve").onclick = (e) => { e.preventDefault(); toggleAuto("auto_approve"); };
  $("#btn-email").onclick = (e) => { e.preventDefault(); openEmailDialog(); };
  $("#btn-teams").onclick = (e) => { e.preventDefault(); toggleAuto("teams_notify"); };
  $("#review-model").onchange = (e) => setReviewModel(e.target.value);
  for (const b of document.querySelectorAll(".re-review")) b.onclick = (e) => { e.preventDefault(); e.stopPropagation(); reReview(b); };
  if ($("#btn-limit")) $("#btn-limit").onclick = (e) => { e.preventDefault(); openLimitDialog(); };
}

const REVIEW_MODELS = [["", "Claude Code default"], ["opus", "Opus (deepest, slowest)"], ["sonnet", "Sonnet (balanced)"],
  ["haiku", "Haiku (fastest, cheapest)"]];

function modelOptions(current) {
  const list = REVIEW_MODELS.some(([v]) => v === (current || "")) ? REVIEW_MODELS : [...REVIEW_MODELS, [current, current]];
  return list.map(([v, label]) => `<option value="${esc(v)}" ${v === (current || "") ? "selected" : ""}>${esc(label)}</option>`).join("");
}

const fmtTokens = (n) => n >= 1e6 ? `${(n / 1e6).toFixed(n >= 1e7 ? 0 : 1)}M` : n >= 1e3 ? `${Math.round(n / 1e3)}k` : String(n || 0);

function limitButton(u) {
  if (!u) return "";
  const cls = !u.enabled ? "off" : u.over ? "warn" : "on";
  const text = u.enabled ? `${u.pct}% of ${fmtTokens(u.weekly_tokens)} this week` : `OFF · ${fmtTokens(u.used)} used this week`;
  return `<button id="btn-limit" class="auto-toggle ${cls}" title="Weekly token limit for this board's Claude runs">Token limit: ${esc(text)}</button>`;
}

function limitBanner(u) {
  if (!u || !u.paused) return "";
  return `<div class="limit-banner">Auto AI review is paused: ${u.pct}% of the weekly token limit is used
    (${fmtTokens(u.used)} of ${fmtTokens(u.weekly_tokens)}, limit at ${u.threshold_pct}%). It resumes by itself when usage over the
    last 7 days drops below ${u.threshold_pct}%. Raise the limit or turn it off under <b>Token limit</b> to resume now.</div>`;
}

async function openLimitDialog() {
  const { body: u } = await api("/api/usage");
  let dlg = document.getElementById("limit-dialog");
  if (!dlg) { dlg = document.createElement("dialog"); dlg.id = "limit-dialog"; document.body.appendChild(dlg); }
  const rows = Object.entries(u.bySource || {}).map(([k, s]) =>
    `<tr><td>${esc(k)}</td><td>${s.runs}</td><td>${fmtTokens(s.tokens)}</td><td>$${s.cost}</td></tr>`).join("")
    || `<tr><td colspan="4" class="muted">No Claude runs in the last 7 days.</td></tr>`;
  dlg.innerHTML = `
    <form method="dialog" class="email-form limit-form">
      <h2>Weekly token limit</h2>
      <p class="small muted">Counts the tokens of every Claude run this board starts (AI reviews, Ask agent, agents, Task Runner,
        Jira lookups) over the last 7 days: input + cache writes + output. Other Claude Code use on your account is not counted.</p>
      <label class="check"><input type="checkbox" name="enabled" ${u.enabled ? "checked" : ""}> Use the token limit</label>
      <label>Weekly token budget <input name="weekly_tokens" type="number" min="10000" step="100000" required value="${u.weekly_tokens}"></label>
      <label>Pause Auto AI review at (% of budget) <input name="threshold_pct" type="number" min="1" max="100" required value="${u.threshold_pct}"></label>
      <p class="small">Used this week: <b>${fmtTokens(u.used)}</b> (${u.pct}% of budget), ${u.runs} runs, about $${u.cost}.
        Cache reads, not counted: ${fmtTokens(u.cacheRead)}.</p>
      <table class="limit-table"><tr><th>Source</th><th>Runs</th><th>Tokens</th><th>Cost</th></tr>${rows}</table>
      <p class="small muted">When the limit is reached, Auto AI review turns off and scheduled agents are skipped. Buttons you press
        yourself still work. Auto AI review turns back on once usage drops below the limit.</p>
      <div class="email-actions"><span class="form-msg small err" style="flex:1"></span>
        <button value="cancel" formnovalidate>Close</button><button id="limit-save" value="default">Save</button></div>
    </form>`;
  const form = dlg.querySelector("form");
  dlg.querySelector("#limit-save").onclick = async (e) => {
    e.preventDefault();
    if (!form.reportValidity()) return;
    const data = { enabled: form.enabled.checked, weekly_tokens: +form.weekly_tokens.value, threshold_pct: +form.threshold_pct.value };
    const res = await fetch("/api/usage", { method: "POST", headers: { "Content-Type": "application/json", "X-Board-Token": window.BOARD_TOKEN }, body: JSON.stringify(data) });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) { dlg.querySelector(".form-msg").textContent = body.error || `HTTP ${res.status}`; return; }
    dlg.close();
    loadBoard();
  };
  dlg.showModal();
}

async function setReviewModel(model) {
  const { body: saved } = await api("/api/autoreview", { method: "POST", body: JSON.stringify({ review_model: model }) });
  if (!("review_model" in saved)) alert("The server did not save the model. Restart it with ./start.sh.");
  loadBoard();
}

// ------------------------------------------------------------------ diff rendering

function findingsFor(path) {
  if (!state.notesInline) return [];
  const f = state.detail?.review?.findings || [];
  return f.filter((x) => path.endsWith(x.path) || x.path.endsWith(path));
}

function rowHtml(r, path, notes) {
  const cls = r.t === "+" ? "add" : r.t === "-" ? "del" : "";
  const line = r.n ?? "";
  const anchored = state.anchor && state.anchor.file === path && state.anchor.line === r.n ? " anchored" : "";
  let html = `<tr class="${cls}${anchored}" data-file="${esc(path)}" data-line="${line}">
    <td class="num">${r.o ?? ""}</td><td class="num">${line}</td><td class="sign">${r.t === " " ? "" : r.t}</td><td class="code">${esc(r.x)}</td></tr>`;
  if (r.n != null) {
    for (const n of notes.filter((x) => x.line === r.n)) {
      html += `<tr class="note"><td colspan="4"><div class="note-box ${esc(n.sev)}"><span class="sev">${esc(n.sev)}</span>${esc(n.text)}</div></td></tr>`;
    }
  }
  return html;
}

function diffTable(rows, path, context = 3) {
  const notes = findingsFor(path);
  const noteLines = new Set(notes.map((n) => n.line));
  const keep = new Array(rows.length).fill(context < 0);
  if (context >= 0) {
    rows.forEach((r, i) => {
      if (r.t !== " " || noteLines.has(r.n)) {
        for (let k = Math.max(0, i - context); k <= Math.min(rows.length - 1, i + context); k++) keep[k] = true;
      }
    });
  }
  let html = "", skipped = 0;
  rows.forEach((r, i) => {
    if (!keep[i]) { skipped++; return; }
    if (skipped) { html += `<tr class="gap"><td colspan="4">⋯ ${skipped} unchanged line${skipped > 1 ? "s" : ""}</td></tr>`; skipped = 0; }
    html += rowHtml(r, path, notes);
  });
  if (skipped) html += `<tr class="gap"><td colspan="4">⋯ ${skipped} unchanged line${skipped > 1 ? "s" : ""}</td></tr>`;
  return `<table class="diff">${html}</table>`;
}

// ------------------------------------------------------------------ detail page

function card(key, title, badges, hint, bodyHtml, open = false, empty = false) {
  if (empty) {
    return `<section class="card empty" data-key="${key}"><div class="head"><span class="title">${esc(title)}</span>
      <span class="badge grey">NONE IN THIS PR</span></div></section>`;
  }
  return `<section class="card${open ? " open" : ""}" data-key="${key}"><div class="head"><span class="chev">›</span>
    <span class="title">${esc(title)}</span>${badges}<span class="hint">${esc(hint)}</span></div>
    <div class="body">${bodyHtml}</div></section>`;
}

function fileList(files) {
  return files.map((f) => {
    const notes = findingsFor(f.path).length;
    return `<div class="file" data-path="${esc(f.path)}"><div class="fhead"><span class="fstatus">${esc(f.status)}</span>
      <span>${esc(f.path)}</span><span class="plus">+${f.plus}</span><span class="minus">−${f.minus}</span>
      ${notes ? `<span class="badge" style="border-color:var(--warn);color:var(--warn);background:var(--warn-soft)">${notes} note${notes > 1 ? "s" : ""}</span>` : ""}</div>
      <div class="fbody" data-lazy="1"></div></div>`;
  }).join("");
}

function methodCard(m, depth) {
  const st = m.status === "NEW" ? "new" : "changed";
  const notes = findingsFor(m.path).filter((n) => n.line >= m.start && n.line <= m.end).length;
  return `<div class="mcard ${st}" data-mid="${esc(m.id)}"><div class="mhead">
      <span class="chev">›</span><span class="badge ${st === "new" ? "new" : ""}">${esc(m.status)}</span>
      <span class="mname">${esc(m.cls)}.${esc(m.name)}()</span><span class="mloc">${esc(m.path.split("/").pop())}:${m.sigStart}</span>
      <span class="mright">${notes ? `<span class="badge" style="border-color:var(--warn);color:var(--warn);background:var(--warn-soft)">${notes} note${notes > 1 ? "s" : ""}</span>` : ""}
      ${m.tested ? `<span class="tested" title="A test changed in this PR calls this method name">✓ test</span>` : ""}
      <span class="plus">+${m.plus}</span>${m.minus ? `<span class="minus">−${m.minus}</span>` : ""}</span></div>
    <div class="mbody" data-lazy="1"></div></div>`;
}

function chainHtml(node, methods, depth = 0) {
  const m = methods[node.id];
  return `<div class="node${depth ? "" : " root"}">${methodCard(m, depth)}${node.children.map((c) => chainHtml(c, methods, depth + 1)).join("")}</div>`;
}

function renderDetail() {
  const d = state.detail, pr = d.pr;
  const bySection = {};
  for (const f of d.files) (bySection[f.section] ||= []).push(f);
  const methods = Object.fromEntries(d.flow.methods.map((m) => [m.id, m]));
  const sum = (fs, k) => fs.reduce((a, f) => a + f[k], 0);
  const approved = pr.approvals.length ? `approved by ${esc(pr.approvals.join(", "))}` : "no approvals yet";

  let html = `<div class="pr-head"><h1>#${pr.id} ${esc(pr.title)}</h1>
    <div class="sub"><span>${esc(pr.repo)}</span><span>${esc(pr.author)}</span>
    <span><code>${esc(pr.source)}</code> → ${pr.siblings.map((s) => `<code>${esc(s.dest)}</code> (#${s.id})`).join(", ")}</span>
    <span>head <code>${esc(pr.sha.slice(0, 10))}</code></span><span>${approved}</span>
    <a href="${esc(pr.url)}" target="_blank" rel="noopener">Open in Bitbucket ↗</a></div></div>
    <div id="sha-banner" class="banner hidden"></div>`;

  const self = pr.siblings.find((s) => s.id === pr.id);
  html += safetyBanner({ ...pr, ai: d.ai, ci: self?.ci });
  html += reviewCard();

  for (const s of d.sections) {
    const fs = bySection[s.key] || [];
    if (s.key === "logic") {
      const n = d.flow.methods.length, c = d.flow.chains.length;
      const badges = `<span class="badge">${n} CHANGED</span><span class="badge grey">${c} CALL CHAIN${c === 1 ? "" : "S"}</span>
        <span class="plus">+${sum(fs, "plus")}</span>${sum(fs, "minus") ? `<span class="minus">−${sum(fs, "minus")}</span>` : ""}`;
      if (!fs.length) { html += card(s.key, s.title, "", s.hint, "", false, true); continue; }
      const chains = d.flow.chains.map((ch, i) => {
        const root = methods[ch.id];
        return `<div class="chain"><div class="chain-label">CHAIN ${i + 1} OF ${c} · ${esc(root.route || `${root.cls}.${root.name}()`)}</div>${chainHtml(ch, methods)}</div>`;
      }).join("");
      const body = `<div class="flow-tools">
          <label><input type="checkbox" id="notes-inline" ${state.notesInline ? "checked" : ""}> Review notes inline</label>
          <span class="spacer"></span><button data-act="expand">Expand all diffs</button><button data-act="collapse">Collapse all</button></div>
        <div class="legend"><span class="badge">CHANGED</span> method edited · <span class="badge new">NEW</span> method added ·
          <span class="tested">✓ test</span> a test changed in this PR calls it. Each indent reads "calls".
          Methods outside the diff are not shown. Files: ${fs.map((f) => esc(f.path.split("/").pop())).join(", ")}</div>
        ${chains || `<div class="muted">No method bodies changed (fields, imports or signatures only). See the files below.</div>`}
        <details style="margin-top:12px"><summary class="muted">All ${fs.length} logic files</summary>${fileList(fs)}</details>`;
      html += card(s.key, s.title, badges, s.hint, body, true);
      continue;
    }
    if (!fs.length) { html += card(s.key, s.title, "", s.hint, "", false, true); continue; }
    const badges = `<span class="badge">${fs.length} FILE${fs.length > 1 ? "S" : ""}</span>
      <span class="plus">+${sum(fs, "plus")}</span>${sum(fs, "minus") ? `<span class="minus">−${sum(fs, "minus")}</span>` : ""}`;
    html += card(s.key, s.title, badges, s.hint, fileList(fs));
  }
  $("#content").innerHTML = html;
  renderTabs();
}

function mdLite(text) {
  return esc(text)
    .replace(/^### (.*)$/gm, "<h3>$1</h3>").replace(/^## (.*)$/gm, "<h2>$1</h2>")
    .replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/`([^`\n]+)`/g, "<code>$1</code>");
}

function reviewCard() {
  const r = state.detail.review, pr = state.detail.pr;
  if (!r) {
    return `<section class="card" data-key="review"><div class="head"><span class="title">Agent review</span>
      <span class="badge grey">NOT RUN</span><span class="hint">Press "Re-run review" to have the agent review this head commit.</span></div></section>`;
  }
  const stale = r.sha !== pr.sha ? `<span class="badge" style="border-color:var(--warn);color:var(--warn);background:var(--warn-soft)">OLDER COMMIT ${esc(r.sha.slice(0, 8))}</span>` : "";
  const counts = {};
  for (const f of r.findings) counts[f.sev] = (counts[f.sev] || 0) + 1;
  const badges = `<span class="badge">${r.findings.length} FINDING${r.findings.length === 1 ? "" : "S"}</span>${stale}
    ${Object.entries(counts).map(([k, v]) => `<span class="badge grey">${v} ${esc(k)}</span>`).join("")}`;
  return card("review", "Agent review", badges, `reviewed ${ago(r.at)}`, `<div class="review-text">${mdLite(r.text)}</div>`, false);
}

// ------------------------------------------------------------------ panel

function renderPanel() {
  const d = state.detail;
  const job = d?.job;
  const st = $("#agent-state");
  st.textContent = job ? `${job.kind.toUpperCase()} · WORKING` : "IDLE";
  st.className = "pill" + (job ? " working" : "");
  const msgs = d?.chat?.messages || [];
  const chat = $("#chat");
  const atBottom = chat.scrollHeight - chat.scrollTop - chat.clientHeight < 40;
  chat.innerHTML = !d ? `<div class="muted small">Open a PR to talk to the agent.</div>`
    : msgs.length ? msgs.map((m) => `<div class="msg ${esc(m.role)} ${esc(m.status)}"><div class="meta"><span>${esc(m.role)} · ${esc(m.status)}</span><span>${ago(m.at)}</span></div>
      <div class="body">${esc(m.text)}</div></div>`).join("")
      : `<div class="muted small">No messages yet. Ask a question or run a review.</div>`;
  if (atBottom) chat.scrollTop = chat.scrollHeight;

  const sibs = d?.pr?.siblings || [];
  const ticked = new Set([...document.querySelectorAll("#applies input:checked")].map((i) => +i.value));
  const first = !$("#applies").dataset.group || $("#applies").dataset.group !== d?.pr?.group;
  $("#applies").dataset.group = d?.pr?.group || "";
  $("#applies").innerHTML = sibs.length ? `<div class="muted small">APPLIES TO</div>` + sibs.map((s) => `
    <label><input type="checkbox" value="${s.id}" ${(first ? s.id === d.pr.id : ticked.has(s.id)) ? "checked" : ""}>
    #${s.id} → ${esc(s.dest)} <span class="ci ${esc(s.ci)}">${esc(s.ci)}</span>${s.myState ? ` <span class="small muted">(${esc(s.myState)})</span>` : ""}</label>`).join("") : "";

  const a = state.anchor;
  $("#anchor").classList.toggle("hidden", !a);
  if (a) $("#anchor").innerHTML = `<span>Inline on <code>${esc(a.file.split("/").pop())}:${a.line}</code> (#${state.id})</span><button id="anchor-clear">clear</button>`;
  for (const b of document.querySelectorAll(".actions button")) b.disabled = !d || (!!job && (b.id === "btn-ask" || b.id === "btn-review"));
}

async function poll() {
  if (!state.detail) return;
  try {
    const { body } = await api(`/api/state/${state.repo}/${state.id}`);
    const d = state.detail;
    const reviewChanged = JSON.stringify(body.review?.at) !== JSON.stringify(d.review?.at);
    const aiChanged = JSON.stringify(body.ai) !== JSON.stringify(d.ai);
    d.chat = body.chat; d.job = body.job; d.ai = body.ai;
    if (reviewChanged || aiChanged) {
      d.review = body.review;
      const open = [...document.querySelectorAll(".card.open")].map((c) => c.dataset.key);
      renderDetail();
      for (const k of open) document.querySelector(`.card[data-key="${k}"]`)?.classList.add("open");
    }
    if (body.sha !== d.pr.sha) {
      const b = $("#sha-banner");
      b.classList.remove("hidden");
      b.innerHTML = `New commit ${esc(body.sha.slice(0, 8))} pushed. <a href="#" id="reload-pr">Reload the diff</a>`;
    }
    renderPanel();
  } catch (_) { /* transient; next poll retries */ }
}

// ------------------------------------------------------------------ actions

function selectedPrs() {
  return [...document.querySelectorAll("#applies input:checked")].map((i) => +i.value);
}

function say(text, status = "done") {
  state.detail.chat.messages.push({ role: "board", text, status, at: Date.now() / 1000 });
  renderPanel();
}

async function agent(kind) {
  const d = state.detail; if (!d) return;
  const text = $("#input").value.trim();
  if (kind === "ask" && !text) return say("Type a question first.", "error");
  const { status } = await api(`/api/${kind}`, { method: "POST", body: JSON.stringify({ repo: d.pr.repo, pr: d.pr.id, group: d.pr.group, text }) });
  if (status === 409) return say("The agent is already working on this PR; wait for it to finish.", "error");
  if (kind === "ask") $("#input").value = "";
  d.job = { kind, started: Date.now() / 1000 };
  renderPanel();
  setTimeout(poll, 800);
}

async function act(action) {
  const d = state.detail; if (!d) return;
  const prs = selectedPrs();
  if (!prs.length) return say("Tick at least one PR under Applies to.", "error");
  const text = $("#input").value.trim();
  const list = prs.map((p) => "#" + p).join(", ");
  if (action === "comment" && !text) return say("Write the comment in the box first.", "error");
  if (action === "request-changes" && !confirm(`Request changes on ${list}${text ? " and post your comment" : ""}?`)) return;
  if (action === "approve" && !confirm(`Approve ${list}${text ? " and post your comment" : ""}?`)) return;
  if (action === "approve-merge" && !confirm(`Approve AND MERGE ${list} into ${prs.map((p) => d.pr.siblings.find((s) => s.id === p)?.dest).join(", ")}?\n\nMerging cannot be undone. The source branch is kept.`)) return;
  const payload = { repo: d.pr.repo, prs, action, text, group: d.pr.group };
  if (action === "comment" && state.anchor) Object.assign(payload, { file: state.anchor.file, line: state.anchor.line, anchorPr: d.pr.id });
  for (const b of document.querySelectorAll(".actions button")) b.disabled = true;
  try {
    const { body } = await api("/api/actions", { method: "POST", body: JSON.stringify(payload) });
    if (body.results.every((r) => r.ok)) { $("#input").value = ""; state.anchor = null; }
    await poll();
    loadBoard(true);
  } catch (e) {
    say(`${action} failed: ${e.message}`, "error");
  } finally {
    renderPanel();
  }
}

// ------------------------------------------------------------------ events

document.addEventListener("click", (ev) => {
  const t = ev.target;
  const head = t.closest(".card > .head");
  if (head && !t.closest("input,button,a")) { head.parentElement.classList.toggle("open"); return; }
  const fhead = t.closest(".file > .fhead");
  if (fhead) {
    const file = fhead.parentElement, body = file.querySelector(".fbody");
    if (body.dataset.lazy) {
      const f = state.detail.files.find((x) => x.path === file.dataset.path);
      body.innerHTML = f.binary ? `<div class="muted" style="padding:8px">Binary file</div>` : diffTable(f.rows, f.path);
      delete body.dataset.lazy;
    }
    file.classList.toggle("open");
    return;
  }
  const mhead = t.closest(".mcard > .mhead");
  if (mhead) { toggleMethod(mhead.parentElement); return; }
  const num = t.closest("table.diff td.num");
  if (num) {
    const tr = num.parentElement;
    if (tr.dataset.line) {
      state.anchor = { file: tr.dataset.file, line: +tr.dataset.line };
      document.querySelectorAll("tr.anchored").forEach((r) => r.classList.remove("anchored"));
      tr.classList.add("anchored");
      renderPanel();
      $("#input").focus();
    }
    return;
  }
  if (t.id === "anchor-clear") { state.anchor = null; document.querySelectorAll("tr.anchored").forEach((r) => r.classList.remove("anchored")); renderPanel(); return; }
  if (t.id === "reload-pr") { ev.preventDefault(); api(`/api/pr/${state.repo}/${state.id}?force=1`).then(route); return; }
  if (t.dataset.act === "expand") { document.querySelectorAll(".mcard").forEach((m) => toggleMethod(m, true)); return; }
  if (t.dataset.act === "collapse") { document.querySelectorAll(".mcard.open,.file.open").forEach((m) => m.classList.remove("open")); return; }
});

function toggleMethod(card, force) {
  const body = card.querySelector(".mbody");
  if (body.dataset.lazy) {
    const m = state.detail.flow.methods.find((x) => x.id === card.dataset.mid);
    body.innerHTML = diffTable(m.rows, m.path, -1);
    delete body.dataset.lazy;
  }
  card.classList.toggle("open", force);
}

document.addEventListener("change", (ev) => {
  if (ev.target.id === "notes-inline") {
    state.notesInline = ev.target.checked;
    const open = [...document.querySelectorAll(".card.open")].map((c) => c.dataset.key);
    renderDetail();
    for (const k of open) document.querySelector(`.card[data-key="${k}"]`)?.classList.add("open");
  }
});

$("#btn-ask").onclick = () => agent("ask");
$("#btn-review").onclick = () => agent("review");
$("#btn-comment").onclick = () => act("comment");
$("#btn-changes").onclick = () => act("request-changes");
$("#btn-approve").onclick = () => act("approve");
$("#btn-merge").onclick = () => act("approve-merge");
$("#btn-refresh").onclick = () => loadBoard(true);
$("#open-form").onsubmit = (ev) => {
  ev.preventDefault();
  const id = $("#open-id").value.replace(/\D/g, "");
  if (id) location.hash = `${$("#open-repo").value}/${id}`;
};
$("#input").addEventListener("keydown", (ev) => { if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) agent("ask"); });

function setPanelHidden(hidden) {
  document.getElementById("app").classList.toggle("panel-hidden", hidden);
  const btn = document.getElementById("panel-toggle");
  // Inside the panel's top-right corner while it is open; in the top bar while it is hidden, so it can be reopened.
  if (hidden) document.querySelector(".topbar").prepend(btn);
  else document.querySelector(".panel-head").append(btn);
  const label = hidden ? "Show reviewer panel" : "Hide reviewer panel";
  btn.title = label;
  btn.setAttribute("aria-label", label);
  btn.setAttribute("aria-expanded", String(!hidden));
  try { localStorage.setItem("prPanelHidden", hidden ? "1" : "0"); } catch (e) {}
}
document.getElementById("panel-toggle").addEventListener("click", () =>
  setPanelHidden(!document.getElementById("app").classList.contains("panel-hidden")));
let panelHiddenSaved = false;
try { panelHiddenSaved = localStorage.getItem("prPanelHidden") === "1"; } catch (e) {}
setPanelHidden(panelHiddenSaved);

$("#open-repo").innerHTML = window.BOARD_CONFIG.repos.map((r) => `<option>${esc(r)}</option>`).join("");
window.addEventListener("hashchange", route);
loadBoard(true);  // a page reload re-checks every PR on Bitbucket, including Safe to approve
setInterval(() => loadBoard(), 15000);
route();
