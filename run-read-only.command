#!/bin/zsh
set -euo pipefail
umask 077
project="${0:A:h}"
project_id='自動分類信箱'
receipt="$project/.runtime/inventory-$(date -u +%Y%m%dT%H%M%SZ)-$$.jsonl"
"$HOME/.codex/workflows/project-artifact-preflight" --project "$project_id" \
  --destination "$receipt" --classification PROJECT_RESULTS \
  --receipt "$project/.runtime/preflight-${receipt:t:r}.json" > /dev/null
"$HOME/.codex/workflows/external-project-run" --cwd "$project" -- \
  python3 -B -u "$project/mail_inventory.py" | tee "$receipt"
