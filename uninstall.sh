#!/usr/bin/env bash
set -euo pipefail

LABEL="com.antigravity.ssd-guard"
PLIST_PATH="$HOME/Library/LaunchAgents/$LABEL.plist"
UID_NUM="$(id -u)"

launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
if [[ -f "$PLIST_PATH" ]]; then
  rm -f "$PLIST_PATH"
  echo "Unloaded and removed $PLIST_PATH"
else
  echo "$PLIST_PATH was not installed"
fi

if [[ "${1:-}" == "--purge" ]]; then
  rm -f "$HOME/Library/Logs/antigravity-ssd-guard.log" \
        "$HOME/Library/Logs/antigravity-ssd-guard.log.1" \
        "$HOME/Library/Logs/antigravity-ssd-guard.stdout.log" \
        "$HOME/Library/Logs/antigravity-ssd-guard.stderr.log"
  echo "Removed guard logs."
fi
