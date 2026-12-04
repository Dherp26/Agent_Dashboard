# PR Review Board. Created by Siddharta. MIT License, see LICENSE.
"""Token usage of every `claude -p` run the board starts, and the optional weekly token limit.

Each run's `usage` block is appended to data/usage.jsonl. "Tokens" = input + cache writes + output; cache reads
are kept apart because they are cheap and would hide everything else. The week is a rolling 7 days.
The limit only counts what this board ran, not other Claude Code use on the same account.
"""
import json
import threading
import time
from pathlib import Path

DATA = Path(__file__).parent / "data"
LOG = DATA / "usage.jsonl"
CFG = DATA / "usage_limit.json"
WEEK = 7 * 86400
KEEP = 35 * 86400
DEFAULTS = {"enabled": False, "weekly_tokens": 5_000_000, "threshold_pct": 80, "paused": False}
_lock = threading.Lock()


def record(source, res):
    """`res` is the parsed JSON of `claude -p --output-format json`."""
    if not isinstance(res, dict):
        return
    u = res.get("usage") or {}
    row = {"at": time.time(), "source": source,
           "tokens": sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "output_tokens")),
           "cacheRead": int(u.get("cache_read_input_tokens") or 0), "cost": res.get("total_cost_usd") or 0,
           "models": list((res.get("modelUsage") or {}).keys())}
    with _lock:
        DATA.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as f:
            f.write(json.dumps(row) + "\n")
        if LOG.stat().st_size > 2_000_000:
            keep = [r for r in _read() if r["at"] >= time.time() - KEEP]
            LOG.write_text("".join(json.dumps(r) + "\n" for r in keep))


def _read():
    rows = []
    if LOG.exists():
        for line in LOG.read_text().splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def settings():
    try:
        saved = json.loads(CFG.read_text()) if CFG.exists() else {}
    except ValueError:
        saved = {}
    return DEFAULTS | {k: saved[k] for k in DEFAULTS if k in saved}


def _write(c):
    DATA.mkdir(parents=True, exist_ok=True)
    CFG.write_text(json.dumps(c, indent=1))


def save(body):
    """Validate and store the limit settings sent by the page. Raises ValueError."""
    c = settings()
    if "enabled" in body:
        c["enabled"] = bool(body["enabled"])
    if "weekly_tokens" in body:
        try:
            n = int(body["weekly_tokens"])
        except (TypeError, ValueError):
            raise ValueError("weekly token limit must be a whole number") from None
        if not 10_000 <= n <= 10_000_000_000:
            raise ValueError("weekly token limit must be between 10,000 and 10,000,000,000")
        c["weekly_tokens"] = n
    if "threshold_pct" in body:
        try:
            p = int(body["threshold_pct"])
        except (TypeError, ValueError):
            raise ValueError("threshold must be a whole percent") from None
        if not 1 <= p <= 100:
            raise ValueError("threshold must be between 1 and 100")
        c["threshold_pct"] = p
    _write(c)
    return c


def set_paused(paused):
    c = settings()
    if c["paused"] != paused:
        c["paused"] = paused
        _write(c)


def status():
    c = settings()
    since = time.time() - WEEK
    rows = [r for r in _read() if r.get("at", 0) >= since]
    used = sum(r.get("tokens", 0) for r in rows)
    by_source = {}
    for r in rows:
        s = by_source.setdefault(r.get("source", "other"), {"tokens": 0, "runs": 0, "cost": 0})
        s["tokens"] += r.get("tokens", 0)
        s["runs"] += 1
        s["cost"] = round(s["cost"] + (r.get("cost") or 0), 2)
    pct = round(used * 100 / c["weekly_tokens"], 1) if c["weekly_tokens"] else 0
    return c | {"used": used, "pct": pct, "runs": len(rows), "cost": round(sum(r.get("cost") or 0 for r in rows), 2),
                "cacheRead": sum(r.get("cacheRead", 0) for r in rows), "bySource": by_source,
                "over": c["enabled"] and pct >= c["threshold_pct"]}
