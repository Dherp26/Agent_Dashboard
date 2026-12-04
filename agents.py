# PR Review Board. Created by Siddharta. MIT License, see LICENSE.
"""Agent dashboard: named headless Claude agents, their runs, and a supervisor that audits them.

Every agent is a `claude -p` call with a fixed read-only tool allowlist. Agents never push,
merge, comment or create tickets: those stay behind the human buttons on the review page.
Runs are stored as JSON under data/agents/<agent>/runs/ so the supervisor can read them.
"""
import json
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path

import usage

import config

DATA = Path(__file__).parent / "data"
AGENTS_DIR = DATA / "agents"
MAX_PARALLEL = 3
RUN_TIMEOUT = 1800

GIT_READ = [f"Bash({p}git {c}:*)" for p in ("", "rtk ")
            for c in ("diff", "show", "log", "grep", "merge-base", "ls-remote", "branch", "status", "rev-parse", "fetch")]
READ = ["Read", "Grep", "Glob"]
JIRA_READ = [f"mcp__claude_ai_Atlassian_Rovo__{t}" for t in
             ("getJiraIssue", "search", "searchJiraIssuesUsingJql", "getJiraIssueRemoteIssueLinks",
              "getConfluencePage", "getAccessibleAtlassianResources")]
RULES = ("Read-only: never edit files, commit, push, merge, or post anything to Bitbucket or Jira. "
         "Verify claims against the code before stating them, cite file:line, and say plainly when something "
         "could not be checked. No customer PII in the answer. The working tree is whatever branch the user has "
         "checked out: start the answer with the branch you read (`git rev-parse --abbrev-ref HEAD`), or use "
         "`git show origin/<branch>:<path>` when the question is about a specific branch.")

# id -> definition. `prompt` gets the user's input text and the repo name.
AGENTS = {
    "pr-triage": {
        "name": "PR Triage",
        "about": "Ranks the PRs waiting for your review: size, risk, which ones share a branch, what to read first.",
        "input": "Optional focus, e.g. 'only one repo' or 'which one is riskiest?'",
        "repo": True, "tools": READ + GIT_READ, "board": True,
        "prompt": lambda text, repo, ctx: (
            "You triage the Bitbucket PRs waiting for the user's review. Open PRs (JSON):\n"
            f"{ctx}\n\nFor each PR, inspect the change locally with `git fetch origin <source> <dest>` then "
            "`git diff --stat origin/<dest>...origin/<source>` and read the riskiest files. Group PRs that share a "
            "source branch (one change, several targets; review the lowest target). Output a table ordered by "
            "suggested review order: PR, repo, size, risk (high/medium/low) with the reason, and what to look at first. "
            f"{RULES}\nUser focus: {text or '(none)'}"),
    },
    "jira-planner": {
        "name": "Jira Planner",
        "about": "Reads a Jira ticket and drafts the implementation plan. Never writes code.",
        "input": f"Ticket key, e.g. {config.TICKET_EXAMPLE}, plus any notes",
        "repo": True, "tools": READ + GIT_READ + JIRA_READ,
        "prompt": lambda text, repo, ctx: (
            "Plan this ticket: fetch it with the Atlassian tools, find the affected modules, then write the plan with "
            "affected files, a checklist, edge cases and open questions. Do not comment on the ticket and do not write code. Use the repo rules in CLAUDE.md / AGENTS.md / .claude/rules. "
            f"{RULES}\nTicket and notes: {text}"),
    },
    "prepush": {
        "name": "Pre-push Checker",
        "about": "Checks a branch against the repo rules and reviews it before you push. Reports only, never pushes.",
        "input": f"Branch name and its PR target, e.g. '{config.TICKET_EXAMPLE} -> main'",
        "repo": True, "tools": READ + GIT_READ,
        "prompt": lambda text, repo, ctx: (
            "Check the branch below against the repo rules (CLAUDE.md, AGENTS.md, .claude/rules/ if present), using "
            "`git fetch origin` and `git diff origin/<target>...origin/<branch>` instead of the working tree. Then review "
            "the same diff for correctness: behaviour changes, null handling, N+1 or unbounded queries, API contract "
            "changes, missing tests. Report violations and findings as `file:line — defect — failure scenario — severity`. "
            f"Do not commit or push. {RULES}\nBranch: {text}"),
    },
    "upstream-status": {
        "name": "Upstream Status",
        "about": "Shows which release branches are missing commits from the branch below them. Never creates or merges PRs.",
        "input": "Optional: a branch or ticket to trace",
        "repo": True, "tools": READ + GIT_READ,
        "prompt": lambda text, repo, ctx: (
            "Report the upstream propagation state of this repo. List the release, hotfix and main branches on origin "
            "(`git ls-remote --heads origin`), order them oldest to newest, and for each hop count the commits of the "
            "older branch missing from the newer one (`git log --oneline --no-merges <newer>..<older>`), with the "
            "ticket keys in their messages. Output: chain table (hop, missing commit count, tickets) and what a human "
            "should do next. Never create, approve, "
            f"merge or decline a PR, never tag. {RULES}\nFocus: {text or '(whole chain)'}"),
    },
    "tech-debt": {
        "name": "Tech-debt Drafter",
        "about": "Turns a smell you found into a ready-to-paste tech-debt ticket with verified file:line. Does not create it.",
        "input": "Describe the debt (and file:line if you have it)",
        "repo": True, "tools": READ + GIT_READ,
        "prompt": lambda text, repo, ctx: (
            "Draft a tech-debt ticket with these sections: Context, Debt, Location, Why it's debt, Proposed fix, "
            "Acceptance, plus a summary line `Tech debt: ...`. "
            "Confirm every location with Grep/Read; never invent one. Do NOT create the Jira issue: output the draft "
            f"only. {RULES}\nDebt: {text}"),
    },
    "explorer": {
        "name": "Code Explorer",
        "about": "Answers questions about how the backend works, with file:line evidence.",
        "input": "Your question",
        "repo": True, "tools": READ + GIT_READ,
        "prompt": lambda text, repo, ctx: (
            "Answer the question about this codebase. Read .knowledge/README.md first if it exists, then the code. "
            f"Give the answer first, then the evidence. {RULES}\nQuestion: {text}"),
    },
}

SUPERVISOR = {
    "name": "Supervisor",
    "about": "Main agent. Reads every agent's runs and the PR review chats, checks their work, and answers questions about them.",
    "tools": READ + GIT_READ,
}

_lock = threading.Lock()
_running = {}          # run id -> {"agent", "started"}
_slots = threading.Semaphore(MAX_PARALLEL)
_schedules = {}        # agent id -> minutes (persisted)


def _agent_dir(aid):
    d = AGENTS_DIR / aid / "runs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _save_run(run):
    (_agent_dir(run["agent"]) / f"{run['id']}.json").write_text(json.dumps(run, indent=1))


def load_runs(aid, limit=30):
    files = sorted(_agent_dir(aid).glob("*.json"), reverse=True)[:limit]
    out = []
    for f in files:
        try:
            out.append(json.loads(f.read_text()))
        except ValueError:
            continue
    return out


def get_run(aid, rid):
    if not re.fullmatch(r"[\w-]+", rid):
        return None
    f = _agent_dir(aid) / f"{rid}.json"
    return json.loads(f.read_text()) if f.exists() else None


def _claude(prompt, cwd, tools, session=None, add_dirs=()):
    cmd = ["claude", "-p", prompt, "--output-format", "json", "--allowedTools", *tools]
    for d in add_dirs:
        cmd += ["--add-dir", str(d)]
    cmd += ["--resume", session] if session else ["--session-id", str(uuid.uuid4())]
    started = time.time()
    p = subprocess.run(cmd, cwd=str(cwd), capture_output=True, timeout=RUN_TIMEOUT)
    out = p.stdout.decode(errors="replace")
    try:
        res = json.loads(out)
    except ValueError:
        return {"ok": False, "text": (out or p.stderr.decode(errors="replace"))[-4000:], "secs": time.time() - started}
    usage.record("agent", res)
    return {"ok": not res.get("is_error"), "text": res.get("result") or res.get("error") or out,
            "session": res.get("session_id"), "cost": res.get("total_cost_usd"), "turns": res.get("num_turns"),
            "secs": round(time.time() - started)}


def start_run(aid, text, repo, repos, ctx_fn=None, followup_of=None):
    """Start a run in the background. Returns the run dict, or raises ValueError."""
    sup = aid == "supervisor"
    spec = SUPERVISOR if sup else AGENTS.get(aid)
    if not spec:
        raise ValueError(f"unknown agent {aid}")
    with _lock:
        if any(r["agent"] == aid for r in _running.values()):
            raise ValueError(f"{spec['name']} is already running")
    session, history = None, []
    if followup_of:
        prev = get_run(aid, followup_of)
        if not prev or not prev.get("session"):
            raise ValueError("cannot continue that run (no session)")
        session, history = prev["session"], prev.get("thread", [])
    repo = repo if repo in repos else config.DEFAULT_REPO
    rid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    run = {"id": rid, "agent": aid, "name": spec["name"], "input": text, "repo": repo, "status": "queued",
           "createdAt": time.time(), "followupOf": followup_of, "thread": history + [{"role": "you", "text": text}]}
    _save_run(run)
    with _lock:
        _running[rid] = {"agent": aid, "started": time.time()}

    def work():
        with _slots:
            run["status"] = "running"
            run["startedAt"] = time.time()
            _save_run(run)
            try:
                if session:
                    prompt = text
                elif sup:
                    prompt = supervisor_prompt(text)
                else:
                    ctx = ctx_fn() if (ctx_fn and spec.get("board")) else ""
                    prompt = spec["prompt"](text, repo, ctx)
                res = _claude(prompt, repos[repo], spec["tools"], session,
                              add_dirs=[AGENTS_DIR, DATA / "chat", DATA / "reviews"] if sup else [])
                run.update(status="done" if res["ok"] else "error", output=res["text"], session=res.get("session") or session,
                           cost=res.get("cost"), turns=res.get("turns"), secs=res.get("secs"))
            except Exception as e:  # noqa: BLE001 - shown on the card
                run.update(status="error", output=f"{type(e).__name__}: {e}")
            run["endedAt"] = time.time()
            run["thread"].append({"role": "agent", "text": run.get("output", "")})
            _save_run(run)
            with _lock:
                _running.pop(rid, None)

    threading.Thread(target=work, daemon=True).start()
    return run


def supervisor_prompt(question):
    index = []
    for aid, spec in AGENTS.items():
        for r in load_runs(aid, 8):
            index.append(f"- {spec['name']} run {r['id']} [{r['status']}] input={r.get('input', '')[:80]!r} "
                         f"file={_agent_dir(aid) / (r['id'] + '.json')}")
    for f in sorted((DATA / "reviews").glob("*.json"), reverse=True)[:10]:
        index.append(f"- PR review file {f}")
    for f in sorted((DATA / "chat").glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:10]:
        index.append(f"- PR review chat {f}")
    return (
        "You are the supervisor of a set of read-only engineering agents working on these repos: "
        + ", ".join(f"{n} ({d})" for n, d in config.REPOS.items()) + ". Their runs are JSON files: `input` is what "
        "they were asked, `output` what they answered, `status`/`cost`/`secs` how it went. Recent runs:\n"
        + ("\n".join(index) or "(no runs yet)") +
        "\n\nWhen auditing a run: did it answer what was asked; are its file:line claims real (open the code and "
        "check a sample); did it stay read-only; did it fail, time out, or hallucinate; what should the human do "
        "next. Be specific and name the run id. " + RULES + "\n\nRequest: " + question)


AUDIT_REQUEST = ("Audit every agent run from the last 24 hours (and the latest PR reviews). Output a table: run id, "
                 "agent, verdict (OK / WEAK / WRONG / FAILED), one-line reason. Then list the concrete follow-ups, "
                 "most important first.")


def state(schedules):
    agents = []
    with _lock:
        running = dict(_running)
    for aid, spec in list(AGENTS.items()) + [("supervisor", SUPERVISOR)]:
        runs = load_runs(aid, 1)
        last = runs[0] if runs else None
        agents.append({
            "id": aid, "name": spec["name"], "about": spec["about"], "input": spec.get("input", "Ask the supervisor"),
            "repo": spec.get("repo", False), "running": [rid for rid, r in running.items() if r["agent"] == aid],
            "schedule": schedules.get(aid, 0),
            "last": {k: last.get(k) for k in ("id", "status", "input", "createdAt", "endedAt", "cost", "secs")}
            | {"preview": (last.get("output") or "")[:280]} if last else None,
        })
    total = sum((r.get("cost") or 0) for aid in list(AGENTS) + ["supervisor"] for r in load_runs(aid, 200)
                if (r.get("createdAt") or 0) > time.time() - 86400)
    return {"agents": agents, "maxParallel": MAX_PARALLEL, "running": len(running), "cost24h": round(total, 2)}


def load_schedules():
    f = AGENTS_DIR / "schedules.json"
    return json.loads(f.read_text()) if f.exists() else {}


def save_schedules(s):
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    (AGENTS_DIR / "schedules.json").write_text(json.dumps(s))


def scheduler_loop(repos, ctx_fn, log):
    """Fire scheduled agents. Schedules default to off; minimum interval 30 minutes."""
    boot = time.time()
    last_fire = {}
    while True:
        time.sleep(30)
        for aid, minutes in load_schedules().items():
            if not minutes:
                continue
            if time.time() - last_fire.get(aid, boot) < minutes * 60:
                continue
            last_fire[aid] = time.time()
            if usage.status()["over"]:
                log(f"scheduled run skipped: {aid}: weekly token limit reached")
                continue
            text = AUDIT_REQUEST if aid == "supervisor" else ""
            try:
                start_run(aid, text, config.DEFAULT_REPO, repos, ctx_fn)
                log(f"scheduled run started: {aid}")
            except ValueError as e:
                log(f"scheduled run skipped: {aid}: {e}")
