#!/usr/bin/env bash
# PR Review Board. Created by Siddharta. MIT License, see LICENSE.
# Start the local PR review board on http://localhost:8765/review
set -euo pipefail
cd "$(dirname "$0")"
[ -f config.json ] || { echo "No config.json: cp config.example.json config.json and fill it in (see README.md)." >&2; exit 1; }
if [ -n "${CLAUDECODE:-}" ]; then
  echo "Run this from a normal terminal: inside Claude Code the agent buttons cannot start claude." >&2
fi
exec python3 server.py
