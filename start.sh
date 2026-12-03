#!/usr/bin/env bash
# Copyright (c) 2026 Siddharta. MIT License — see LICENSE.
# Start the local PR review board on http://localhost:8765/review
set -euo pipefail
cd "$(dirname "$0")"
if [ -n "${CLAUDECODE:-}" ]; then
  echo "Run this from a normal terminal: inside Claude Code the agent buttons cannot start claude." >&2
fi
exec python3 server.py
