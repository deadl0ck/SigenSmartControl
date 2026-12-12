#!/usr/bin/env bash
set -euo pipefail

# Adds a cron entry that syncs data/sigen.duckdb from the JSONL logs every
# 5 minutes. Safe to re-run: it replaces its own entry only.
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MARKER="# sigen-duckdb-sync"
LINE="*/5 * * * * cd ${REPO_ROOT} && .venv/bin/python scripts/query.py >/dev/null 2>>logs/duckdb_sync.log ${MARKER}"

mkdir -p "${REPO_ROOT}/logs"
{ crontab -l 2>/dev/null | grep -vF "$MARKER" || true; echo "$LINE"; } | crontab -
echo "Installed: $LINE"
