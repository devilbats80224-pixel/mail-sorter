#!/bin/zsh
set -euo pipefail
umask 077
project="${0:A:h}"
profile="$project/.runtime/thunderbird-yahoo-export-v2"
app="$project/.runtime/Thunderbird.app"
"$HOME/.codex/workflows/project-artifact-preflight" --project '自動分類信箱' \
  --destination "$profile" --classification PROJECT_DATA \
  --receipt "$project/.runtime/preflight-thunderbird-yahoo-export-v2.json" > /dev/null
if [[ ! -f "$profile/prefs.js" || ! -x "$app/Contents/MacOS/thunderbird" ]]; then
  print -u2 'The verified Thunderbird bundle or prepared Yahoo profile is missing.'
  exit 1
fi
if ! /usr/bin/grep -Fq 'user_pref("mail.server.server1.hostname", "export.imap.mail.yahoo.com");' "$profile/prefs.js"; then
  print -u2 'The diagnostic profile does not point to the Yahoo export endpoint.'
  exit 1
fi
"$HOME/.codex/workflows/external-project-run" --cwd "$project" -- \
  "$app/Contents/MacOS/thunderbird" -no-remote -profile "$profile"
