#!/usr/bin/env bash
set -euo pipefail

LABEL="com.antigravity.ssd-guard"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GUARD_SCRIPT="$SCRIPT_DIR/ag_ssd_guard.py"
PLIST_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="$PLIST_DIR/$LABEL.plist"
LOG_DIR="$HOME/Library/Logs"
STDOUT_LOG="$LOG_DIR/antigravity-ssd-guard.stdout.log"
STDERR_LOG="$LOG_DIR/antigravity-ssd-guard.stderr.log"

ACTIVE_MB="${AG_GUARD_ACTIVE_MB:-1.0}"
BURST_MB="${AG_GUARD_BURST_MB:-10.0}"
INTERVAL_S="${AG_GUARD_INTERVAL_S:-3.0}"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "install.sh targets macOS launchd. On Linux, run ag_ssd_guard.py under systemd --user." >&2
  exit 1
fi

PYTHON_BIN="$(command -v python3 || true)"
if [[ -z "$PYTHON_BIN" ]]; then
  echo "python3 not found in PATH" >&2
  exit 1
fi

chmod +x "$GUARD_SCRIPT"
mkdir -p "$PLIST_DIR" "$LOG_DIR"

cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON_BIN</string>
    <string>$GUARD_SCRIPT</string>
    <string>--interval</string>
    <string>$INTERVAL_S</string>
    <string>--active-mb</string>
    <string>$ACTIVE_MB</string>
    <string>--burst-mb</string>
    <string>$BURST_MB</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ProcessType</key>
  <string>Background</string>
  <key>Nice</key>
  <integer>10</integer>
  <key>StandardOutPath</key>
  <string>$STDOUT_LOG</string>
  <key>StandardErrorPath</key>
  <string>$STDERR_LOG</string>
</dict>
</plist>
EOF

UID_NUM="$(id -u)"
launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$UID_NUM" "$PLIST_PATH"
launchctl kickstart -k "gui/$UID_NUM/$LABEL"

echo "Installed and started $LABEL ($PLIST_PATH)"
echo "Thresholds: active >= ${ACTIVE_MB} MiB (rewriting), burst >= ${BURST_MB} MiB (fresh), interval=${INTERVAL_S}s"
"$PYTHON_BIN" "$GUARD_SCRIPT" --status
