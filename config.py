# Copyright (c) 2026 Siddharta. MIT License — see LICENSE.
"""Settings for your setup, read from config.json next to this file (or $PR_BOARD_CONFIG).

Copy config.example.json to config.json and fill it in. config.json is git-ignored.
"""
import json
import os
from pathlib import Path

_FILE = Path(os.environ.get("PR_BOARD_CONFIG", Path(__file__).parent / "config.json"))
if not _FILE.exists():
    raise SystemExit(f"Missing {_FILE}. Copy config.example.json to config.json and fill it in.")
_C = json.loads(_FILE.read_text())


def _path(p):
    return Path(os.path.expanduser(p))


WORKSPACE = _C["bitbucket"]["workspace"]
ME_UUID = _C["bitbucket"]["me_uuid"]                      # your Bitbucket user uuid, with braces
ME_ACCOUNT = _C["bitbucket"].get("me_account_id", "")    # your Atlassian account id (excluded from reviewers)
CURL_CFG = str(_path(_C["bitbucket"].get("curl_cfg", "~/.config/bitbucket/curl.cfg")))
REPOS = {name: _path(p) for name, p in _C["repos"].items()}
BOARD_REPOS = _C.get("board_repos") or list(REPOS)
DEFAULT_REPO = BOARD_REPOS[0] if BOARD_REPOS else next(iter(REPOS))
DEFAULT_REVIEWERS = _C.get("default_reviewers", {})       # repo -> [account ids]
WORKTREE_ROOT = _path(_C.get("worktree_root", "~/worktrees"))
JIRA_CLOUD_ID = _C.get("jira_cloud_id", "")
TICKET_EXAMPLE = _C.get("ticket_example", "PROJ-123")
PORT = int(os.environ.get("PR_REVIEW_PORT", _C.get("port", 8765)))
