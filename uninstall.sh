#!/usr/bin/env bash
if [ "$(uname)" = "Darwin" ]; then
  rm -rf "$HOME/Applications/Pulse.app"
  echo "Pulse removed from ~/Applications."
  exit 0
fi
rm -f "$HOME/.local/share/applications/pulse-monitor.desktop"
echo "Pulse removed from your app menu."
