#!/usr/bin/env bash
# Adds Pulse to your app menu (for your user only; no admin password needed).
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
chmod +x "$DIR/pulse.py"
mkdir -p "$HOME/.local/share/applications"
cat > "$HOME/.local/share/applications/pulse-monitor.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=Pulse
Comment=Live view of what your computer is doing
Exec=python3 "$DIR/pulse.py"
Icon=utilities-system-monitor
Categories=System;Monitor;
Terminal=false
DESK
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
echo "Pulse installed. Look for it in your app menu."
