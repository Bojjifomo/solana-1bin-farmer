#!/usr/bin/env bash
# Install and start Solana 1-Bin Farmer as a 24/7 macOS LaunchAgent on port 8877 (Tailscale reachable).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABEL="com.bojjifomo.solana-1bin-farmer"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
PYTHON_BIN="$(command -v python3)"
PORT="${FARMER_PORT:-8877}"

mkdir -p "$HOME/Library/LaunchAgents" "$REPO_DIR/data"

if [ ! -f "$REPO_DIR/.env" ]; then
  cp "$REPO_DIR/.env.example" "$REPO_DIR/.env"
  echo "Created $REPO_DIR/.env from .env.example (edit to add SOLANA_RPC_URL / SOLANA_PRIVATE_KEY for live mode)."
fi

if [ -d "$REPO_DIR/farmer/executor" ] && command -v npm >/dev/null 2>&1; then
  if [ ! -d "$REPO_DIR/farmer/executor/node_modules/@meteora-ag/dlmm" ]; then
    echo "Installing Node executor dependencies (@meteora-ag/dlmm)..."
    (cd "$REPO_DIR/farmer/executor" && npm install --no-audit --no-fund)
  fi
fi

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON_BIN}</string>
    <string>-m</string>
    <string>farmer</string>
    <string>web</string>
    <string>--host</string>
    <string>0.0.0.0</string>
    <string>--port</string>
    <string>${PORT}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${REPO_DIR}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <key>FARMER_HOST</key>
    <string>0.0.0.0</string>
    <key>FARMER_PORT</key>
    <string>${PORT}</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${REPO_DIR}/data/server.log</string>
  <key>StandardErrorPath</key>
  <string>${REPO_DIR}/data/server.err.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
launchctl kickstart -k "gui/$(id -u)/${LABEL}"

echo "✓ ${LABEL} installed and running on http://0.0.0.0:${PORT}"
echo "  Tailscale URL: http://100.127.45.100:${PORT}/"
echo "  Logs: tail -f ${REPO_DIR}/data/server.log"
