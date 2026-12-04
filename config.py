# PR Review Board. Created by Siddharta. MIT License, see LICENSE.
"""Board settings, read once from config.json next to this file (or the path in PR_REVIEW_CONFIG).

Copy config.example.json to config.json and fill it in. config.json is personal: it is in .gitignore.
Secrets never go here: the Bitbucket token stays in the curl config file, email and Jira settings are
saved by the page under ~/.config/pr-review/.
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).parent
PATH = Path(os.environ.get("PR_REVIEW_CONFIG", ROOT / "config.json"))


def _expand(p):
    return Path(os.path.expandvars(os.path.expanduser(str(p))))


def _load():
    if not PATH.exists():
        sys.exit(f"Missing {PATH}. Copy config.example.json to config.json and fill it in (see README.md).")
    try:
        c = json.loads(PATH.read_text())
    except ValueError as e:
        sys.exit(f"{PATH} is not valid JSON: {e}")
    for key in ("workspace", "me_uuid", "repos"):
        if not c.get(key):
            sys.exit(f"{PATH}: '{key}' is required (see config.example.json)")
    return c


_c = _load()

WORKSPACE = _c["workspace"]
ME = os.environ.get("BITBUCKET_ME", _c["me_uuid"])
ME_ACCOUNT = _c.get("me_account_id", "")
REPOS = {name: _expand(path) for name, path in _c["repos"].items()}
BOARD_REPOS = [r for r in _c.get("board_repos") or list(REPOS) if r in REPOS]
DEFAULT_REPO = BOARD_REPOS[0] if BOARD_REPOS else next(iter(REPOS))
REVIEWERS = _c.get("reviewers", {})
DISCOVER_REPOS = bool(_c.get("discover_repos", False))
NO_AI_REPOS = _c.get("no_ai_repos", r".*-config")
WORKTREE_ROOT = _expand(_c.get("worktree_root", "~/pr-board-worktrees"))
WORKTREE_COPY = _c.get("worktree_copy_files", [])
CURL_CFG = os.environ.get("BITBUCKET_CURL_CFG", str(_expand(_c.get("bitbucket_curl_cfg", "~/.config/bitbucket/curl.cfg"))))
JIRA_SITE = os.environ.get("PR_REVIEW_JIRA_SITE", _c.get("jira_site", ""))
JIRA_CLOUD_ID = _c.get("jira_cloud_id", "")
REVIEW_MODEL = _c.get("review_model", "")
TICKET_EXAMPLE = _c.get("ticket_example", "PROJ-123")


def public():
    """What the page may see."""
    return {"repos": list(REPOS), "boardRepos": BOARD_REPOS, "defaultRepo": DEFAULT_REPO,
            "ticketExample": TICKET_EXAMPLE}
