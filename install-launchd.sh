#!/bin/sh
# 安裝成 macOS launchd 排程：tick 每 20 分鐘、release 每小時。
# 用法：[PYTHON=/path/to/python3] ./install-launchd.sh [label 前綴，預設 local.agent-runner]
set -eu
dir=$(cd "$(dirname "$0")" && pwd)
prefix=${1:-local.agent-runner}
agents="$HOME/Library/LaunchAgents"
dom="gui/$(id -u)"
[ -f "$dir/config.env" ] || { echo "先從 config.example.env 複製出 config.env" >&2; exit 1; }
[ -f "$dir/apps.json" ] || { echo "先從 apps.example.json 複製出 apps.json" >&2; exit 1; }
mkdir -p "$agents" "$dir/logs"

install() { # $1=指令 $2=間隔秒數
  label="$prefix-$1"
  plist="$agents/$label.plist"
  launchctl bootout "$dom/$label" 2>/dev/null || true
  cat > "$plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array>
    <string>${PYTHON:-/usr/bin/python3}</string><string>$dir/runner.py</string><string>$1</string>
  </array>
  <key>WorkingDirectory</key><string>$dir</string>
  <key>StartInterval</key><integer>$2</integer>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>$dir/logs/launchd-$1.log</string>
  <key>StandardErrorPath</key><string>$dir/logs/launchd-$1.log</string>
</dict></plist>
EOF
  launchctl bootstrap "$dom" "$plist"
  echo "已安裝 $label（每 $2 秒）"
}

install tick 1200
install release 3600
