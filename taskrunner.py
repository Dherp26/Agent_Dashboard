# PR Review Board. Created by Siddharta. MIT License, see LICENSE.
"""Task Runner: one task in, a tested and independently reviewed local branch plus a PR draft out.

Pipeline, every stage a headless `claude -p` call recorded on the task:
  setup   git worktree <WT_ROOT>/<repo>__<branch> on a new branch from origin/<base>
  build   implementer session: reads the ticket, writes code + tests, runs tools/javatest.sh,
          commits locally. Stops with NEEDS_INPUT when the requirements are unclear.
  review  fresh read-only session (another model) reviews origin/<base>...HEAD
  fix     implementer session resumed with the findings, then review again (FIX_ROUNDS max)
  pr      implementer session drafts the PR title and description from the repo template
  ready   waits for the human. Push and PR creation only happen from the dashboard button.
"""
import json
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

import usage

import config
import jira

HOME = Path.home()
ROOT = Path(__file__).parent
TASKS_DIR = ROOT / "data" / "tasks"
WT_ROOT = config.WORKTREE_ROOT
JAVATEST = ROOT / "tools" / "javatest.sh"
BUILD_MODEL = "opus"
REVIEW_MODEL = "sonnet"
FIX_ROUNDS = 2
STAGE_TIMEOUT = 3600
TASK_SLOTS = 1  # javac of the whole repo is heavy; one task at a time

GIT_CMDS_READ = ("diff", "show", "log", "grep", "merge-base", "status", "rev-parse", "branch", "ls-files")
GIT_CMDS_WRITE = ("add", "commit", "restore", "rm", "mv")
READ = ["Read", "Grep", "Glob"]
JIRA_READ = [f"mcp__claude_ai_Atlassian_Rovo__{t}" for t in
             ("getJiraIssue", "search", "searchJiraIssuesUsingJql", "getConfluencePage",
              "getAccessibleAtlassianResources")]


JIRA_CLOUD_ID = config.JIRA_CLOUD_ID or config.JIRA_SITE
JIRA_HINT = f", cloudId {JIRA_CLOUD_ID}" if JIRA_CLOUD_ID else ""


def git_tools(cmds):
    return [f"Bash({p}git {c}:*)" for p in ("", "rtk ") for c in cmds]


BUILD_TOOLS = (READ + ["Edit", "Write", f"Bash({JAVATEST}:*)", "Bash(ls:*)"]
               + git_tools(GIT_CMDS_READ + GIT_CMDS_WRITE) + JIRA_READ)
REVIEW_TOOLS = READ + git_tools(GIT_CMDS_READ)
NEVER = [f"Bash({p}git {c}:*)" for p in ("", "rtk ") for c in ("push", "reset", "checkout", "switch", "rebase", "stash")]

# Default PR reviewers per repo (Bitbucket account ids, from config.json); the author is excluded.
ME_ACCOUNT = config.ME_ACCOUNT
REVIEWERS = config.REVIEWERS

ACTIVE = ("queued", "setup", "planning", "building", "reviewing", "fixing", "drafting")
PLAN_TOOLS = REVIEW_TOOLS + JIRA_READ
UPSTREAM_MAX = 6
_lock = threading.Lock()
_slots = threading.Semaphore(TASK_SLOTS)
_live = set()
_procs = {}       # task id -> running claude process (for Stop)
_stopped = set()  # task ids the user stopped



# ---------------------------------------------------------------- storage

def _path(tid):
    return TASKS_DIR / f"{tid}.json"


def save(task):
    TASKS_DIR.mkdir(parents=True, exist_ok=True)
    task["updatedAt"] = time.time()
    tmp = _path(task["id"]).with_suffix(f".{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(task, indent=1))
    tmp.replace(_path(task["id"]))  # atomic: readers never see a half-written file


def load(tid):
    if not re.fullmatch(r"[\w-]+", tid or ""):
        return None
    f = _path(tid)
    return json.loads(f.read_text()) if f.exists() else None


def list_tasks(limit=40):
    TASKS_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    for f in sorted(TASKS_DIR.glob("*.json"), reverse=True)[:limit]:
        try:
            t = json.loads(f.read_text())
        except ValueError:
            continue
        t["stages"] = [{k: s.get(k) for k in ("stage", "ok", "secs", "cost")} for s in t.get("stages", [])]
        out.append(t)
    return out


def recover_after_restart():
    """Tasks that were mid-pipeline when the server stopped cannot resume their thread."""
    for f in TASKS_DIR.glob("*.json") if TASKS_DIR.exists() else []:
        t = json.loads(f.read_text())
        if t.get("status") in ACTIVE:
            t["status"], t["error"] = "failed", "server restarted while the task was running; use Retry"
            save(t)


# ---------------------------------------------------------------- helpers

def release_tag(base):
    m = re.search(r"\d+\.\d+\.\d+(?:_RC\d+)?(?:_\d+\.\d+\.\d+(?:_RC\d+)?)?", base or "")
    return m.group(0) if m and base != "dev" else ""


def _git(repo_dir, *args):
    p = subprocess.run(["git", "-C", str(repo_dir), *args], capture_output=True, text=True, timeout=300)
    if p.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {(p.stderr or p.stdout).strip()[-400:]}")
    return p.stdout.strip()


_branch_cache = {}


def remote_branches(repo_dir, max_age=120):
    key = str(repo_dir)
    hit = _branch_cache.get(key)
    if hit and time.time() - hit[0] < max_age:
        return hit[1]
    out = _git(repo_dir, "ls-remote", "--heads", "origin")
    names = [line.split("refs/heads/", 1)[1] for line in out.splitlines() if "refs/heads/" in line]
    _branch_cache[key] = (time.time(), names)
    return names


def _version_key(name):
    return tuple(int(n) for n in re.findall(r"\d+", name))


def resolve_branch(repo_dir, spec):
    """Turn a short spec into a remote branch: an exact name wins; otherwise "5.38", "5.38.0_rc2" or
    "release/5.38" match release/ and hotfix/ branches whose version starts with it (5.3 never matches 5.38),
    and the highest version is picked. Returns (branch, candidates highest first)."""
    spec = (spec or "").strip()
    if not spec:
        raise ValueError("branch is empty")
    names = remote_branches(repo_dir)
    if spec in names:
        return spec, [spec]
    prefix = re.match(r"(release|hotfix)/", spec.lower())
    prefixes = (prefix.group(0),) if prefix else ("release/", "hotfix/")
    wanted = spec.lower()[prefix.end():] if prefix else spec.lower().lstrip("v")
    pattern = re.compile(re.escape(wanted) + r"(?!\d)")
    candidates = sorted((n for n in names if n.startswith(prefixes)
                         and pattern.match(n.split("/", 1)[1].lower())), key=_version_key, reverse=True)
    if not candidates:
        raise ValueError(f"no remote branch matches '{spec}' (use dev, an exact name, or a version such as 5.38)")
    return candidates[0], candidates


def resolve_branches(repo_dir, base, targets):
    base = resolve_branch(repo_dir, base)[0]
    resolved = [resolve_branch(repo_dir, t)[0] for t in targets if (t or "").strip()] or [base]
    return base, list(dict.fromkeys(resolved))


def _claude(prompt, cwd, tools, model, session=None, resume=False, tid=None):
    cmd = ["claude", "-p", prompt, "--output-format", "json", "--model", model,
           "--allowedTools", *tools, "--disallowedTools", *NEVER]
    cmd += ["--resume", session] if resume else ["--session-id", session or str(uuid.uuid4())]
    started = time.time()
    p = subprocess.Popen(cmd, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if tid:
        with _lock:
            _procs[tid] = p
    try:
        out_b, err_b = p.communicate(timeout=STAGE_TIMEOUT)
    except subprocess.TimeoutExpired:
        p.kill()
        out_b, err_b = p.communicate()
    finally:
        if tid:
            with _lock:
                _procs.pop(tid, None)
    out = out_b.decode(errors="replace")
    try:
        res = json.loads(out)
    except ValueError:
        return {"ok": False, "text": (out or err_b.decode(errors="replace"))[-4000:], "secs": round(time.time() - started)}
    usage.record("task", res)
    return {"ok": not res.get("is_error"), "text": res.get("result") or res.get("error") or out,
            "session": res.get("session_id"), "cost": res.get("total_cost_usd"), "secs": round(time.time() - started)}


def _stage(task, name, prompt, tools, model, session=None, resume=False, cwd=None):
    task["status"] = {"plan": "planning", "build": "building", "review": "reviewing", "fix": "fixing",
                      "pr": "drafting"}[name]
    entry = {"stage": name, "startedAt": time.time(), "model": model}
    task.setdefault("stages", []).append(entry)
    save(task)
    res = _claude(prompt, cwd or task["worktree"], tools, model, session, resume, tid=task["id"])
    if task["id"] in _stopped:
        entry.update(ok=False, output="Stopped by you.", endedAt=time.time())
        save(task)
        raise RuntimeError("stopped by you")
    entry.update(ok=res["ok"], output=res["text"], cost=res.get("cost"), secs=res.get("secs"), endedAt=time.time())
    task["cost"] = round(sum((s.get("cost") or 0) for s in task["stages"]), 2)
    save(task)
    if not res["ok"]:
        raise RuntimeError(f"{name} stage failed: {res['text'][-600:]}")
    return res


# ---------------------------------------------------------------- prompts

RULES = (
    "Follow CLAUDE.md, AGENTS.md and every file in .claude/rules/ of this repo if they exist, and the conventions of "
    "the existing code (naming, error handling, API docs, migration naming). Work only inside the current directory, which is a dedicated git worktree on its own "
    "branch. Never push, never switch branches, never touch other checkouts. No customer PII anywhere.")


def build_prompt(t):
    tag = release_tag(t["base"])
    fmt = f"{t['ticket']} - {tag} <Verb> <what>" if tag else f"{t['ticket']} - <Verb> <what>"
    return (
        "You are the implementer for one task in this repository. Take it from requirements to committed, tested "
        f"code.\n\nTask:\n{t['text']}\n\nRepo: {t['repo']}. Branch `{t['branch']}` was cut from `origin/{t['base']}` "
        f"(the PR target{'s are ' + ', '.join(t['targets']) if len(t['targets']) > 1 else ''}).\n\n"
        "Steps:\n"
        f"1. {ticket_block(t)}"
        "Note the acceptance criteria. Read the relevant code (and .knowledge/ or docs/ if present) before deciding anything.\n"
        "2. If scope, behaviour, error codes, permissions, data shape or migrations are "
        "unclear, DO NOT write code. Reply with the first line exactly `NEEDS_INPUT`, then what you understood, then all "
        "open questions numbered in one list. Stop there.\n"
        "3. Otherwise implement the change with unit tests for the new or changed behaviour, following the repo's "
        "existing test style.\n"
        f"4. Run the affected test classes with `{JAVATEST} . <fully.qualified.TestClass> [...]` (compiles the whole repo "
        "without Maven, ~1 min, exit 0 = all green). Fix until green. Never claim a test passed that you did not run.\n"
        f"5. Stage files by name (never `git add -A`) and commit: `{fmt}` (imperative verb, one line, no trailers, no "
        "Co-Authored-By). Several focused commits are fine.\n"
        "6. Final answer: `## What I changed`, `## What I tested` (command and result verbatim), `## What I did NOT test`, "
        f"`## Risks`.\n\n{RULES}")


def plan_prompt(t):
    return (
        "You are planning one task before any code is written. Read only: do not edit files and do not commit.\n\n"
        f"Task:\n{t['text']}\n\nRepo: {t['repo']}. Branch `{t['branch']}` was cut from `origin/{t['base']}`.\n\n"
        f"1. {ticket_block(t)}Note the acceptance criteria. Read the relevant code (and .knowledge/ or docs/ if present).\n"
        "2. Write the plan in markdown: `## Understanding` (2-4 sentences), `## Changes` (file → what changes; new "
        "classes and methods), `## Decisions` (error codes, permission or authority, transactions, migrations, API and "
        "Swagger changes; write `none` where none apply), `## Tests` (test classes and cases), `## Risks`.\n"
        "3. End with `## Questions`: every open question the user must answer, numbered in one list, or exactly `None`. "
        "Ask instead of assuming about scope, edge cases, error codes, permissions, data shape and migrations.\n\n"
        f"{RULES}")


def review_prompt(t, rnd):
    return (
        f"You are an independent code reviewer (round {rnd}). Review ONLY the author's change: "
        f"`git diff origin/{t['base']}...HEAD` and `git log origin/{t['base']}..HEAD` in this worktree. The task was:\n"
        f"{t['text']}\n\nCheck: correctness and edge cases (null handling, empty lists, duplicates), the repo rules in "
        "CLAUDE.md / AGENTS.md / .claude/rules/ if present, N+1 or unbounded queries, API contract changes, transactions, missing or weak tests, and whether the "
        "task is actually fully done. Open the code around each change; do not trust the diff alone. No style nitpicks.\n"
        "Report each finding as `path:line — [high|medium|low] — defect — concrete failure scenario`. Last line exactly "
        "`VERDICT: CLEAN` (nothing high or medium) or `VERDICT: CHANGES`.\nRead-only: never edit, commit or push.")


def fix_prompt(review_text, rnd):
    return (
        f"An independent reviewer reviewed your commits (round {rnd}):\n\n{review_text}\n\n"
        "For each high or medium finding: open the code and decide CONFIRMED or REJECTED (with a one-line reason). "
        f"Fix every confirmed one, add or adjust tests, re-run the affected tests with {JAVATEST}, and commit as a NEW "
        "commit (same message format, never amend). Answer with a table finding | verdict | action, then what you re-ran "
        "and its result.")


def pr_prompt(t):
    return (
        "Draft the pull request for your commits. Use .claude/templates/pull-request.md or the repo's PR template if one "
        "exists, and its git workflow rules if documented. "
        "Title: description only, no ticket key or release. Description: fill every template section (N/A where it does "
        f"not apply) from the real diff `git diff origin/{t['base']}...HEAD`; Testing must quote what was actually run; "
        "If the repo keeps several release branches, list the later ones this change must also reach (check "
        "`git branch -r --list 'origin/release/*'`). End the description with "
        "`🤖 Generated with [Claude Code](https://claude.com/claude-code)`.\n"
        "Answer with ONLY a fenced ```json block: {\"title\": \"...\", \"description\": \"...\"}.")


# ---------------------------------------------------------------- pipeline

def _setup(task):
    task["status"] = "setup"
    save(task)
    repo_dir = Path(task["repoDir"])
    _git(repo_dir, "fetch", "-q", "origin", task["base"])
    wt = WT_ROOT / f"{task['repo']}__{task['branch']}"
    if not wt.exists():
        if _git(repo_dir, "ls-remote", "--heads", "origin", task["branch"]):
            raise RuntimeError(f"branch {task['branch']} already exists on origin; pick another (e.g. {task['branch']}_2)")
        if _git(repo_dir, "branch", "--list", task["branch"]):
            raise RuntimeError(f"local branch {task['branch']} already exists; pick another name or delete it")
        WT_ROOT.mkdir(parents=True, exist_ok=True)
        _git(repo_dir, "worktree", "add", "-q", "-b", task["branch"], str(wt), f"origin/{task['base']}")
        for rel in config.WORKTREE_COPY:  # untracked local files the build needs, e.g. a local properties file
            src = repo_dir / rel
            if src.is_file():
                (wt / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, wt / rel)
    task["worktree"] = str(wt)
    save(task)


def _review_loop(task, start_round=1):
    for rnd in range(start_round, FIX_ROUNDS + 2):
        task["reviewRound"] = rnd
        review = _stage(task, "review", review_prompt(task, rnd), REVIEW_TOOLS, REVIEW_MODEL)
        clean = re.search(r"VERDICT:\s*CLEAN", review["text"] or "") is not None
        task["reviewClean"] = clean
        if clean or rnd > FIX_ROUNDS:
            return
        _stage(task, "fix", fix_prompt(review["text"], rnd), BUILD_TOOLS, BUILD_MODEL, task["buildSession"], resume=True)


def _draft_pr(task):
    res = _stage(task, "pr", pr_prompt(task), REVIEW_TOOLS, BUILD_MODEL, task["buildSession"], resume=True)
    m = re.search(r"```json\s*(\{.*\})\s*```", res["text"] or "", re.S)
    try:
        task["pr"] = json.loads(m.group(1)) if m else json.loads(res["text"])
    except (ValueError, AttributeError):
        task["pr"] = {"title": task["text"].splitlines()[0][:100], "description": res["text"]}
    task["commits"] = _git(task["worktree"], "log", "--oneline", f"origin/{task['base']}..HEAD")


def _release_parts(name):
    """release/5.40.0_RC1 -> ((5,40,0), 1, None); release/6.4.0_5.40.0 -> ((6,4,0), 0, (5,40,0))."""
    if not name.startswith(("release/", "hotfix/")):
        return None
    vers = [tuple(int(x) for x in v.split(".")) for v in re.findall(r"\d+\.\d+\.\d+", name)]
    if not vers:
        return None
    rc = re.search(r"_RC(\d+)", name)
    return vers[0], int(rc.group(1)) if rc else 0, vers[1] if len(vers) > 1 else None


def later_branches(base, names):
    """Branches a change on `base` usually also has to reach: later releases of the same major line, and combined
    branches built on the same release (`<other>_<base version>`). Old or unrelated lines are left out."""
    bp = _release_parts(base)
    if not bp:
        return []
    (bv, brc, bsec), out = bp, []
    for n in names:
        p = _release_parts(n)
        if not p or n == base:
            continue
        v, rc, sec = p
        if bsec is None:
            plain_later = sec is None and v[0] == bv[0] and (v, rc) > (bv, brc)
            combined_on_base = sec == bv
            if plain_later or combined_on_base:
                out.append(n)
        elif sec == bsec and (v, rc) > (bv, brc):
            out.append(n)
    best = {}  # one branch per version and combined pair: the highest RC
    for n in out:
        v, rc, sec = _release_parts(n)
        if (v, sec) not in best or rc > _release_parts(best[(v, sec)])[1]:
            best[(v, sec)] = n
    return sorted(best.values(), key=_version_key)[:UPSTREAM_MAX]


def upstream_options(task):
    """Targets plus later release branches and dev: does a PR from this branch conflict, or drag other commits?"""
    repo_dir, wt = task["repoDir"], task["worktree"]
    names = remote_branches(repo_dir, max_age=0)
    later = later_branches(task["base"], names)
    later += [d for d in ("dev", "main", "master") if d in names][:1]
    cands = list(dict.fromkeys(task["targets"] + later))
    _git(repo_dir, "fetch", "-q", "origin", *cands)
    own = int(_git(wt, "rev-list", "--count", f"origin/{task['base']}..HEAD"))
    out = []
    for b in cands:
        try:
            drags = int(_git(wt, "rev-list", "--count", f"origin/{b}..HEAD")) - own
            mb = _git(wt, "merge-base", f"origin/{b}", "HEAD")
            tree = subprocess.run(["git", "-C", wt, "merge-tree", mb, f"origin/{b}", "HEAD"],
                                  capture_output=True, text=True, timeout=120).stdout
            out.append({"branch": b, "target": b in task["targets"], "conflict": "<<<<<<<" in tree,
                        "drags": max(drags, 0)})
        except (RuntimeError, ValueError, subprocess.SubprocessError) as e:
            out.append({"branch": b, "target": b in task["targets"], "error": str(e)[:200]})
    return out


def _plan(task, prompt, resume):
    res = _stage(task, "plan", prompt, PLAN_TOOLS, BUILD_MODEL, task["buildSession"], resume=resume)
    task["plan"] = res["text"]
    task["status"] = "plan-ready"


def _finish(task):
    _review_loop(task)
    _draft_pr(task)
    try:
        task["upstream"] = upstream_options(task)
    except (RuntimeError, ValueError) as e:
        task["upstream"] = [{"branch": t, "target": True, "error": str(e)[:200]} for t in task["targets"]]
    task["status"] = "ready"


def _pipeline(task, phase, text=None):
    with _slots:
        try:
            if phase == "start":
                _setup(task)
                if not task.get("skipPlan"):
                    return _plan(task, plan_prompt(task), resume=False)
                res = _stage(task, "build", build_prompt(task), BUILD_TOOLS, BUILD_MODEL, task["buildSession"])
            elif phase == "revise":
                return _plan(task, f"The user wants changes to the plan:\n{text}\n\nRewrite the whole plan in the same "
                             "format, ending with `## Questions`.", resume=True)
            elif phase == "approve":
                note = f"\n\nAnswers and notes from the user:\n{text}" if text else ""
                res = _stage(task, "build", f"The user approved your plan.{note}\n\nNow implement it.\n\n"
                             + build_prompt(task), BUILD_TOOLS, BUILD_MODEL, task["buildSession"], resume=True)
            else:  # answers to NEEDS_INPUT
                res = _stage(task, "build", text, BUILD_TOOLS, BUILD_MODEL, task["buildSession"], resume=True)
            if (res["text"] or "").lstrip().startswith("NEEDS_INPUT"):
                task["status"], task["questions"] = "needs-input", res["text"]
                save(task)
                return
            if not _git(task["worktree"], "log", "--oneline", f"origin/{task['base']}..HEAD"):
                raise RuntimeError("build finished without any commit")
            _finish(task)
        except Exception as e:  # noqa: BLE001 - shown on the task card
            task["status"], task["error"] = "failed", f"{type(e).__name__}: {e}"
        finally:
            save(task)
            with _lock:
                _live.discard(task["id"])
                _stopped.discard(task["id"])


def _spawn(task, phase, text=None):
    with _lock:
        if task["id"] in _live:
            raise ValueError("this task is already running")
        _live.add(task["id"])
        _stopped.discard(task["id"])
    threading.Thread(target=_pipeline, args=(task, phase, text), daemon=True).start()


def create(text, repo, repos, base, branch, targets, skip_plan=False, fix_versions=None):
    text, base, branch = (text or "").strip(), (base or "").strip(), (branch or "").strip()
    if not text or repo not in repos or not base:
        raise ValueError("task text, repo and base branch are required")
    ticket = (re.search(r"[A-Z][A-Z0-9]+-\d+", branch or text) or [None])[0]
    branch = branch or ticket
    if not branch or not re.fullmatch(r"[\w./-]+", branch) or branch.startswith(("release/", "hotfix/", "dev", "main")):
        raise ValueError(f"give a branch name (ticket key, e.g. {config.TICKET_EXAMPLE} or {config.TICKET_EXAMPLE}_2)")
    try:
        base, targets = resolve_branches(repos[repo], base, targets or [])
    except RuntimeError as e:
        raise ValueError(f"could not list remote branches: {e}") from e
    info = jira.issue(ticket) if ticket else {}
    ticket_text = (f"{ticket}: {info['summary']}\nStatus: {info.get('status')}\nFix Version: "
                   f"{', '.join(info['fixVersions']) or 'none'}\n\n{info['description']}") if info.get("summary") else ""
    tid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    task = {"id": tid, "text": text, "repo": repo, "repoDir": str(repos[repo]), "base": base, "branch": branch,
            "targets": targets, "ticket": ticket or branch.split("_")[0], "status": "queued", "createdAt": time.time(),
            "buildSession": str(uuid.uuid4()), "stages": [], "cost": 0, "skipPlan": bool(skip_plan),
            "fixVersions": [v for v in (fix_versions or []) if isinstance(v, str)][:5], "ticketText": ticket_text}
    save(task)
    _spawn(task, "start")
    return task


def answer(tid, text):
    task = load(tid)
    if not task or task["status"] != "needs-input":
        raise ValueError("task is not waiting for input")
    if not (text or "").strip():
        raise ValueError("write the answers first")
    task.pop("questions", None)
    task["status"] = "queued"
    save(task)
    _spawn(task, "answer", "Answers from the user:\n" + text.strip() + "\n\nContinue with steps 3-6 of the original instructions.")
    return task


def retry(tid):
    task = load(tid)
    if not task or task["status"] != "failed":
        raise ValueError("only failed tasks can be retried")
    task.pop("error", None)
    if task.get("worktree") and _git(task["worktree"], "log", "--oneline", f"origin/{task['base']}..HEAD"):
        task["status"] = "queued"
        save(task)

        def resume_review():
            with _lock:
                _live.add(task["id"])
            with _slots:
                try:
                    _finish(task)
                except Exception as e:  # noqa: BLE001
                    task["status"], task["error"] = "failed", f"{type(e).__name__}: {e}"
                finally:
                    save(task)
                    with _lock:
                        _live.discard(task["id"])
        threading.Thread(target=resume_review, daemon=True).start()
    else:
        task["status"], task["buildSession"], task["stages"] = "queued", str(uuid.uuid4()), []
        save(task)
        _spawn(task, "start")
    return task


def approve_plan(tid, text):
    task = load(tid)
    if not task or task["status"] != "plan-ready":
        raise ValueError("task has no plan waiting for approval")
    task["status"] = "queued"
    save(task)
    _spawn(task, "approve", (text or "").strip())
    return task


def revise_plan(tid, text):
    task = load(tid)
    if not task or task["status"] != "plan-ready":
        raise ValueError("task has no plan waiting for approval")
    if not (text or "").strip():
        raise ValueError("write what should change in the plan")
    task["status"] = "queued"
    save(task)
    _spawn(task, "revise", text.strip())
    return task


def stop(tid):
    task = load(tid)
    if not task or tid not in _live:
        raise ValueError("task is not running")
    with _lock:
        _stopped.add(tid)
        proc = _procs.get(tid)
    if proc:
        proc.terminate()
    return task


def save_pr(tid, title, description):
    task = load(tid)
    if not task or task["status"] not in ("ready", "pushed"):
        raise ValueError("task is not ready")
    task["pr"] = {"title": (title or "").strip(), "description": (description or "").strip()}
    save(task)
    return task


def recheck_upstream(tid):
    task = load(tid)
    if not task or task["status"] not in ("ready", "pushed"):
        raise ValueError("task is not ready")
    task["upstream"] = upstream_options(task)
    save(task)
    return task


def _free_branch(repo_dir, ticket):
    taken = set(remote_branches(repo_dir)) | set(_git(repo_dir, "branch", "--format=%(refname:short)").split())
    if ticket not in taken:
        return ticket
    n = 2
    while f"{ticket}_{n}" in taken:
        n += 1
    return f"{ticket}_{n}"


def ticket_block(t):
    """The ticket as read from Jira when the task was created, so agents do not depend on Jira tools."""
    if not t.get("ticketText"):
        return f"If the task names a Jira key, read the ticket with the Atlassian tools if you have them{JIRA_HINT}. "
    return f"The ticket, as read from Jira:\n----\n{t['ticketText']}\n----\n"


def lookup(text, repo, repos):
    """Suggest base, branch and targets for a new task from its ticket's Fix Version. Never guesses a release."""
    if repo not in repos:
        raise ValueError("pick a repo")
    repo_dir = repos[repo]
    ticket = (re.search(r"[A-Z][A-Z0-9]+-\d+", text or "") or [None])[0]
    info = jira.issue(ticket) if ticket else {}
    fvs = [v for v in (info.get("fixVersions") or []) if isinstance(v, str)]
    base, base_error = None, None
    if not ticket:
        base_error = "no ticket key in the task: choose where it goes"
    elif info.get("error"):
        base_error = f"could not read {ticket}: {info['error']}"
    elif not fvs:
        base_error = f"{ticket} has no Fix Version: choose where it goes"
    elif len(fvs) > 1:
        base_error = f"{ticket} has several Fix Versions ({', '.join(fvs)}): choose one"
    else:
        try:
            base = resolve_branch(repo_dir, fvs[0])[0]
        except ValueError:
            base_error = f"no branch on origin matches Fix Version {fvs[0]}: choose where it goes"
    names = remote_branches(repo_dir)
    recent = sorted((n for n in names if n.startswith(("release/", "hotfix/"))), key=_version_key, reverse=True)[:6]
    return {"ticket": ticket, "summary": info.get("summary"), "status": info.get("status"), "fixVersions": fvs,
            "base": base, "baseError": base_error, "branch": _free_branch(repo_dir, ticket) if ticket else "",
            "recent": [n.split("/", 1)[1] for n in recent]}


def push_and_open_prs(tid, title, description, targets, bb):
    """Human-triggered: push the branch and open one PR per target. `bb` is server.bb (curl -K)."""
    task = load(tid)
    if not task or task["status"] not in ("ready", "pushed"):
        raise ValueError("task is not ready")
    title, description = (title or "").strip(), (description or "").strip()
    if not title:
        raise ValueError("PR title is empty")
    targets = list(dict.fromkeys(resolve_branch(task["repoDir"], t)[0] for t in targets if (t or "").strip()))
    if not targets:
        raise ValueError("no PR target")
    _git(task["worktree"], "push", "-u", "origin", task["branch"])
    reviewers = [{"account_id": a} for a in REVIEWERS.get(task["repo"], []) if a != ME_ACCOUNT]
    results = []
    for dst in [t.strip() for t in targets if t.strip()]:
        try:
            r = bb("POST", f"/{task['repo']}/pullrequests", {
                "title": title, "description": description, "close_source_branch": False, "reviewers": reviewers,
                "source": {"branch": {"name": task["branch"]}}, "destination": {"branch": {"name": dst}}})
            results.append({"target": dst, "ok": True, "url": r.get("links", {}).get("html", {}).get("href", ""), "id": r.get("id")})
        except Exception as e:  # noqa: BLE001
            results.append({"target": dst, "ok": False, "url": "", "error": str(e)[:300]})
    task.setdefault("prs", []).extend(results)
    task["pr"] = {"title": title, "description": description}
    task["status"] = "pushed"
    save(task)
    return task


def discard(tid):
    task = load(tid)
    if not task or task["status"] in ACTIVE or task["id"] in _live:
        raise ValueError("cannot discard a running task")
    if task.get("worktree") and Path(task["worktree"]).exists():
        _git(task["repoDir"], "worktree", "remove", "--force", task["worktree"])
    if task["status"] != "pushed":
        try:
            _git(task["repoDir"], "branch", "-D", task["branch"])
        except RuntimeError:
            pass
    task["status"] = "discarded"
    save(task)
    return task
