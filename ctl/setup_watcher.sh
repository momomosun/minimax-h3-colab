#!/usr/bin/env bash
set -euo pipefail

# One-time setup script for the dedicated macOS watcher host
# Installs a pure-Python Playwright watcher (no AI / no Claude Code needed)
# that watches /Users/Shared/h3-colab-ctl/inbox/ and controls Colab via a
# dedicated local Chrome profile (127.0.0.1:9222).

CTL_DIR="/Users/Shared/h3-colab-ctl"
SCRIPT_PATH="${CTL_DIR}/scripts/h3_colab_watcher.py"
VENV_DIR="${HOME}/.h3-colab-watcher-venv"
PROFILE_DIR="${HOME}/.h3-colab-chrome-profile"
PLIST_PATH="${HOME}/Library/LaunchAgents/com.h3colab.watcher.plist"
LOG_DIR="${HOME}/Library/Logs/h3-colab-watcher"

PY_BIN="/opt/homebrew/bin/python3.12"
if [ ! -x "${PY_BIN}" ]; then
  PY_BIN="$(command -v python3)"
fi

if [ ! -f "${SCRIPT_PATH}" ]; then
  echo "Error: ${SCRIPT_PATH} not found. Copy ctl/h3_colab_watcher.py there first (see DEPLOY.md)." >&2
  exit 1
fi
if [ ! -f "${CTL_DIR}/config.json" ]; then
  echo "Error: ${CTL_DIR}/config.json not found. Copy ctl/config.example.json and fill in colab_url & health_url first." >&2
  exit 1
fi

echo "==> 1. Creating Python venv at ${VENV_DIR} using ${PY_BIN}"
if [ ! -d "${VENV_DIR}" ]; then
  "${PY_BIN}" -m venv "${VENV_DIR}"
fi
"${VENV_DIR}/bin/pip" install --quiet --upgrade pip
"${VENV_DIR}/bin/pip" install --quiet playwright

echo "==> 2. Checking /Users/Shared/h3-colab-ctl directories"
mkdir -p "${CTL_DIR}/inbox" "${CTL_DIR}/outbox" "${CTL_DIR}/done" "${CTL_DIR}/state" "${LOG_DIR}"
chmod 750 "${CTL_DIR}/state" 2>/dev/null || true

echo "==> 3. Launching dedicated Chrome profile for one-time Google sign-in"
echo "    (If you are NOT signed into your Colab Google account in the new Chrome window,"
echo "     sign in now and confirm the notebook opens, then come back here and press Enter.)"
"${VENV_DIR}/bin/python" "${SCRIPT_PATH}" --init-login --ctl-dir "${CTL_DIR}" --profile-dir "${PROFILE_DIR}"
read -r -p "Press Enter once Colab is open and signed in inside that Chrome window... "

echo "==> 4. Installing LaunchAgent (${PLIST_PATH}) so the watcher runs automatically"
mkdir -p "${HOME}/Library/LaunchAgents"
cat > "${PLIST_PATH}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.h3colab.watcher</string>
  <key>ProgramArguments</key>
  <array>
    <string>${VENV_DIR}/bin/python</string>
    <string>${SCRIPT_PATH}</string>
    <string>--ctl-dir</string>
    <string>${CTL_DIR}</string>
    <string>--profile-dir</string>
    <string>${PROFILE_DIR}</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>LimitLoadToSessionType</key>
  <string>Aqua</string>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/watcher.out.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/watcher.err.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/$(id -u)" "${PLIST_PATH}" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "${PLIST_PATH}"
launchctl kickstart -k "gui/$(id -u)/com.h3colab.watcher"

sleep 2
echo "==> 5. Done! Watcher status:"
launchctl print "gui/$(id -u)/com.h3colab.watcher" | grep -E "state =|pid =" || true
echo "Logs: ${LOG_DIR}/watcher.out.log"
echo "Heartbeat: ${CTL_DIR}/outbox/heartbeat.json"
