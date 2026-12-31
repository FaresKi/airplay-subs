#!/usr/bin/env bash
set -euo pipefail

LABEL="com.airplay-subs.agent"
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON_BIN="$(command -v python3)"
PORT="${AIRPLAY_SUBS_PORT:-8788}"
EXTRA_ARGS=()
if [[ "${AIRPLAY_SUBS_ALLOW_PRIVATE:-0}" == "1" ]]; then
  EXTRA_ARGS+=("<string>--allow-private-upstream</string>")
fi
if [[ "${AIRPLAY_SUBS_INSECURE:-0}" == "1" ]]; then
  EXTRA_ARGS+=("<string>--insecure</string>")
fi

PLIST_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="$PLIST_DIR/$LABEL.plist"
mkdir -p "$PLIST_DIR"

UID_NUM="$(id -u)"

launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true

EXTRA_XML=""
for arg in "${EXTRA_ARGS[@]:-}"; do
  [[ -n "$arg" ]] && EXTRA_XML+="        $arg"$'\n'
done

cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>WorkingDirectory</key>
    <string>$REPO_DIR</string>
    <key>ProgramArguments</key>
    <array>
        <string>$PYTHON_BIN</string>
        <string>-m</string>
        <string>airplay_subs</string>
        <string>--host</string>
        <string>0.0.0.0</string>
        <string>--port</string>
        <string>$PORT</string>
$EXTRA_XML    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>/tmp/airplay-subs.log</string>
    <key>StandardErrorPath</key>
    <string>/tmp/airplay-subs.err.log</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
        <key>PYTHONPATH</key>
        <string>$REPO_DIR</string>
    </dict>
</dict>
</plist>
EOF

launchctl bootstrap "gui/$UID_NUM" "$PLIST_PATH"
echo "Installed and started $LABEL (port $PORT, repo $REPO_DIR)"
echo "Userscripts folder: $REPO_DIR/userscripts"
