#!/usr/bin/env bash
# Adds Pulse to your app menu (for your user only; no admin password needed).
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
chmod +x "$DIR/pulse.py"

if [ "$(uname)" = "Darwin" ]; then
  # macOS: a tiny app bundle in ~/Applications that runs pulse.py with Homebrew's Python
  PREFIX="$(brew --prefix 2>/dev/null || echo /opt/homebrew)"
  if [ ! -x "$PREFIX/bin/python3" ]; then
    echo "Homebrew's python3 is not in $PREFIX/bin. First run:" >&2
    echo "  brew install gtk4 libadwaita pygobject3 adwaita-icon-theme" >&2
    exit 1
  fi
  APP="$HOME/Applications/Pulse.app"
  mkdir -p "$APP/Contents/MacOS"
  cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Pulse</string>
  <key>CFBundleDisplayName</key><string>Pulse</string>
  <key>CFBundleIdentifier</key><string>io.github.pulse.Monitor</string>
  <key>CFBundleExecutable</key><string>Pulse</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
</dict>
</plist>
PLIST
  cat > "$APP/Contents/MacOS/Pulse" <<EXE
#!/bin/sh
exec "$PREFIX/bin/python3" "$DIR/pulse.py"
EXE
  chmod +x "$APP/Contents/MacOS/Pulse"
  echo "Pulse installed in ~/Applications. Open it from Launchpad or Spotlight."
  exit 0
fi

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
