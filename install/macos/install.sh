#!/usr/bin/env bash
# Chrono (formerly Talio Time Interface) - macOS installer (launchd, starts at login and restarts if it stops).
# Run from the program folder:  bash install/macos/install.sh
set -euo pipefail
APP="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$APP"

command -v python3 >/dev/null || { echo "Install Python 3.10+ first: https://www.python.org/downloads/macos/"; exit 1; }
python3 -m venv .venv
.venv/bin/pip install --upgrade pip >/dev/null
.venv/bin/pip install -r requirements.txt
if [ ! -f config.yaml ]; then
  cp config.example.yaml config.yaml
  echo "Created config.yaml - edit it: Talio secret key and your scanners."
fi
chmod 600 config.yaml

PLIST="$HOME/Library/LaunchAgents/com.talio.time-interface.plist"
mkdir -p "$HOME/Library/LaunchAgents" "$APP/data"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.talio.time-interface</string>
  <key>ProgramArguments</key><array>
    <string>$APP/.venv/bin/python</string><string>-m</string><string>talio_interface</string>
    <string>-c</string><string>$APP/config.yaml</string><string>run</string>
  </array>
  <key>WorkingDirectory</key><string>$APP</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardErrorPath</key><string>$APP/data/launchd.err.log</string>
</dict></plist>
EOF
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"
echo "Installed. Console: http://127.0.0.1:8765"
echo "Keep this Mac awake (System Settings > Energy) so scans keep syncing."
