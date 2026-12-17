#!/usr/bin/env bash
if [ "$(uname)" = "Darwin" ]; then
  rm -rf "$HOME/Applications/Pulse.app"
  echo "Pulse removed from ~/Applications."
  exit 0
fi
rm -f "$HOME/.local/share/applications/io.github.pulse.Monitor.desktop" \
      "$HOME/.local/share/applications/pulse-monitor.desktop" \
      "$HOME/.local/share/icons/hicolor/scalable/apps/io.github.pulse.Monitor.svg"
echo "Pulse removed from your app menu."
