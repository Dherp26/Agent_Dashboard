#!/usr/bin/env python3
# PR Review Board. Created by Siddharta. MIT License, see LICENSE.
"""Local PR review board: http://localhost:8765/review

Stdlib only. Bitbucket is called through curl with the existing config file
(~/.config/bitbucket/curl.cfg), so python needs no SSL module. Diffs come from the
local clones. The agent is `claude -p`, one resumable session per PR group.
Write actions (comment / approve / request changes / merge) hit Bitbucket only
when a button is pressed on the page; every POST needs the per-start page token.
"""
from html import escape
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

sys.path.insert(0, str(Path(__file__).parent))
import config  # noqa: E402
import agents  # noqa: E402
import usage  # noqa: E402
import taskrunner  # noqa: E402
import jira  # noqa: E402
import javaflow  # noqa: E402

HOME = Path.home()
ROOT = Path(__file__).parent
DATA = ROOT / "data"
STATIC = ROOT / "static"
PORT = int(os.environ.get("PR_REVIEW_PORT", "8765"))
WORKSPACE = config.WORKSPACE
CURL_CFG = config.CURL_CFG
ME = config.ME
REPOS = config.REPOS
BOARD_REPOS = config.BOARD_REPOS
DISCOVER_REPOS = config.DISCOVER_REPOS
API = f"https://api.bitbucket.org/2.0/repositories/{WORKSPACE}"
# Repos whose PRs are listed but never sent to the AI automatically (config repos can hold secrets).
NO_AI_REPOS = re.compile(config.NO_AI_REPOS)
CLONE_ROOT = DATA / "clones"
TOKEN = secrets.token_urlsafe(24)
ALLOWED_HOSTS = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}

for d in ("chat", "reviews", "cache"):
    (DATA / d).mkdir(parents=True, exist_ok=True)

_lock = threading.Lock()
_board_cache = {"at": 0, "data": None}
_just_approved = {}  # "repo#id" -> (sha, time): Bitbucket's PR list can lag a few seconds behind an approval
_wake = threading.Event()  # set to run an auto-review pass now instead of waiting for the interval
_watch = {"at": 0, "sig": None, "changes": []}
_detail_cache = {}
_jobs = {}  # group key -> {"kind", "started"}


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# ---------------------------------------------------------------- Bitbucket

class BitbucketError(Exception):
    pass


def bb(method, path, body=None, params=None):
    url = path if path.startswith("http") else API + path
    if params:
        url += "?" + "&".join(f"{k}={quote(str(v), safe='')}" for k, v in params.items())
    cmd = ["curl", "-sS", "-K", CURL_CFG, "-X", method, "-w", "\n%{http_code}", url]
    data = None
    if body is not None:
        cmd += ["-H", "Content-Type: application/json", "--data-binary", "@-"]
        data = json.dumps(body).encode()
    p = subprocess.run(cmd, input=data, capture_output=True, timeout=60)
    out = p.stdout.decode(errors="replace")
    text, _, code = out.rpartition("\n")
    code = int(code) if code.isdigit() else 0
    if code >= 400 or code == 0:
        msg = text
        try:
            msg = json.loads(text).get("error", {}).get("message", text)
        except (ValueError, AttributeError):
            pass
        raise BitbucketError(f"{method} {path} -> {code}: {msg[:300]}")
    return json.loads(text) if text.strip() else {}


def clone_url(slug):
    """Clone URL of another repo of the workspace, built from an existing clone's origin (same user, same
    credentials)."""
    first = next(iter(REPOS.values()))
    origin = subprocess.run(["git", "-C", str(first), "remote", "get-url", "origin"], capture_output=True,
                            timeout=30).stdout.decode().strip()
    return re.sub(r"/[^/]+?(\.git)?$", f"/{slug}.git", origin)


def discover_repos():
    """Put every repo of the workspace this token can see on the board. A repo without a local checkout next to
    the configured ones is cloned (blobs fetched on demand) into data/clones/<slug>."""
    slugs, url = [], f"{API}?pagelen=100&fields=next,values.slug"
    while url:
        page = bb("GET", url)
        slugs += [v["slug"] for v in page.get("values", [])]
        url = page.get("next")
    parents = {p.parent for p in REPOS.values()}
    for slug in slugs:
        if slug not in REPOS:
            path = next((p / slug for p in parents if (p / slug / ".git").exists()), CLONE_ROOT / slug)
            if not (path / ".git").exists():
                CLONE_ROOT.mkdir(parents=True, exist_ok=True)
                log(f"repos: cloning {slug} into {path}")
                p = subprocess.run(["git", "clone", "-q", "--filter=blob:none", clone_url(slug), str(path)],
                                   capture_output=True, timeout=900)
                if p.returncode != 0:
                    log(f"repos: could not clone {slug}: {p.stderr.decode(errors='replace')[-300:]}")
                    continue
            REPOS[slug] = path
        if slug not in BOARD_REPOS:
            BOARD_REPOS.append(slug)
            log(f"repos: {slug} added to the board{' (AI review off)' if NO_AI_REPOS.fullmatch(slug) else ''}")


def discover_loop():
    while True:
        try:
            discover_repos()
        except Exception as e:  # noqa: BLE001 - keep the loop alive
            log(f"repos: discovery failed: {e}")
        time.sleep(3600)


def ci_state(repo, sha):
    try:
        vals = bb("GET", f"/{repo}/commit/{sha}/statuses",
                  params={"fields": "values.state,values.name,values.url", "pagelen": 50}).get("values", [])
    except BitbucketError:
        return {"state": "unknown", "builds": []}
    states = {v["state"] for v in vals}
    state = ("failed" if states & {"FAILED", "STOPPED"} else "inprogress" if "INPROGRESS" in states
             else "successful" if vals else "none")
    return {"state": state, "builds": vals}


PR_FIELDS = ("id,title,state,description,author.display_name,created_on,updated_on,links.html.href,"
             "source.branch.name,source.commit.hash,destination.branch.name,destination.commit.hash,"
             "participants.approved,participants.state,participants.role,participants.user.uuid,"
             "participants.user.display_name,comment_count,draft")


def summarise_pr(repo, v):
    me = next((p for p in v.get("participants", []) if p["user"]["uuid"] == ME), None)
    return {
        "repo": repo, "id": v["id"], "title": v["title"], "state": v["state"],
        "author": v["author"]["display_name"], "url": v["links"]["html"]["href"],
        "source": v["source"]["branch"]["name"], "sha": v["source"]["commit"]["hash"],
        "dest": v["destination"]["branch"]["name"], "updated": v["updated_on"],
        "myState": (me or {}).get("state") or ("approved" if (me or {}).get("approved") else None),
        "approvals": [p["user"]["display_name"] for p in v.get("participants", []) if p.get("approved")],
        "comments": v.get("comment_count", 0),
        "draft": bool(v.get("draft")),
    }


def board(force=False):
    with _lock:
        if not force and _board_cache["data"] and time.time() - _board_cache["at"] < 120:
            return _board_cache["data"]
    prs = []
    for repo in BOARD_REPOS:
        try:
            vals = bb("GET", f"/{repo}/pullrequests", params={
                "q": f'state="OPEN" AND reviewers.uuid="{ME}"', "pagelen": 50,
                "fields": "values." + ",values.".join(PR_FIELDS.split(","))}).get("values", [])
        except BitbucketError as e:
            log(f"board {repo}: {e}")
            continue
        for v in vals:
            pr = summarise_pr(repo, v)
            pr["ci"] = ci_state(repo, pr["sha"])["state"]
            prs.append(pr)
    for pr in prs:
        hit = _just_approved.get(f"{pr['repo']}#{pr['id']}")
        if hit and time.time() - hit[1] < 600 and hit[0] in (None, pr["sha"]) and pr.get("myState") != "approved":
            pr["myState"] = "approved"
    data = {"prs": prs, "at": time.time()}
    with _lock:
        _board_cache.update(at=time.time(), data=data)
    return data


def siblings(repo, source):
    """Open PRs from the same source branch (one branch, several targets)."""
    vals = bb("GET", f"/{repo}/pullrequests", params={
        "q": f'state="OPEN" AND source.branch.name="{source}"', "pagelen": 20,
        "fields": "values." + ",values.".join(PR_FIELDS.split(","))}).get("values", [])
    out = []
    for v in vals:
        pr = summarise_pr(repo, v)
        pr["ci"] = ci_state(repo, pr["sha"])["state"]
        out.append(pr)
    return sorted(out, key=lambda p: p["id"])


# ---------------------------------------------------------------- git + diff

def git(repo, *args, check=True):
    p = subprocess.run(["git", "-C", str(REPOS[repo]), *args], capture_output=True, timeout=300)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])}: {p.stderr.decode(errors='replace')[:300]}")
    return p.stdout.decode(errors="replace")


def merge_diff_spec(repo, dest, sha):
    """(base, paths) so that `git diff base sha -- paths` is what merging sha into dest changes.

    Branches that merge forward both ways often have several merge bases. `git merge-base` then picks one, and
    the diff from it also shows files dest already has (seen on #6101: four 5.36.1 migrations already on dev).
    With several bases, keep only the files that still differ between dest's tip and the head.
    paths is None when there is one merge base (no filter)."""
    bases = git(repo, "merge-base", "--all", f"origin/{dest}", sha).split()
    if len(bases) < 2:
        return bases[0], None
    base = bases[0]
    changed = git(repo, "diff", "--name-only", "--no-renames", base, sha).splitlines()
    differs = set(git(repo, "diff", "--name-only", "--no-renames", f"origin/{dest}", sha).splitlines())
    return base, [p for p in changed if p in differs]


def pr_diff(repo, base, sha, paths, *opts):
    """`git diff base sha`, limited to paths when merge_diff_spec filtered them ([] = the merge changes nothing)."""
    if paths is not None and not paths:
        return ""
    return git(repo, "diff", *opts, base, sha, *(["--", *paths] if paths is not None else []))


def ensure_commits(repo, pr):
    have = subprocess.run(["git", "-C", str(REPOS[repo]), "cat-file", "-e", pr["sha"] + "^{commit}"],
                          capture_output=True).returncode == 0
    if not have or not git(repo, "rev-parse", "--verify", "-q", f"origin/{pr['dest']}", check=False).strip():
        git(repo, "fetch", "-q", "origin", pr["source"], pr["dest"])
    else:
        git(repo, "fetch", "-q", "origin", pr["dest"], check=False)


def parse_full_diff(text):
    files, cur, o, n = [], None, 0, 0
    for line in text.split("\n"):
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/(.*) b/(.*)", line)
            cur = {"path": m.group(2), "old": m.group(1), "rows": [], "status": "M", "binary": False}
            files.append(cur)
        elif cur is None:
            continue
        elif line.startswith("new file mode"):
            cur["status"] = "A"
        elif line.startswith("deleted file mode"):
            cur["status"] = "D"
        elif line.startswith("rename from"):
            cur["status"] = "R"
        elif line.startswith("Binary files"):
            cur["binary"] = True
        elif line.startswith("@@"):
            m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)", line)
            o, n = int(m.group(1)), int(m.group(2))
        elif line.startswith(("--- ", "+++ ")) and not cur["rows"]:
            continue
        elif line.startswith("+"):
            cur["rows"].append({"t": "+", "n": n, "o": None, "x": line[1:]})
            n += 1
        elif line.startswith("-"):
            cur["rows"].append({"t": "-", "n": None, "o": o, "a": n, "x": line[1:]})
            o += 1
        elif line.startswith(" "):
            cur["rows"].append({"t": " ", "n": n, "o": o, "x": line[1:]})
            o += 1
            n += 1
    for f in files:
        f["plus"] = sum(1 for r in f["rows"] if r["t"] == "+")
        f["minus"] = sum(1 for r in f["rows"] if r["t"] == "-")
    return files


SECTIONS = [
    ("dto", "Request / response / DTOs / enums", "Java request/response DTOs and enums. Check backwards compatibility."),
    ("openapi", "OpenAPI spec (yaml)", "Operation and schema yaml, plus example payloads under openapi/. Check it matches the controller and DTOs."),
    ("schema", "Collections / schema", "Documents, entities and migrations. Check indexes, defaults and existing rows."),
    ("logic", "Logic flow", "Built from the diff: calls are matched by method name and receiver, so reflection or lambda calls can be missing."),
    ("test", "Tests", "Unit, web-mvc and E2E tests in this PR."),
    ("other", "Config and other", "Properties, build files, docs and anything else."),
]


def categorise(path):
    p = path.lower()
    if "/src/test/" in "/" + p or p.startswith("src/test/"):
        return "test"
    if "openapi/" in p or (p.endswith((".yaml", ".yml")) and "application" not in p):
        return "openapi"
    if p.startswith("database/") or "/document/" in p or "/entity/" in p or "/migration/" in p:
        return "schema"
    if p.endswith(".java") and ("/dto/" in p or "/enums/" in p or p.endswith(("dto.java", "enum.java"))):
        return "dto"
    if p.endswith(".java"):
        return "logic"
    return "other"


def pr_detail(repo, pr_id, force=False):
    v = bb("GET", f"/{repo}/pullrequests/{pr_id}", params={"fields": PR_FIELDS})
    pr = summarise_pr(repo, v)
    pr["description"] = v.get("description") or ""
    key = f"{repo}:{pr_id}:{pr['sha']}"
    with _lock:
        cached = _detail_cache.get(key)
    if cached and not force:
        detail = cached
    else:
        ensure_commits(repo, pr)
        base, paths = merge_diff_spec(repo, pr["dest"], pr["sha"])
        raw = pr_diff(repo, base, pr["sha"], paths, "-M", "-U1000000", "--no-color")
        files = parse_full_diff(raw)
        test_texts, java = [], []
        for f in files:
            f["section"] = categorise(f["path"])
            if f["section"] == "test" and f["status"] != "D":
                test_texts.append("\n".join(r["x"] for r in f["rows"] if r["t"] != "-"))
            if f["section"] == "logic" and f["status"] != "D" and f["path"].endswith(".java"):
                java.append({"path": f["path"], "rows": f["rows"],
                             "headSrc": git(repo, "show", f"{pr['sha']}:{f['path']}")})
        flow = javaflow.build_flow(java, test_texts)
        detail = {"base": base, "paths": paths, "files": files, "flow": flow,
                  "sections": [{"key": k, "title": t, "hint": h} for k, t, h in SECTIONS]}
        with _lock:
            _detail_cache[key] = detail
    pr["group"] = group_key(repo, pr["source"])
    pr["siblings"] = siblings(repo, pr["source"])
    return {"pr": pr, **detail, "review": load_review(repo, pr), "chat": load_chat(pr["group"]),
            "job": _jobs.get(pr["group"]), "ai": ai_summary(pr)}


# ---------------------------------------------------------------- agent

def group_key(repo, source):
    return re.sub(r"[^\w.-]", "_", f"{repo}__{source}")


def load_chat(group):
    f = DATA / "chat" / f"{group}.json"
    return json.loads(f.read_text()) if f.exists() else {"session": None, "messages": []}


def save_chat(group, chat):
    (DATA / "chat" / f"{group}.json").write_text(json.dumps(chat, indent=1))


def add_msg(group, role, text, status="done"):
    chat = load_chat(group)
    chat["messages"].append({"role": role, "text": text, "status": status, "at": time.time()})
    save_chat(group, chat)


def load_review(repo, pr):
    f = DATA / "reviews" / f"{group_key(repo, pr['source'])}__{pr['sha'][:12]}.json"
    return json.loads(f.read_text()) if f.exists() else None


FINDING = re.compile(r"^\s*[-*]\s*`?([\w./-]+\.\w+):(\d+)`?\s*[-:—]+\s*(?:\[?(blocker|major|minor|nit)\]?\s*[:-]?\s*)?(.+)$",
                     re.I | re.M)

AGENT_TOOLS = ["Read", "Grep", "Glob"] + [f"Bash({p}{c}:*)" for p in ("", "rtk ")
                                         for c in ("git diff", "git show", "git log", "git grep", "git merge-base",
                                                   "wc")]


def write_diff_file(repo, pr, base, paths=None):
    """Save the PR diff where the agent can Read it without needing Bash approval.
    Keyed by base too: when dest moves, the same head can have a different merge diff."""
    d = DATA / "ctx"
    d.mkdir(exist_ok=True)
    f = d / f"{group_key(repo, pr['source'])}__{pr['sha'][:12]}__{base[:12]}{'f' if paths is not None else ''}.diff"
    if not f.exists():
        note = ""
        if paths is not None:
            note = (f"# Several merge bases with {pr['dest']}: only the {len(paths)} file(s) that still differ from "
                    f"{pr['dest']}'s tip are shown; files the target already has were left out.\n")
        stat = pr_diff(repo, base, pr["sha"], paths, "--stat=200")
        f.write_text(note + stat + "\n" + pr_diff(repo, base, pr["sha"], paths, "-M", "--no-color"))
    return f


def run_claude(group, repo, prompt, new_session=False):
    """Run the agent. new_session starts a clean session (reviews), so an earlier review's diff and conclusions
    cannot leak into this one; it then becomes the chat's session, so follow-up questions continue from it."""
    chat = load_chat(group)
    session = None if new_session else chat.get("session")
    new_id = str(uuid.uuid4())
    cmd = ["claude", "-p", prompt, "--output-format", "json", "--add-dir", str(DATA / "ctx"),
           "--allowedTools", *AGENT_TOOLS]
    model = review_model()
    if model:
        cmd += ["--model", model]
    cmd += ["--resume", session] if session else ["--session-id", new_id]
    p = subprocess.run(cmd, cwd=str(REPOS[repo]), capture_output=True, timeout=1800)
    out = p.stdout.decode(errors="replace")
    try:
        res = json.loads(out)
    except ValueError:
        return (out or p.stderr.decode(errors="replace"))[-4000:], False
    usage.record("pr-review", res)
    if not session:
        chat = load_chat(group)
        chat["session"] = res.get("session_id") or new_id
        save_chat(group, chat)
    text = (res.get("result") or "").strip()
    if res.get("is_error") or not text:
        # Never fall back to the raw JSON: it was posted to Bitbucket as a "review" on #6100 and #6112.
        denials = [d.get("tool_input", {}).get("command") or d.get("tool_name")
                   for d in res.get("permission_denials") or []]
        return (f"Agent returned no answer (stop_reason={res.get('stop_reason')}, turns={res.get('num_turns')}"
                f"{', denied: ' + '; '.join(map(str, denials)) if denials else ''})."
                f"{' ' + str(res.get('error')) if res.get('error') else ''}"), False
    return text, True


def pr_context(pr, base, paths=None):
    others = ", ".join(f"#{s['id']} -> {s['dest']}" for s in pr.get("siblings", []))
    diff_file = write_diff_file(pr["repo"], pr, base, paths)
    multi = ("" if paths is None else
             f"The branches have several merge bases, so `git diff {base} {pr['sha']}` also shows files "
             f"{pr['dest']} already has. Review ONLY the files listed in the saved diff; to check one, compare with "
             f"`git diff origin/{pr['dest']} {pr['sha']} -- <path>`.\n")
    return (f"You are reviewing Bitbucket PR #{pr['id']} in {WORKSPACE}/{pr['repo']}: \"{pr['title']}\" "
            f"by {pr['author']}, branch {pr['source']} -> {pr['dest']} (same branch also open as: {others}).\n"
            f"Base (merge-base) {base}, head {pr['sha']}. The full diff (with a --stat header) is saved at "
            f"{diff_file}: read it with the Read tool first. The working tree is NOT the PR; for a whole file at "
            f"the PR head run `git show {pr['sha']}:<path>` (single command, no pipes, no cd).\n" + multi +
            "Follow the repo's CLAUDE.md / .claude/rules conventions. Read-only: never edit, commit or push.\n")


def start_job(group, kind, fn):
    with _lock:
        if group in _jobs:
            return False
        _jobs[group] = {"kind": kind, "started": time.time()}

    def wrap():
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - surfaced in the chat panel
            add_msg(group, "agent", f"{kind} failed: {e}", "error")
        finally:
            with _lock:
                _jobs.pop(group, None)
    threading.Thread(target=wrap, daemon=True).start()
    return True


DELTA_LIMIT = 60000


def do_review(repo, pr_id, auto=False, delta_of=None):
    """Full review, or (delta_of = an index entry of a related PR) a review of only what differs from it."""
    d = pr_detail(repo, pr_id)
    pr, base, paths = d["pr"], d["base"], d.get("paths")
    group = pr["group"]
    pid = patch_fingerprint(repo, pr, base, paths)
    prev, rdiff = None, ""
    if delta_of:
        prev = read_review_file(delta_of["file"])
        if delta_usable(repo, pr, base, paths, delta_of, prev):
            rdiff = git(repo, "range-diff", f"{delta_of['base']}..{delta_of['sha']}", f"{base}..{pr['sha']}",
                        check=False)
        if not rdiff.strip() or len(rdiff) > DELTA_LIMIT:
            prev, rdiff = None, ""
    mode = f"as a delta against #{delta_of['id']}" if prev else ""
    add_msg(group, "agent", f"Reviewing #{pr_id} at {pr['sha'][:8]}{' ' + mode if mode else ''}…", "working")
    if prev:
        task = (f"This PR carries nearly the same change as #{delta_of['id']} (branch {delta_of['source']}), which was "
                f"already reviewed. That review:\n----\n{prev['text']}\n----\nHow this PR's commits differ from it "
                f"(`git range-diff`):\n```\n{rdiff}\n```\nReview ONLY what differs (conflict resolutions, extra or "
                "missing hunks, a different target branch). Keep the earlier findings that still apply to this PR, with "
                "line numbers re-checked in this PR's head version, and drop those that no longer apply. Verify against "
                "the code before reporting.")
    else:
        task = ("Do a careful code review for correctness bugs, data-integrity risks, missing auth, breaking API "
                "changes, missing tests and convention violations. Verify each finding against the code before "
                "reporting it.")
    prompt = pr_context(pr, base, paths) + task + (
        "\nAnswer in markdown: a 2-4 sentence summary, then a `## Findings` list where EVERY "
        "item is exactly `- path/to/File.java:LINE: [blocker|major|minor|nit] what is wrong and the fix` "
        "(LINE = line number in the head version). Then `## Verdict`: approve, approve with nits, or request changes. "
        "Then `## Human` with exactly one line: `NEEDS-CHECK: <why>` when a person must look closer (any blocker or "
        "major, auth/permission, migrations or data changes, money or emission calculations, prod config, or you are "
        "unsure), otherwise `READY-TO-APPROVE: <one-line reason>`.")
    text, ok = run_claude(group, repo, prompt, new_session=True)
    if ok and not (VERDICT.search(text) and HUMAN.search(text)):
        # An answer without the asked-for sections is not a review: keep it out of the index and off Bitbucket.
        ok, text = False, "Review rejected: the answer has no `## Verdict` or `## Human` line.\n\n" + text
    findings =[{"path": m.group(1), "line": int(m.group(2)), "sev": (m.group(3) or "note").lower(),
                 "text": m.group(4).strip()} for m in FINDING.finditer(text)]
    review = {"sha": pr["sha"], "at": time.time(), "text": text, "ok": ok, "findings": findings, "auto": auto,
              "patch": pid, "model": review_model() or "default"}
    if prev:
        review["deltaOf"] = {"repo": repo, "id": delta_of["id"], "sha": delta_of["sha"]}
    fname = f"{group}__{pr['sha'][:12]}.json"
    (DATA / "reviews" / fname).write_text(json.dumps(review, indent=1))
    if ok and pid:
        index_review(pid, repo, pr, base, fname)
    add_msg(group, "agent", f"Review done ({review['model']}): {len(findings)} findings.\n\n{text}" if ok else text,
            "done" if ok else "error")


# ---------------------------------------------------------------- same change, other branch

PATCH_INDEX = DATA / "reviews" / "by_patch.json"


def delta_usable(repo, pr, base, paths, delta_of, prev):
    """A delta review trusts the earlier review, so only build on a sound one: a full review (not itself a delta
    or a copy, which is how #6100 -> #6101 -> #6112 chained a wrong review), between linear histories
    (range-diff across merge commits is noise) and with one merge base (else base..sha holds dest's commits)."""
    if not prev or not prev.get("ok") or prev.get("deltaOf") or prev.get("copiedFrom") or paths is not None:
        return False
    for rng in (f"{base}..{pr['sha']}", f"{delta_of['base']}..{delta_of['sha']}"):
        if git(repo, "rev-list", "--merges", rng, check=False).strip():
            return False
    return True


def patch_fingerprint(repo, pr, base, paths=None):
    """Content id of the PR's change: equal for cherry-picks of the same change on other branches."""
    diff = pr_diff(repo, base, pr["sha"], paths, "--no-color")
    if not diff.strip():
        return None
    p = subprocess.run(["git", "-C", str(REPOS[repo]), "patch-id", "--stable"], input=diff.encode(),
                       capture_output=True, timeout=120)
    out = p.stdout.decode().split()
    return out[0] if p.returncode == 0 and out else None


def load_patch_index():
    try:
        return json.loads(PATCH_INDEX.read_text()) if PATCH_INDEX.exists() else {}
    except ValueError:
        return {}


def index_review(pid, repo, pr, base, fname):
    with _lock:
        index = load_patch_index()
        index[pid] = {"repo": repo, "id": pr["id"], "sha": pr["sha"], "base": base, "source": pr["source"],
                      "file": fname, "at": time.time()}
        PATCH_INDEX.write_text(json.dumps(index, indent=1))


def read_review_file(fname):
    f = DATA / "reviews" / fname
    try:
        return json.loads(f.read_text()) if f.exists() else None
    except ValueError:
        return None


def branch_stem(source):
    """Ticket key when the branch has one (5.38.0_RC2-PROJ-12_2 and PROJ-12 -> PROJ-12), else the name minus _N."""
    m = re.search(r"[A-Z][A-Z0-9]+-\d+", source)
    return m.group(0) if m else re.sub(r"_\d+$", "", source)


def related_review(index, repo, pr, pid):
    """Latest reviewed change from the same ticket branch family (PROJ-1, PROJ-1_2...) with a different patch."""
    cands = [e for k, e in index.items() if k != pid and e["repo"] == repo
             and branch_stem(e["source"]) == branch_stem(pr["source"]) and e["sha"] != pr["sha"]]
    return max(cands, key=lambda e: e["at"]) if cands else None


def remap_findings(repo, review, detail):
    """Move each finding to the line with the same code in this PR's added lines; 0 = summary only."""
    added = {}
    for f in detail["files"]:
        added[f["path"]] = [(r["n"], r["x"].strip()) for r in f["rows"] if r["t"] == "+"]
    out = []
    for f in review.get("findings", []):
        g = dict(f)
        try:
            code = git(repo, "show", f"{review['sha']}:{f['path']}").splitlines()[f["line"] - 1].strip()
        except (RuntimeError, IndexError):
            code = None
        hits = [n for n, x in added.get(f["path"], []) if code and x == code]
        g["line"] = min(hits, key=lambda n: abs(n - f["line"])) if hits else 0
        out.append(g)
    return out


def copy_review(repo, pr_id, src):
    """Same patch as an already reviewed PR: reuse that review, no AI run."""
    d = pr_detail(repo, pr_id)
    pr = d["pr"]
    orig = read_review_file(src["file"])
    review = {"sha": pr["sha"], "at": time.time(), "text": orig["text"], "ok": True, "auto": True,
              "findings": remap_findings(repo, orig, d), "patch": orig.get("patch"),
              "copiedFrom": {"repo": src["repo"], "id": src["id"], "sha": src["sha"]}}
    (DATA / "reviews" / f"{pr['group']}__{pr['sha'][:12]}.json").write_text(json.dumps(review, indent=1))
    add_msg(pr["group"], "agent", f"Same change as #{src['id']} ({src['sha'][:8]}): reused its review, no new AI run.\n\n"
            + orig["text"])


def auto_review_pr(repo, pr_id):
    """Copy when the change is identical to a reviewed one, review only the delta when it is a close relative,
    otherwise review in full."""
    d = pr_detail(repo, pr_id)
    pr = d["pr"]
    pid = patch_fingerprint(repo, pr, d["base"], d.get("paths"))
    index = load_patch_index()
    src = index.get(pid) if pid else None
    if src and src["repo"] == repo and src["sha"] != pr["sha"]:
        orig = read_review_file(src["file"])
        if orig and orig.get("ok"):
            return copy_review(repo, pr_id, src)
    do_review(repo, pr_id, auto=True, delta_of=related_review(index, repo, pr, pid) if pid else None)


# ---------------------------------------------------------------- auto review

AUTO_FILE = DATA / "autoreview.json"
AUTO_INTERVAL = int(os.environ.get("PR_AUTO_REVIEW_INTERVAL", "120"))
AUTO_MAX_ATTEMPTS = 2
VERDICT = re.compile(r"^#+\s*Verdict\s*\n+\s*[*_]*(.+?)[*_.]*\s*$", re.I | re.M)
SEV_ORDER = ["blocker", "major", "minor", "nit", "note"]
HUMAN = re.compile(r"^\s*[-*`]*\s*(NEEDS-CHECK|READY-TO-APPROVE)\s*[:\-]+\s*(.+?)`?\s*$", re.M)
EMAIL_CFG = Path(os.environ.get("PR_REVIEW_EMAIL_CFG", str(HOME / ".config/pr-review/email.json")))
# Microsoft Teams "Workflows" (Power Automate) webhook URL, one line, chmod 600. The URL carries its own secret
# signature, so it lives outside the code and is never logged.
TEAMS_HOOK = Path(os.environ.get("PR_REVIEW_TEAMS_WEBHOOK_FILE", str(HOME / ".config/pr-review/teams_webhook")))
COMMENT_HEAD = ("🤖 **Automated AI review** of commit `{sha}`, posted by a bot. This is not a human approval; "
                "a person still reviews this PR.\n\n")


def load_auto():
    if AUTO_FILE.exists():
        try:
            return json.loads(AUTO_FILE.read_text())
        except ValueError:
            pass
    return {"enabled": os.environ.get("PR_AUTO_REVIEW", "1") != "0", "attempts": {}}


def auto_defaults(cfg):
    cfg.setdefault("attempts", {})
    cfg.setdefault("posted", {})         # "repo#id" -> sha already commented on
    cfg.setdefault("emailed", {})        # "group__sha" -> kind already emailed
    cfg.setdefault("post_comments", True)
    cfg.setdefault("auto_approve", False)  # approve PRs the board shows as "Safe to approve"; never merges
    cfg.setdefault("auto_approved", {})    # "repo#id" -> sha approved automatically
    cfg.setdefault("review_model", config.REVIEW_MODEL)  # claude --model for reviews and Ask agent; "" = Claude Code default
    cfg.setdefault("email_on", ["needs-check", "ready-to-approve", "failed"])
    cfg.setdefault("teams_notify", True)  # post review results and auto-approvals to Teams when a webhook is saved
    cfg.setdefault("teamed", {})          # "group__sha" -> kind already posted to Teams
    return cfg


MODEL_RE = re.compile(r"[\w.\-\[\]]{0,80}")


def review_model():
    m = auto_defaults(load_auto()).get("review_model") or ""
    return m if MODEL_RE.fullmatch(m) else ""


def save_auto(cfg):
    AUTO_FILE.write_text(json.dumps(cfg, indent=1))


def ai_summary(pr):
    """What the board shows for a PR: running, reviewed (findings + verdict) or not yet."""
    group = group_key(pr["repo"], pr["source"])
    if group in _jobs:
        return {"state": "running", "kind": _jobs[group]["kind"]}
    review = load_review(pr["repo"], pr)
    if not review and NO_AI_REPOS.fullmatch(pr["repo"]):
        return {"state": "off", "why": "AI review is off for this repo (config repos can hold secrets); review it yourself"}
    if not review:
        tries = load_auto().get("attempts", {}).get(f"{group}__{pr['sha'][:12]}", 0)
        if tries >= AUTO_MAX_ATTEMPTS:
            return {"state": "error", "why": f"automatic review gave up after {tries} attempts"}
        return {"state": "pending"}
    if not review.get("ok"):
        return {"state": "error", "why": (review.get("text") or "")[:200]}
    sevs = [f["sev"] for f in review.get("findings", [])]
    m = VERDICT.search(review.get("text", ""))
    return {"state": "done", "findings": len(sevs), "at": review.get("at"),
            "worst": min(sevs, key=SEV_ORDER.index) if sevs else None,
            "counts": {k: sevs.count(k) for k in SEV_ORDER if k in sevs},
            "verdict": m.group(1).strip()[:80] if m else None,
            "human": human_call(review.get("text", ""), sevs),
            "copiedFrom": (review.get("copiedFrom") or {}).get("id"), "deltaOf": (review.get("deltaOf") or {}).get("id")}


def human_call(text, sevs):
    """needs-check / ready-to-approve with the reason; a blocker or major always needs a check."""
    m = HUMAN.search(text)
    kind, why = (m.group(1).lower(), m.group(2).strip()) if m else ("needs-check", "the review gave no Human line")
    if kind == "ready-to-approve" and {"blocker", "major"} & set(sevs):
        kind, why = "needs-check", "blocker/major findings: " + why
    return {"kind": kind, "why": why[:300]}


def needs_auto_review(pr, cfg):
    if pr.get("draft") or pr.get("myState") == "approved" or NO_AI_REPOS.fullmatch(pr["repo"]):
        return False
    review = load_review(pr["repo"], pr)
    if review and review.get("ok"):
        return False
    key = f"{group_key(pr['repo'], pr['source'])}__{pr['sha'][:12]}"
    return cfg["attempts"].get(key, 0) < AUTO_MAX_ATTEMPTS


def post_ai_comments(pr, review):
    """One summary comment, plus inline comments on added lines for blocker/major/minor. Once per PR + commit."""
    if not review.get("ok") or not VERDICT.search(review.get("text", "")):
        raise ValueError(f"review of {pr['repo']}#{pr['id']} is not a finished review, not posting it")
    d = pr_detail(pr["repo"], pr["id"])
    added = {(f["path"], r["n"]) for f in d["files"] for r in f["rows"] if r["t"] == "+"}
    head = COMMENT_HEAD.format(sha=pr["sha"][:8])
    if review.get("copiedFrom"):
        c = review["copiedFrom"]
        head += (f"_Same change as #{c['id']} (commit `{c['sha'][:8]}`): its review is reused here without a new AI "
                 f"run. Line numbers in the text refer to #{c['id']}._\n\n")
    elif review.get("deltaOf"):
        head += f"_Reviewed as a delta against #{review['deltaOf']['id']}, which carries nearly the same change._\n\n"
    bb("POST", f"/{pr['repo']}/pullrequests/{pr['id']}/comments", {"content": {"raw": head + review["text"]}})
    inline = 0
    for f in review.get("findings", []):
        if f["sev"] not in ("blocker", "major", "minor") or not f["line"] or (f["path"], f["line"]) not in added:
            continue
        try:
            bb("POST", f"/{pr['repo']}/pullrequests/{pr['id']}/comments",
               {"content": {"raw": f"🤖 **[{f['sev']}]** {f['text']}"}, "inline": {"path": f["path"], "to": f["line"]}})
            inline += 1
        except BitbucketError as e:
            log(f"auto review: inline comment {pr['id']} {f['path']}:{f['line']} failed: {e}")
    return inline


def send_email(subject, body):
    """SMTP through curl (python may lack the ssl module). Config: ~/.config/pr-review/email.json, chmod 600."""
    if not EMAIL_CFG.exists():
        log(f"email skipped: {EMAIL_CFG} not found")
        return False
    c = json.loads(EMAIL_CFG.read_text())
    rcpts = [a.strip() for a in c["to"].split(",") if a.strip()]
    subject = re.sub(r"[\r\n]+", " ", subject)
    msg = (f"From: {c['from']}\r\nTo: {', '.join(rcpts)}\r\nSubject: {subject}\r\n"
           "Content-Type: text/plain; charset=utf-8\r\n\r\n" + body.replace("\n", "\r\n"))
    msg_file = DATA / "cache" / f"mail-{uuid.uuid4().hex}.eml"
    msg_file.write_text(msg)
    conf = (f'url = "{c["smtp_url"]}"\nuser = "{c["user"]}:{c["password"]}"\nmail-from = "{c["from"]}"\n'
            + "".join(f'mail-rcpt = "{a}"\n' for a in rcpts) + f'upload-file = "{msg_file}"\nssl-reqd\nsilent\nshow-error\n')
    try:
        p = subprocess.run(["curl", "-K", "-"], input=conf.encode(), capture_output=True, timeout=60)
    finally:
        msg_file.unlink(missing_ok=True)
    if p.returncode != 0:
        log(f"email failed: {p.stderr.decode(errors='replace')[:200]}")
    return p.returncode == 0


EMAIL_RE = re.compile(r"^[^@\s\"\\,]+@[^@\s\"\\,]+\.[^@\s\"\\,]+$")


def email_settings():
    """What the page may see: never the password."""
    if not EMAIL_CFG.exists():
        return {"configured": False}
    c = json.loads(EMAIL_CFG.read_text())
    return {"configured": True, "smtp_url": c.get("smtp_url", ""), "user": c.get("user", ""),
            "from": c.get("from", ""), "to": c.get("to", ""), "hasPassword": bool(c.get("password"))}


def save_email_settings(body):
    """Validate and write the email config (chmod 600). An empty password keeps the saved one."""
    old = json.loads(EMAIL_CFG.read_text()) if EMAIL_CFG.exists() else {}
    c = {k: (body.get(k) or "").strip() for k in ("smtp_url", "user", "from", "to")}
    c["password"] = body.get("password") or old.get("password", "")
    for k, v in c.items():
        if any(ch in v for ch in '"\\\r\n'):
            raise ValueError(f"{k} may not contain quotes, backslashes or line breaks")
    if not re.fullmatch(r"smtps?://[\w.-]+(:\d+)?/?", c["smtp_url"]):
        raise ValueError("SMTP server must look like smtps://smtp.gmail.com:465")
    if not c["user"] or not c["password"]:
        raise ValueError("SMTP user and password are required")
    if not EMAIL_RE.match(c["from"]):
        raise ValueError("sender address is not a valid email")
    to = [a.strip() for a in c["to"].split(",") if a.strip()]
    if not to or not all(EMAIL_RE.match(a) for a in to):
        raise ValueError("recipient must be one or more valid emails, comma-separated")
    c["to"] = ", ".join(to)
    EMAIL_CFG.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(EMAIL_CFG.parent, 0o700)
    fd = os.open(EMAIL_CFG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(c, f, indent=1)
    os.chmod(EMAIL_CFG, 0o600)
    log("email settings saved")
    return email_settings()


def escalate(pr, siblings_prs, summary, cfg):
    """Email when a person has to act: a closer check, an approval, or a review that keeps failing."""
    key = f"{group_key(pr['repo'], pr['source'])}__{pr['sha'][:12]}"
    kind = summary["human"]["kind"] if summary["state"] == "done" else "failed"
    if kind == "failed" and cfg["attempts"].get(key, 0) < AUTO_MAX_ATTEMPTS:
        return  # wait for the retry
    patch = (load_review(pr["repo"], pr) or {}).get("patch")
    mail_key = f"patch:{patch}" if patch and kind != "failed" else key  # one email per change, not per branch
    if kind not in cfg["email_on"] or cfg["emailed"].get(mail_key) == kind:
        return
    key = mail_key
    links = "\n".join(f"  #{p['id']} -> {p['dest']}: {p['url']}" for p in siblings_prs)
    board_link = f"http://localhost:{PORT}/review#{pr['repo']}/{pr['id']}"
    review = load_review(pr["repo"], pr) or {}
    gist = re.split(r"^#+\s*Findings", review.get("text", ""), maxsplit=1, flags=re.M)[0].strip()[:800]
    title = {"needs-check": "Needs your check", "ready-to-approve": "Ready for your approval",
             "failed": "AI review failed"}[kind]
    if kind == "failed":
        detail = "The automated review failed twice for this commit. Review it manually or press Re-run review."
    else:
        counts = ", ".join(f"{n} {k}" for k, n in summary["counts"].items()) or "no findings"
        detail = (f"Why: {summary['human']['why']}\nFindings: {counts}\nVerdict: {summary.get('verdict') or '-'}\n"
                  f"Comments posted on Bitbucket: {'yes' if cfg['post_comments'] else 'no'}\n\nAI summary:\n{gist or '-'}")
    action = "Open it, read the AI summary, then press Approve" if kind == "ready-to-approve" else "Open it and check"
    body = (f"{action}: {board_link}\n\n{pr['title']}\n{pr['repo']} {pr['source']} by {pr['author']}, "
            f"commit {pr['sha'][:8]}\n\n{detail}\n\nPRs on Bitbucket:\n{links}\n")
    if send_email(f"[PR #{pr['id']}] {title}: {pr['title']}"[:180], body):
        cfg["emailed"][key] = kind
        save_auto(cfg)


def after_review(pr, same, review, cfg):
    if review.get("sha") != pr["sha"]:
        return
    if cfg["post_comments"]:
        for p in same:
            tag = f"{p['repo']}#{p['id']}"
            if cfg["posted"].get(tag) == p["sha"]:
                continue
            try:
                n = post_ai_comments(p, review)
                cfg["posted"][tag] = p["sha"]
                save_auto(cfg)
                log(f"auto review: commented on {tag} ({n} inline)")
            except Exception as e:  # noqa: BLE001 - retried next loop
                log(f"auto review: comment on {tag} failed: {e}")
    escalate(pr, same, ai_summary(pr), cfg)
    teams_review(pr, same, cfg)


def list_review(repo, pr_id):
    if NO_AI_REPOS.fullmatch(repo):
        raise ValueError(f"AI review is off for {repo}")
    """The list's Re-review / Review now button: the same as an automatic review, so with "AI comments" on the result
    is posted to every open PR of this branch at this commit (approved ones included), like the loop would."""
    pr = pr_detail(repo, pr_id)["pr"]
    old = load_review(repo, pr)
    if old and old.get("ok"):
        # asked again for a commit that already has a review: a fresh full run, and its result is posted anew
        do_review(repo, pr_id, auto=True)
        cfg = auto_defaults(load_auto())
        cfg["posted"].pop(f"{repo}#{pr_id}", None)
        cfg["teamed"].pop(f"{group_key(repo, pr['source'])}__{pr['sha'][:12]}", None)
        save_auto(cfg)
    else:
        auto_review_pr(repo, pr_id)
    review = load_review(repo, pr)
    if not (review and review.get("ok")):
        return
    group = group_key(repo, pr["source"])
    try:
        prs = board(force=True)["prs"]
    except BitbucketError as e:  # the list is only needed for sibling PRs; still post on this one
        log(f"list review: PR list unavailable ({e}), posting on #{pr_id} only")
        prs = []
    same = [p for p in prs if group_key(p["repo"], p["source"]) == group and p["sha"] == pr["sha"]]
    after_review(pr, same or [pr], review, auto_defaults(load_auto()))


def unsafe_reason(pr):
    """None when the PR is safe to approve, else why not. Server copy of the board's badge (static/app.js safety()):
    AI says ready-to-approve for this exact commit, CI green, not a draft, still open."""
    if pr.get("state", "OPEN") != "OPEN":
        return f"PR is {pr['state'].lower()}"
    if pr.get("draft"):
        return "PR is a draft"
    ai = ai_summary(pr)
    if ai.get("state") != "done":
        return f"no AI review of commit {pr['sha'][:8]} yet (new commits need a new review)"
    if ai["human"]["kind"] != "ready-to-approve":
        return f"AI says it needs a check: {ai['human'].get('why') or ''}".strip()
    if pr.get("ci") != "successful":
        return f"CI is {pr.get('ci') or 'unknown'}"
    return None


def is_safe_to_approve(pr):
    return unsafe_reason(pr) is None


def live_pr(repo, pid):
    """The PR as Bitbucket has it right now, with its CI state."""
    pr = summarise_pr(repo, bb("GET", f"/{repo}/pullrequests/{pid}", params={"fields": PR_FIELDS}))
    pr["ci"] = ci_state(repo, pr["sha"])["state"]
    return pr


def auto_approve_safe(prs, cfg):
    """Approve (never merge) every safe PR once per head commit. The PR is re-read right before approving, so a
    commit pushed after the review is never approved on the strength of the old review."""
    if not cfg.get("auto_approve"):
        return
    for p in prs:
        tag = f"{p['repo']}#{p['id']}"
        if p.get("myState") == "approved" or cfg["auto_approved"].get(tag) == p["sha"] or not is_safe_to_approve(p):
            continue
        try:
            live = live_pr(p["repo"], p["id"])
            if live["state"] != "OPEN" or live["sha"] != p["sha"] or live.get("myState") == "approved" \
                    or not is_safe_to_approve(live):
                continue
            bb("POST", f"/{p['repo']}/pullrequests/{p['id']}/approve")
        except BitbucketError as e:
            log(f"auto approve: {tag} failed: {e}")
            continue
        cfg["auto_approved"][tag] = p["sha"]
        _just_approved[tag] = (p["sha"], time.time())
        save_auto(cfg)
        why = ai_summary(p)["human"]["why"]
        log(f"auto approve: approved {tag} at {p['sha'][:8]}")
        add_msg(group_key(p["repo"], p["source"]), "board",
                f"auto-approved #{p['id']} at {p['sha'][:8]} (safe to approve: {why})", "done")
        notify(f"Auto-approved #{p['id']}", f"{p['title']}\n{why}")
        if cfg.get("teams_notify"):
            send_teams(f"👍 Auto-approved: #{p['id']} {p['title']}"[:200],
                       [("Repo", p["repo"]), ("Branch", f"{p['source']} → {p['dest']}"), ("Author", p.get("author", "").strip()),
                        ("Commit", p["sha"][:8]), ("Why", why)],
                       [(f"#{p['id']} on Bitbucket", p.get("url"))], "Approved by the board because it was safe to "
                       "approve (AI ready-to-approve, CI green). Not merged.")
        if EMAIL_CFG.exists():
            send_email(f"[PR #{p['id']}] Auto-approved: {p['title']}"[:180],
                       f"Approved automatically because it was safe to approve (AI ready-to-approve, CI green).\n"
                       f"Not merged.\n\n{p['title']}\n{p['repo']} {p['source']} -> {p['dest']} by {p['author']}, "
                       f"commit {p['sha'][:8]}\nAI: {why}\n\n{p.get('url', '')}\n")
    with _lock:
        _board_cache["at"] = 0


def teams_ready():
    return TEAMS_HOOK.exists() and TEAMS_HOOK.read_text().strip().startswith("https://")


def send_teams(title, facts, links, note=""):
    """Post one Adaptive Card to the Teams webhook. facts: [(label, value)], links: [(label, url)]. The URL is handed
    to curl on stdin, so it shows up in neither the process list nor the log."""
    if not teams_ready():
        return False
    body = [{"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium", "wrap": True},
            {"type": "FactSet", "facts": [{"title": k, "value": str(v)} for k, v in facts if v not in (None, "")]}]
    if note:
        body.append({"type": "TextBlock", "text": note, "wrap": True, "isSubtle": True})
    card = {"type": "AdaptiveCard", "version": "1.4", "msteams": {"width": "Full"}, "body": body,
            "actions": [{"type": "Action.OpenUrl", "title": t, "url": u} for t, u in links if u][:6]}
    html = "<br>".join([f"<b>{escape(title)}</b>"] + [f"{escape(k)}: {escape(str(v))}" for k, v in facts if v]
                       + ([escape(note)] if note else []) + [f'<a href="{escape(u)}">{escape(t)}</a>' for t, u in links if u])
    payload = json.dumps({"type": "message", "text": html,
                          "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]})
    conf = f'url = "{TEAMS_HOOK.read_text().strip()}"\nrequest = "POST"\nheader = "Content-Type: application/json"\n' \
           'silent\nshow-error\nmax-time = 30\noutput = "/dev/null"\nwrite-out = "%{http_code}"\n'
    msg = DATA / "cache" / f"teams-{uuid.uuid4().hex}.json"
    msg.parent.mkdir(parents=True, exist_ok=True)
    msg.write_text(payload)
    try:
        p = subprocess.run(["curl", "-K", "-", "--data-binary", f"@{msg}"], input=conf.encode(), capture_output=True,
                           timeout=60)
    finally:
        msg.unlink(missing_ok=True)
    code = p.stdout.decode().strip()
    if code not in ("200", "202"):
        log(f"teams: post failed (HTTP {code or '-'}) {p.stderr.decode(errors='replace')[:150]}")
        return False
    return True


def teams_review(pr, same, cfg):
    """One Teams card per branch + commit once its review is final: ready to approve, needs a check, or failed."""
    s = ai_summary(pr)
    if not cfg.get("teams_notify") or s["state"] not in ("done", "error"):
        return
    key = f"{group_key(pr['repo'], pr['source'])}__{pr['sha'][:12]}"
    kind = s["human"]["kind"] if s["state"] == "done" else "failed"
    if kind == "failed" and cfg["attempts"].get(key, 0) < AUTO_MAX_ATTEMPTS:
        return  # wait for the retry
    if cfg["teamed"].get(key) == kind:
        return
    head = {"ready-to-approve": "✅ Ready to approve", "needs-check": "⚠️ Needs your check",
            "failed": "❌ AI review failed"}.get(kind, kind)
    counts = ", ".join(f"{n} {k}" for k, n in (s.get("counts") or {}).items()) or ("-" if kind == "failed" else "none")
    facts = [("Repo", pr["repo"]), ("Branch", f"{pr['source']} → " + ", ".join(p["dest"] for p in same)),
             ("Author", pr.get("author", "").strip()), ("Commit", pr["sha"][:8]), ("Findings", counts),
             ("Verdict", s.get("verdict")), ("Why", (s.get("human") or {}).get("why") or s.get("why")),
             ("Bitbucket comment", "posted" if cfg["post_comments"] and kind != "failed" else "no")]
    links = [(f"#{p['id']} → {p['dest']}", p.get("url")) for p in same]
    if send_teams(f"{head}: #{pr['id']} {pr['title']}"[:200], facts, links):
        cfg["teamed"][key] = kind
        save_auto(cfg)
        log(f"teams: posted {kind} for {pr['repo']}#{pr['id']}")


def notify(title, body):
    try:
        subprocess.run(["notify-send", "-a", "PR review", title, body], timeout=5, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        pass


def enforce_limit():
    """Pause Auto AI review when the weekly token limit is reached; resume it once usage drops below again."""
    st = usage.status()
    cfg = auto_defaults(load_auto())
    if st["over"] and cfg.get("enabled"):
        cfg["enabled"] = False
        save_auto(cfg)
        usage.set_paused(True)
        msg = f"{st['pct']}% of the weekly token limit used ({st['used']:,} of {st['weekly_tokens']:,})"
        log(f"auto review paused: {msg}")
        notify("Auto AI review paused", msg)
        st = usage.status()
    elif st["paused"] and not st["over"]:
        cfg["enabled"] = True
        save_auto(cfg)
        usage.set_paused(False)
        log(f"auto review resumed: token usage back to {st['pct']}%")
        st = usage.status()
    return st


def auto_review_loop():
    """Review every PR waiting for me once per head commit, one at a time; then comment and email (after_review)."""
    time.sleep(15)
    while True:
        try:
            enforce_limit()
        except Exception as e:  # noqa: BLE001 - keep the loop alive
            log(f"token limit check failed: {e}")
        cfg = auto_defaults(load_auto())
        if cfg.get("enabled"):
            try:
                prs = board(force=True)["prs"]
            except Exception as e:  # noqa: BLE001 - keep the loop alive
                log(f"auto review: board failed: {e}")
                prs = []
            seen = set()
            for pr in prs:
                group = group_key(pr["repo"], pr["source"])
                key = f"{group}__{pr['sha'][:12]}"
                if key in seen or group in _jobs:
                    continue
                seen.add(key)  # siblings (same branch + sha) share one review
                same = [p for p in prs if group_key(p["repo"], p["source"]) == group and p["sha"] == pr["sha"]
                        and not p.get("draft") and p.get("myState") != "approved"]
                if not same:
                    continue
                pr = same[0]
                if not needs_auto_review(pr, cfg):
                    review = load_review(pr["repo"], pr)
                    if review and review.get("ok") and review.get("auto"):
                        after_review(pr, same, review, cfg)  # catches up a comment/email a restart missed
                    continue
                if enforce_limit()["over"] or not load_auto().get("enabled"):
                    break
                cfg["attempts"][key] = cfg["attempts"].get(key, 0) + 1
                save_auto(cfg)
                log(f"auto review: {pr['repo']}#{pr['id']} at {pr['sha'][:8]}")
                if not start_job(group, "auto-review", lambda r=pr["repo"], i=pr["id"]: auto_review_pr(r, i)):
                    continue
                while group in _jobs:
                    time.sleep(5)
                cfg = auto_defaults(load_auto())
                review = load_review(pr["repo"], pr)
                if review and review.get("ok"):
                    s = ai_summary(pr)
                    worst = f", worst {s['worst']}" if s["worst"] else ""
                    notify(f"AI review #{pr['id']}: {s['findings']} findings{worst}",
                           f"{pr['title']}\n{s['human']['kind']}: {s['human']['why']}")
                    after_review(pr, same, review, cfg)
                else:
                    log(f"auto review: {pr['repo']}#{pr['id']} failed (attempt {cfg['attempts'][key]})")
                    escalate(pr, same, {"state": "error"}, cfg)
            try:
                auto_approve_safe(prs, auto_defaults(load_auto()))
            except Exception as e:  # noqa: BLE001 - keep the loop alive
                log(f"auto approve: {e}")
        _wake.wait(AUTO_INTERVAL)
        _wake.clear()


WATCH_INTERVAL = int(os.environ.get("PR_WATCH_INTERVAL", "120"))
WATCH_BACKOFF = 300  # Bitbucket answered 429: one list call per repo per pass adds up fast with many repos


def watch_signature():
    """Head commit and last update of every open PR waiting for me (one light call per repo), plus the CI state of
    PRs whose CI was still running, so a finished build is noticed too."""
    sig = {}
    for repo in BOARD_REPOS:
        vals = bb("GET", f"/{repo}/pullrequests", params={
            "q": f'state="OPEN" AND reviewers.uuid="{ME}"', "pagelen": 50,
            "fields": "values.id,values.source.commit.hash,values.updated_on,values.title"}).get("values", [])
        for v in vals:
            sig[f"{repo}#{v['id']}"] = {"sha": v["source"]["commit"]["hash"], "updated": v["updated_on"],
                                        "title": v.get("title", "")}
    cached = {f"{p['repo']}#{p['id']}": p for p in (_board_cache.get("data") or {}).get("prs", [])}
    for tag, s in sig.items():
        p = cached.get(tag)
        if p and p["sha"] == s["sha"] and p.get("ci") in ("inprogress", "none", "unknown"):
            s["ci"] = ci_state(p["repo"], p["sha"])["state"]
        elif p:
            s["ci"] = p.get("ci")
    return sig


def describe_changes(old, new):
    out = []
    for tag, s in new.items():
        o = old.get(tag)
        if not o:
            out.append(f"{tag} new: {s['title'][:60]}")
        elif o["sha"] != s["sha"]:
            out.append(f"{tag} new commit {s['sha'][:8]}")
        elif o.get("ci") != s.get("ci") and s.get("ci"):
            out.append(f"{tag} CI {s['ci']}")
        elif o["updated"] != s["updated"]:
            out.append(f"{tag} updated")
    out += [f"{tag} closed or merged" for tag in old if tag not in new]
    return out


def watch_loop():
    """Notice pushes, new PRs, finished builds and closed PRs within WATCH_INTERVAL seconds: refresh the board and
    start an auto-review pass at once (it reviews only commits without a review, and re-checks Safe to approve)."""
    time.sleep(20)
    while True:
        try:
            sig = watch_signature()
            if _watch["sig"] is not None and sig != _watch["sig"]:
                changes = describe_changes(_watch["sig"], sig)
                if changes:
                    log("PR changes: " + "; ".join(changes))
                    _watch["changes"] = ([{"at": time.time(), "text": c} for c in changes] + _watch["changes"])[:20]
                board(force=True)
                _wake.set()
            _watch.update(sig=sig, at=time.time())
        except Exception as e:  # noqa: BLE001 - keep the loop alive
            log(f"watch: {e}")
            if "-> 429" in str(e):
                log(f"watch: Bitbucket rate limit, pausing the watcher for {WATCH_BACKOFF}s")
                time.sleep(WATCH_BACKOFF)
        time.sleep(WATCH_INTERVAL)


def do_ask(repo, pr_id, question):
    d = pr_detail(repo, pr_id)
    pr = d["pr"]
    add_msg(pr["group"], "you", question)
    first = not load_chat(pr["group"]).get("session")
    prompt = (pr_context(pr, d["base"], d.get("paths")) if first else "") + "Question from the reviewer:\n" + question
    text, ok = run_claude(pr["group"], repo, prompt)
    add_msg(pr["group"], "agent", text, "done" if ok else "error")


# ---------------------------------------------------------------- actions

def do_action(body):
    repo, kind, ids = body["repo"], body["action"], [int(i) for i in body.get("prs", [])]
    text = (body.get("text") or "").strip()
    if repo not in REPOS or not ids:
        raise ValueError("repo and at least one PR are required")
    results = []
    for pid in ids:
        try:
            if kind == "comment":
                if not text:
                    raise ValueError("comment text is empty")
                payload = {"content": {"raw": text}}
                if body.get("file") and body.get("line") and pid == int(body.get("anchorPr", pid)):
                    payload["inline"] = {"path": body["file"], "to": int(body["line"])}
                r = bb("POST", f"/{repo}/pullrequests/{pid}/comments", payload)
                results.append({"pr": pid, "ok": True, "detail": r.get("links", {}).get("html", {}).get("href", "")})
            elif kind == "request-changes":
                if text:
                    bb("POST", f"/{repo}/pullrequests/{pid}/comments", {"content": {"raw": text}})
                bb("POST", f"/{repo}/pullrequests/{pid}/request-changes")
                results.append({"pr": pid, "ok": True, "detail": "changes requested"})
            elif kind in ("approve", "approve-merge"):
                live = None
                if body.get("requireSafe"):
                    live = live_pr(repo, pid)
                    why = unsafe_reason(live)
                    if why:
                        results.append({"pr": pid, "ok": False, "detail": f"not approved, no longer safe: {why}"})
                        continue
                if text:
                    bb("POST", f"/{repo}/pullrequests/{pid}/comments", {"content": {"raw": text}})
                bb("POST", f"/{repo}/pullrequests/{pid}/approve")
                _just_approved[f"{repo}#{pid}"] = (live["sha"] if live else None, time.time())
                with _lock:
                    _board_cache["at"] = 0
                detail = "approved"
                if kind == "approve-merge":
                    m = bb("POST", f"/{repo}/pullrequests/{pid}/merge",
                           {"type": "pullrequest", "close_source_branch": False})
                    detail = f"approved and merged ({m.get('state', '?')})"
                results.append({"pr": pid, "ok": True, "detail": detail})
            else:
                raise ValueError(f"unknown action {kind}")
        except (BitbucketError, ValueError) as e:
            results.append({"pr": pid, "ok": False, "detail": str(e)})
    group = body.get("group")
    if group:
        lines = [f"#{r['pr']}: {'ok' if r['ok'] else 'FAILED'} – {r['detail']}" for r in results]
        add_msg(group, "board", f"{kind} → " + "; ".join(lines), "done" if all(r["ok"] for r in results) else "error")
    with _lock:
        _board_cache["at"] = 0
    return results


# ---------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        if "/api/" in self.path and not self.path.startswith("/api/pr/"):
            log(f"{self.command} {self.path.split('?')[0]}")

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        try:
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            log(f"{self.command} {self.path.split('?')[0]}: the page closed the connection before the answer")

    def _host_ok(self):
        return self.headers.get("Host", "") in ALLOWED_HOSTS

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "bad host"})
        u = urlparse(self.path)
        try:
            if u.path in ("/", "/agents", "/review"):
                page = "index.html" if u.path == "/review" else "agents.html"
                html = (STATIC / page).read_text().replace("__TOKEN__", TOKEN).replace("__CONFIG__", json.dumps(config.public()))
                return self._send(200, html.encode(), "text/html; charset=utf-8")
            if u.path == "/api/agents":
                return self._send(200, agents.state(agents.load_schedules()))
            if u.path == "/api/tasks":
                return self._send(200, {"tasks": taskrunner.list_tasks()})
            if u.path == "/api/branches":
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                if q.get("repo") not in REPOS:
                    return self._send(400, {"error": "unknown repo"})
                out = {}
                for field in ("base", "targets"):
                    specs = [s.strip() for s in q.get(field, "").split(",") if s.strip()]
                    out[field] = []
                    for spec in specs:
                        try:
                            branch, candidates = taskrunner.resolve_branch(REPOS[q["repo"]], spec)
                            out[field].append({"spec": spec, "branch": branch, "candidates": candidates[:6]})
                        except (ValueError, RuntimeError) as e:
                            out[field].append({"spec": spec, "error": str(e)})
                return self._send(200, out)
            m = re.fullmatch(r"/api/tasks/([\w-]+)", u.path)
            if m:
                task = taskrunner.load(m.group(1))
                return self._send(200 if task else 404, task or {"error": "not found"})
            m = re.fullmatch(r"/api/agents/([\w-]+)/runs(?:/([\w-]+))?", u.path)
            if m:
                if m.group(2):
                    run = agents.get_run(m.group(1), m.group(2))
                    return self._send(200 if run else 404, run or {"error": "not found"})
                return self._send(200, {"runs": agents.load_runs(m.group(1), 30)})
            if u.path.startswith("/static/"):
                f = (STATIC / u.path[len("/static/"):]).resolve()
                if STATIC.resolve() not in f.parents or not f.is_file():
                    return self._send(404, {"error": "not found"})
                ctype = {"js": "text/javascript", "css": "text/css"}.get(f.suffix[1:], "text/plain")
                return self._send(200, f.read_bytes(), ctype + "; charset=utf-8")
            if u.path == "/api/email":
                return self._send(200, email_settings())
            if u.path == "/api/jira":
                return self._send(200, jira.settings())
            if u.path == "/api/usage":
                return self._send(200, usage.status())
            if u.path == "/api/board":
                q = parse_qs(u.query)
                data = board(force="force" in q)
                if "force" in q:
                    _wake.set()  # re-check Safe to approve and review new commits now
                prs = [p | {"ai": ai_summary(p), "group": group_key(p["repo"], p["source"])} for p in data["prs"]]
                return self._send(200, data | {"prs": prs, "jobs": _jobs, "auto": load_auto().get("enabled"),
                                        "autoComment": auto_defaults(load_auto())["post_comments"],
                                        "autoApprove": auto_defaults(load_auto())["auto_approve"],
                                        "teams": teams_ready(), "teamsOn": auto_defaults(load_auto())["teams_notify"],
                                        "reviewModel": auto_defaults(load_auto())["review_model"],
                                        "usage": usage.status(),
                                        "checkedAt": data.get("at"), "watchAt": _watch["at"],
                                        "watchEvery": WATCH_INTERVAL, "changes": _watch["changes"][:5],
                                        "email": EMAIL_CFG.exists(),
                                        "readyTasks": sum(1 for t in taskrunner.list_tasks() if t.get("status") == "ready")})
            m = re.fullmatch(r"/api/pr/([\w-]+)/(\d+)", u.path)
            if m and m.group(1) in REPOS:
                return self._send(200, pr_detail(m.group(1), int(m.group(2)), force="force" in parse_qs(u.query)))
            m = re.fullmatch(r"/api/state/([\w-]+)/(\d+)", u.path)
            if m and m.group(1) in REPOS:  # light poll: chat + review + job, no diff
                v = bb("GET", f"/{m.group(1)}/pullrequests/{m.group(2)}", params={"fields": PR_FIELDS})
                pr = summarise_pr(m.group(1), v)
                g = group_key(m.group(1), pr["source"])
                return self._send(200, {"chat": load_chat(g), "review": load_review(m.group(1), pr),
                                        "job": _jobs.get(g), "sha": pr["sha"], "ai": ai_summary(pr)})
            return self._send(404, {"error": "not found"})
        except Exception as e:  # noqa: BLE001
            log(f"GET {u.path} failed: {e}")
            return self._send(500, {"error": str(e)})

    def do_POST(self):
        if not self._host_ok() or self.headers.get("X-Board-Token") != TOKEN:
            return self._send(403, {"error": "missing or bad board token"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
            repo, pid = body.get("repo"), int(body.get("pr", 0))
            if self.path == "/api/email":
                if body.get("remove"):
                    EMAIL_CFG.unlink(missing_ok=True)
                    return self._send(200, email_settings())
                try:
                    return self._send(200, save_email_settings(body))
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
            if self.path == "/api/jira":
                if body.get("remove"):
                    return self._send(200, jira.remove())
                try:
                    return self._send(200, jira.save(body))
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
            if self.path == "/api/jira/test":
                info = jira.issue((body.get("key") or "").strip().upper())
                return self._send(400 if info.get("error") else 200, info)
            if self.path == "/api/email/test":
                if not EMAIL_CFG.exists():
                    return self._send(400, {"error": "save the email settings first"})
                ok = send_email("[PR review board] Test email",
                                "This is a test from your PR review board. Notifications will arrive like this.\n")
                return self._send(200 if ok else 502, {"ok": ok} if ok else
                                  {"error": "sending failed; check server, user and app password (details in data/server.log)"})
            if self.path == "/api/usage":
                try:
                    usage.save(body)
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                log("token limit settings saved")
                return self._send(200, enforce_limit())
            if self.path == "/api/autoreview":
                cfg = auto_defaults(load_auto())
                if "enabled" in body:
                    usage.set_paused(False)  # your own choice wins over a pause by the token limit
                for k in ("enabled", "post_comments", "auto_approve", "teams_notify"):
                    if k in body:
                        cfg[k] = bool(body[k])
                if "review_model" in body:
                    model = str(body["review_model"] or "").strip()
                    if not MODEL_RE.fullmatch(model):
                        return self._send(400, {"error": "model must be an alias such as opus or a model id"})
                    cfg["review_model"] = model
                    log(f"review model: {model or 'default'}")
                save_auto(cfg)
                log(f"auto review {'on' if cfg['enabled'] else 'off'}")
                return self._send(200, {"enabled": cfg["enabled"], "post_comments": cfg["post_comments"],
                                        "auto_approve": cfg["auto_approve"], "review_model": cfg["review_model"],
                                        "teams_notify": cfg["teams_notify"]})
            if self.path == "/api/actions":
                return self._send(200, {"results": do_action(body)})
            if self.path == "/api/tasks":
                try:
                    task = taskrunner.create(body.get("text"), body.get("repo"), REPOS, body.get("base"),
                                             body.get("branch"), body.get("targets"), body.get("skipPlan"),
                                             body.get("fixVersions"))
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                return self._send(200, {"task": task})
            if self.path == "/api/tasks/lookup":
                try:
                    return self._send(200, taskrunner.lookup(body.get("text"), body.get("repo"), REPOS))
                except (ValueError, RuntimeError) as e:
                    return self._send(400, {"error": str(e)})
            m = re.fullmatch(r"/api/tasks/([\w-]+)/(answer|retry|push|discard|approve|revise|stop|pr|upstream)",
                             self.path)
            if m:
                tid, op = m.groups()
                try:
                    if op == "answer":
                        task = taskrunner.answer(tid, body.get("text"))
                    elif op == "approve":
                        task = taskrunner.approve_plan(tid, body.get("text"))
                    elif op == "revise":
                        task = taskrunner.revise_plan(tid, body.get("text"))
                    elif op == "stop":
                        task = taskrunner.stop(tid)
                    elif op == "pr":
                        task = taskrunner.save_pr(tid, body.get("title"), body.get("description"))
                    elif op == "upstream":
                        task = taskrunner.recheck_upstream(tid)
                    elif op == "retry":
                        task = taskrunner.retry(tid)
                    elif op == "push":
                        task = taskrunner.push_and_open_prs(tid, body.get("title"), body.get("description"),
                                                            body.get("targets") or [], bb)
                        with _lock:
                            _board_cache["at"] = 0
                    else:
                        task = taskrunner.discard(tid)
                except (ValueError, RuntimeError) as e:
                    return self._send(409, {"error": str(e)})
                return self._send(200, {"task": task})
            m = re.fullmatch(r"/api/agents/([\w-]+)/(run|schedule)", self.path)
            if m:
                aid, op = m.groups()
                if op == "schedule":
                    minutes = int(body.get("minutes") or 0)
                    if minutes and minutes < 30:
                        return self._send(400, {"error": "minimum interval is 30 minutes"})
                    s = agents.load_schedules()
                    s[aid] = minutes
                    agents.save_schedules(s)
                    return self._send(200, {"schedule": minutes})
                text = (body.get("text") or "").strip()
                if aid == "supervisor" and body.get("audit"):
                    text = agents.AUDIT_REQUEST
                spec = agents.AGENTS.get(aid)
                if not text and not (spec and spec.get("board")):
                    return self._send(400, {"error": "write what the agent should do first"})
                try:
                    run = agents.start_run(aid, text, body.get("repo"), REPOS, board_context, body.get("followupOf"))
                except ValueError as e:
                    return self._send(409, {"error": str(e)})
                return self._send(200, {"run": run})
            if repo not in REPOS:
                return self._send(400, {"error": "unknown repo"})
            group = body.get("group") or ""
            if self.path == "/api/review":
                job = (lambda: list_review(repo, pid)) if body.get("auto") else (lambda: do_review(repo, pid))
                started = start_job(group, "review", job)
                return self._send(200 if started else 409, {"started": started})
            if self.path == "/api/ask":
                q = (body.get("text") or "").strip()
                if not q:
                    return self._send(400, {"error": "empty question"})
                started = start_job(group, "ask", lambda: do_ask(repo, pid, q))
                return self._send(200 if started else 409, {"started": started})
            return self._send(404, {"error": "not found"})
        except Exception as e:  # noqa: BLE001
            log(f"POST {self.path} failed: {e}")
            return self._send(500, {"error": str(e)})


def board_context():
    """PR list handed to the PR Triage agent (no secrets, only what the board shows)."""
    keep = ("repo", "id", "title", "author", "source", "dest", "sha", "ci", "myState", "approvals", "updated")
    return json.dumps([{k: p.get(k) for k in keep} for p in board(force=True)["prs"]], indent=1)


def main():
    taskrunner.recover_after_restart()
    threading.Thread(target=agents.scheduler_loop, args=(REPOS, board_context, log), daemon=True).start()
    threading.Thread(target=auto_review_loop, daemon=True).start()
    threading.Thread(target=watch_loop, daemon=True).start()
    if DISCOVER_REPOS:
        threading.Thread(target=discover_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    log(f"PR review board on http://localhost:{PORT}/review (reviewer {ME})")
    if os.environ.get("CLAUDECODE"):
        log("WARNING: started inside a Claude Code session; Ask agent / Re-run review will be refused "
            "by claude. Start the server from a normal terminal.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
