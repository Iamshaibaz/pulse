#!/usr/bin/env bash
# Adds Pulse to your app menu (for your user only; no admin password needed).
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
VERSION="$(sed -n 's/^VERSION = "\([^"]*\)".*/\1/p' "$DIR/pulse.py")"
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
  mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
  cp "$DIR/icons/Pulse.icns" "$APP/Contents/Resources/Pulse.icns"
  cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Pulse</string>
  <key>CFBundleDisplayName</key><string>Pulse</string>
  <key>CFBundleIdentifier</key><string>io.github.pulse.Monitor</string>
  <key>CFBundleExecutable</key><string>Pulse</string>
  <key>CFBundleIconFile</key><string>Pulse</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$VERSION</string>
</dict>
</plist>
PLIST
  cat > "$APP/Contents/MacOS/Pulse" <<EXE
#!/bin/sh
exec "$PREFIX/bin/python3" "$DIR/pulse.py"
EXE
  chmod +x "$APP/Contents/MacOS/Pulse"
  touch "$APP"  # so Finder picks up a changed icon
  echo "Pulse installed in ~/Applications. Open it from Launchpad or Spotlight."
  exit 0
fi

# The file is named after the app's id, which is how the desktop matches the open window to its icon.
APPS="$HOME/.local/share/applications"
ICONS="$HOME/.local/share/icons/hicolor/scalable/apps"
mkdir -p "$APPS" "$ICONS"
rm -f "$APPS/pulse-monitor.desktop"  # the name used before
cp "$DIR/icons/io.github.pulse.Monitor.svg" "$ICONS/"
cat > "$APPS/io.github.pulse.Monitor.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=Pulse
Comment=Live view of what your computer is doing
Exec=python3 "$DIR/pulse.py"
Icon=io.github.pulse.Monitor
Categories=System;Monitor;
Terminal=false
DESK
update-desktop-database "$APPS" 2>/dev/null || true
echo "Pulse installed. Look for it in your app menu."
