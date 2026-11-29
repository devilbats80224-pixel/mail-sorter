#!/bin/zsh
set -euo pipefail
umask 077
project="${0:A:h}"
app="$project/.runtime/Thunderbird.app"
profile="$project/.runtime/thunderbird-export-profile"
"$HOME/.codex/workflows/project-artifact-preflight" --project '自動分類信箱' \
  --destination "$profile" --classification PROJECT_DATA \
  --receipt "$project/.runtime/preflight-thunderbird-profile.json" > /dev/null
if [[ ! -x "$app/Contents/MacOS/thunderbird" ]]; then
  print -u2 'The verified Thunderbird bundle is missing.'
  exit 1
fi
mkdir -p "$profile"
if [[ ! -e "$profile/user.js" ]]; then
  cat > "$profile/user.js" <<'EOF'
user_pref("mailnews.mark_message_read.auto", false);
EOF
fi
"$HOME/.codex/workflows/external-project-run" --cwd "$project" -- \
  "$app/Contents/MacOS/thunderbird" -no-remote -profile "$profile"
