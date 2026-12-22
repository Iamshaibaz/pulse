#!/usr/bin/env bash
# Installs Pulse on Linux or macOS in one step: GTK 4, libadwaita and PyGObject from your distribution
# (Ubuntu/Debian, Fedora, Arch, openSUSE) or from Homebrew on macOS, installing Homebrew too if it's
# missing, then Pulse itself, in your app menu.
#
#   curl -fsSL https://raw.githubusercontent.com/Iamshaibaz/pulse/main/get-pulse.sh | bash
#
# Options: run it with --help.
set -euo pipefail

REPO="${PULSE_REPO:-Iamshaibaz/pulse}"
APP_ID="io.github.pulse.Monitor"
MIN_ADW_MINOR=5  # libadwaita 1.5 or newer (Pulse uses Adw.AboutDialog)

say()  { printf '%s\n' "$*"; }
step() { printf '\n==> %s\n' "$*"; }
die()  { printf 'Error: %s\n' "$*" >&2; exit 1; }

as_root() {
  if [ "$(id -u)" -eq 0 ]; then "$@"
  elif command -v sudo >/dev/null 2>&1; then sudo "$@"
  else die "this step needs administrator rights, and sudo isn't available. Run it as root."; fi
}

fetch() {  # fetch URL FILE
  if command -v curl >/dev/null 2>&1; then curl -fsSL --retry 2 -o "$2" "$1"
  elif command -v wget >/dev/null 2>&1; then wget -q -O "$2" "$1"
  else die "neither curl nor wget is installed."; fi
}

usage() {
  cat <<EOF
Installs Pulse, with the GTK 4, libadwaita and PyGObject it needs: from your Linux distribution, or on
macOS from Homebrew, which it installs too if you don't have it.

  curl -fsSL https://raw.githubusercontent.com/$REPO/main/get-pulse.sh | bash

Options (when piping, put them after "bash -s --", e.g. "| bash -s -- --system"):
  --system      Linux only: install for every user on this computer, in /usr/local (asks for your password)
  --uninstall   remove Pulse (add --system if it was installed that way)
  --no-deps     don't install packages or Homebrew; only check they are there
  --ref NAME    install this tag, branch or commit instead of the latest release
EOF
}

# ------------------------------------------------------------------ packages
distro_family() {
  if [ "$MAC" = true ]; then echo brew; return; fi
  local id="" like=""
  if [ -r /etc/os-release ]; then
    id="$(. /etc/os-release && printf '%s' "${ID:-}")"
    like="$(. /etc/os-release && printf '%s' "${ID_LIKE:-}")"
  fi
  case " $id $like " in
    *" debian "*|*" ubuntu "*) echo debian ;;
    *" fedora "*|*" rhel "*|*" centos "*) echo fedora ;;
    *" arch "*|*" archlinux "*) echo arch ;;
    *" suse "*|*" opensuse "*|*" opensuse-tumbleweed "*|*" sles "*) echo suse ;;
    *) echo unknown ;;
  esac
}

install_packages() {
  local family; family="$(distro_family)"
  local pretty="your system"
  if [ "$MAC" = true ]; then pretty=macOS
  elif [ -r /etc/os-release ]; then pretty="$(. /etc/os-release && printf '%s' "${PRETTY_NAME:-$pretty}")"; fi
  case "$family" in
    debian)
      PKGS="python3 python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 adwaita-icon-theme librsvg2-common" ;;
    fedora)
      PKGS="python3 python3-gobject python3-cairo gtk4 libadwaita adwaita-icon-theme librsvg2" ;;
    arch)
      PKGS="python python-gobject python-cairo gtk4 libadwaita adwaita-icon-theme librsvg" ;;
    suse)
      PKGS="python3 python3-gobject python3-gobject-Gdk python3-gobject-cairo typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1 adwaita-icon-theme librsvg" ;;
    brew)
      PKGS="gtk4 libadwaita pygobject3 adwaita-icon-theme" ;;
    *)
      say "I don't know how to install packages on $pretty."
      say "Install these with your package manager, then run this again with --no-deps:"
      say "  Python 3, PyGObject with cairo support, GTK 4, libadwaita (1.$MIN_ADW_MINOR or newer), adwaita-icon-theme"
      exit 1 ;;
  esac
  step "Installing GTK 4, libadwaita and PyGObject on $pretty"
  say "Packages: $PKGS"
  if [ "$MAC" = false ] && [ "$(id -u)" -ne 0 ]; then
    say "Your package manager needs administrator rights for this, so sudo may ask for your password."
  fi
  # shellcheck disable=SC2086  # the package list is meant to split into words
  case "$family" in
    debian) as_root env DEBIAN_FRONTEND=noninteractive apt-get update -q &&
            as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -q $PKGS ;;
    fedora) as_root dnf install -y -q $PKGS ;;
    arch)   as_root pacman -S --needed --noconfirm $PKGS \
              || die "pacman couldn't install the packages. If it says a package wasn't found, run 'sudo pacman -Syu' first." ;;
    brew)   brew install $PKGS </dev/null ;;
    suse)   as_root zypper --non-interactive --quiet install --no-recommends $PKGS ;;
  esac || die "the packages couldn't be installed (see the message above).
Install them yourself, then run this again with --no-deps."
}

# Homebrew's brew command: on your PATH, or where Homebrew's installer puts it. On Apple silicon that is
# /opt/homebrew/bin, which is only on your PATH once your shell's profile adds it, so add it here.
find_brew() {
  command -v brew >/dev/null 2>&1 && return 0
  local brew
  for brew in /opt/homebrew/bin/brew /usr/local/bin/brew; do
    [ -x "$brew" ] || continue
    eval "$("$brew" shellenv)"
    return 0
  done
  return 1
}

# Homebrew, with its own installer. It goes in /opt/homebrew (or /usr/local on an Intel Mac), so it needs
# an administrator's password. Piped into bash, Homebrew's installer doesn't ask for one: it uses sudo
# only if you have just typed your password, so this asks for it first.
install_homebrew() {
  [ "$(id -u)" -ne 0 ] || die "run this as yourself, not as root: Homebrew doesn't install as root."
  case " $(id -Gn) " in
    *" admin "*) ;;
    *) die "Pulse gets GTK from Homebrew, and installing Homebrew takes an administrator account, which $(id -un) isn't.
Ask an administrator of this Mac to install Homebrew from https://brew.sh, then run this again." ;;
  esac
  { : </dev/tty; } 2>/dev/null || die "Pulse gets GTK from Homebrew, which isn't installed. Installing it needs your password,
and there's no terminal to ask on. Run this in Terminal, or install Homebrew from https://brew.sh first."

  step "Installing Homebrew, which Pulse gets GTK 4 and libadwaita from"
  local installer keep status=0
  installer="$(curl -fsSL --retry 2 https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)" \
    || die "couldn't download Homebrew's installer. Check your connection and try again."
  say "Homebrew needs your password, as an administrator of this Mac. On a Mac without Apple's"
  say "command line tools it fetches them too, which can take several minutes."
  sudo -v || die "sudo didn't accept the password, so nothing was installed."
  # Keep the password fresh while it installs: sudo forgets it after 5 minutes, and fetching the
  # command line tools can take longer. This stops with the installer, or with this script.
  ( while sleep 50 && kill -0 "$$" 2>/dev/null; do sudo -n -v 2>/dev/null || exit 0; done ) &
  keep=$!
  NONINTERACTIVE=1 /bin/bash -c "$installer" </dev/tty || status=$?
  kill "$keep" 2>/dev/null || true
  wait "$keep" 2>/dev/null || true  # without this, bash reports the stopped loop as "Terminated"
  sudo -k  # forget the password again: nothing else here needs it
  [ "$status" -eq 0 ] || die "Homebrew's installer stopped (see its message above). Install Homebrew from
https://brew.sh, then run this again."
  find_brew || die "Homebrew's installer finished, but brew isn't in /opt/homebrew or /usr/local."
  BREW_NEW=true
}

# Whether the libadwaita in these versions, as find_python prints them, is new enough for Pulse.
new_enough() {  # GTK major, GTK minor, libadwaita major, libadwaita minor
  [ "$3" -gt 1 ] || { [ "$3" -eq 1 ] && [ "$4" -ge "$MIN_ADW_MINOR" ]; }
}

# A Python that can load GTK 4, libadwaita and cairo (which draws the graph), printed with its GTK and libadwaita versions.
# On Linux, if the system's own libadwaita is too old, a newer one that the python3 on your PATH can load will do.
find_python() {
  local py out too_old=""
  for py in "$SYSTEM_PYTHON" "$(command -v python3 2>/dev/null || true)"; do
    [ -n "$py" ] && [ -x "$py" ] || continue
    if [ "$py" != "$SYSTEM_PYTHON" ]; then
      [ "$MAC" = false ] || continue  # Pulse.app always runs with Homebrew's
      case "$py" in "${HOME:-/root}"/*) [ "$SYSTEM" = false ] || continue ;; esac  # other users can't run it there
    fi
    out="$("$py" - <<'PY' 2>/dev/null
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_foreign("cairo")
from gi.repository import Gtk, Adw
print(Gtk.get_major_version(), Gtk.get_minor_version(), Adw.get_major_version(), Adw.get_minor_version())
PY
)" || continue
    out="${out##*$'\n'}"  # the last line, in case loading GTK printed something first
    [ -n "$out" ] || continue
    # shellcheck disable=SC2086  # four numbers, meant to split into words
    if new_enough $out; then printf '%s %s\n' "$py" "$out"; return 0; fi
    [ -n "$too_old" ] || too_old="$py $out"
  done
  [ -n "$too_old" ] || return 1
  printf '%s\n' "$too_old"  # so the message can say which version is there
}

# The newest release's tag, or main if there are no releases. github.com forwards /releases/latest to it,
# which only curl reports. wget asks GitHub's API, which allows 60 lookups an hour for a whole network.
latest_ref() {
  local found=""
  if command -v curl >/dev/null 2>&1; then
    found="$(curl -fsSLI --retry 2 -o /dev/null -w '%{url_effective}' "https://github.com/$REPO/releases/latest")" || found=""
    case "$found" in
      */releases/tag/*) found="${found#*/releases/tag/}" ;;
      */releases) found=main ;;
      *) found="" ;;
    esac
  elif command -v wget >/dev/null 2>&1; then
    found="$(wget -q -O - "https://api.github.com/repos/$REPO/releases/latest" \
      | sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p' | head -n 1)" || true
  else
    die "neither curl nor wget is installed."
  fi
  [ -n "$found" ] || die "couldn't look up the latest release of $REPO. Check your connection and try again in a while,
or install the newest code instead with --ref main (… | bash -s -- --ref main)."
  printf '%s\n' "$found"
}

# ------------------------------------------------------------------ main
main() {
  SYSTEM=false UNINSTALL=false DEPS=true REF="" BREW_NEW=false
  while [ $# -gt 0 ]; do
    case "$1" in
      --system) SYSTEM=true ;;
      --uninstall) UNINSTALL=true ;;
      --yes|-y) ;;  # it used to ask before installing packages; it doesn't now, but older instructions pass this
      --no-deps) DEPS=false ;;
      --ref) [ $# -ge 2 ] || die "--ref needs a tag, branch or commit"; REF="$2"; shift ;;
      --help|-h) usage; exit 0 ;;
      *) die "unknown option: $1 (see --help)" ;;
    esac
    shift
  done

  case "$(uname -s)" in
    Linux) MAC=false SYSTEM_PYTHON=/usr/bin/python3 ;;
    Darwin)
      MAC=true
      [ "$SYSTEM" = false ] || die "--system is for Linux. On macOS, each user runs this installer once." ;;
    *) die "Pulse runs on Linux and macOS only." ;;
  esac

  if [ "$SYSTEM" = true ]; then
    DATA=/usr/local/share BIN=/usr/local/bin RUN=as_root
  else
    [ "$(id -u)" -ne 0 ] || [ -n "${HOME:-}" ] || die "HOME isn't set."
    DATA="$HOME/.local/share" BIN="$HOME/.local/bin" RUN=""
  fi
  SHARE="$DATA/pulse" APPS="$DATA/applications" ICONS="$DATA/icons/hicolor/scalable/apps"
  DESKTOP="$APPS/$APP_ID.desktop"

  if [ "$UNINSTALL" = true ]; then
    step "Removing Pulse"
    rm -rf "${XDG_CONFIG_HOME:-$HOME/.config}/$APP_ID"  # its settings, such as the zoom
    if [ "$MAC" = true ]; then
      rm -rf "$SHARE" "$HOME/Applications/Pulse.app"
      say "Pulse removed. GTK and the rest stay in Homebrew."
      exit 0
    fi
    $RUN rm -rf "$SHARE"
    $RUN rm -f "$BIN/pulse" "$DESKTOP" "$ICONS/$APP_ID.svg"
    command -v update-desktop-database >/dev/null 2>&1 && $RUN update-desktop-database "$APPS" 2>/dev/null || true
    say "Pulse removed."
    exit 0
  fi

  # 1. GTK 4, libadwaita and PyGObject, which on macOS come from Homebrew
  if [ "$MAC" = true ]; then
    if ! find_brew; then
      [ "$DEPS" = true ] || die "on macOS, Pulse gets GTK from Homebrew, which isn't installed.
Run this again without --no-deps to install it too, or install it from https://brew.sh."
      install_homebrew
    fi
    # the Python that Homebrew's PyGObject is made for, and the one install.sh puts in Pulse.app
    SYSTEM_PYTHON="$(brew --prefix)/bin/python3"
  fi
  local found
  if ! found="$(find_python)"; then
    [ "$DEPS" = true ] || die "GTK 4, libadwaita or PyGObject is missing. Install them, or run again without --no-deps."
    install_packages
    found="$(find_python)" || die "GTK 4 and libadwaita still can't be loaded from Python after installing the packages."
  fi
  local py gtk_maj gtk_min adw_maj adw_min
  read -r py gtk_maj gtk_min adw_maj adw_min <<<"$found"
  if ! new_enough "$gtk_maj" "$gtk_min" "$adw_maj" "$adw_min"; then
    [ "$MAC" = false ] || die "Homebrew's libadwaita here is $adw_maj.$adw_min, and Pulse needs 1.$MIN_ADW_MINOR or newer.
Run 'brew upgrade libadwaita', then run this again."
    die "your system has libadwaita $adw_maj.$adw_min, and Pulse needs 1.$MIN_ADW_MINOR or newer.
It's there in Ubuntu 24.04, Debian 13, Fedora 40, current Arch and openSUSE Tumbleweed, or newer."
  fi
  say "Using $py (GTK $gtk_maj.$gtk_min, libadwaita $adw_maj.$adw_min)"

  # 2. Pulse itself
  [ -n "$REF" ] || REF="$(latest_ref)"
  step "Downloading Pulse ($REPO, $REF)"
  TMP="$(mktemp -d)"
  trap 'rm -rf "$TMP"' EXIT
  fetch "https://github.com/$REPO/archive/$REF.tar.gz" "$TMP/pulse.tar.gz" \
    || die "couldn't download Pulse from $REPO at $REF."
  mkdir "$TMP/src"
  tar -xzf "$TMP/pulse.tar.gz" -C "$TMP/src" --strip-components=1 \
    || die "couldn't unpack the download; nothing was installed."
  if [ ! -f "$TMP/src/icons/$APP_ID.svg" ] \
     || ! "$py" -c 'import ast, sys; ast.parse(open(sys.argv[1]).read())' "$TMP/src/pulse.py"; then
    die "the download doesn't look right; nothing was installed."
  fi

  if [ "$MAC" = true ]; then
    step "Installing Pulse for you"
    mkdir -p "$SHARE/icons"
    install -m 644 "$TMP/src/pulse.py" "$SHARE/pulse.py"
    install -m 644 "$TMP/src/icons/$APP_ID.svg" "$TMP/src/icons/Pulse.icns" "$SHARE/icons/"
    install_symbolic_icons
    install -m 755 "$TMP/src/install.sh" "$SHARE/install.sh"
    "$SHARE/install.sh"  # makes ~/Applications/Pulse.app
    say "Or start it with: open ~/Applications/Pulse.app"
    if [ "$BREW_NEW" = true ]; then
      say "Homebrew is installed too. Pulse doesn't need it on your PATH, but to use the brew command"
      say "yourself, follow the \"Next steps\" Homebrew showed above."
    fi
    say "To remove it later: curl -fsSL https://raw.githubusercontent.com/$REPO/main/get-pulse.sh | bash -s -- --uninstall"
    exit 0
  fi

  cat >"$TMP/pulse" <<EOF
#!/bin/sh
exec "$py" "$SHARE/pulse.py" "\$@"
EOF
  cat >"$TMP/desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Pulse
Comment=Live view of what your computer is doing
Exec=$BIN/pulse
Icon=$APP_ID
Categories=System;Monitor;GTK;
Terminal=false
EOF

  step "Installing Pulse $( [ "$SYSTEM" = true ] && echo "for every user" || echo "for you")"
  $RUN mkdir -p "$SHARE/icons" "$BIN" "$APPS" "$ICONS"
  $RUN install -m 644 "$TMP/src/pulse.py" "$SHARE/pulse.py"
  $RUN install -m 644 "$TMP/src/icons/$APP_ID.svg" "$SHARE/icons/$APP_ID.svg"
  install_symbolic_icons
  $RUN install -m 644 "$TMP/src/icons/$APP_ID.svg" "$ICONS/$APP_ID.svg"
  $RUN install -m 755 "$TMP/pulse" "$BIN/pulse"
  $RUN install -m 644 "$TMP/desktop" "$DESKTOP"
  command -v update-desktop-database >/dev/null 2>&1 && $RUN update-desktop-database "$APPS" 2>/dev/null || true

  say "Installed: $BIN/pulse, and Pulse in your app menu."
  case ":$PATH:" in
    *":$BIN:"*) say "Start it with: pulse" ;;
    *) say "Start it from your app menu, or with: $BIN/pulse"
       say "(To type just 'pulse', add $BIN to your PATH.)" ;;
  esac
  local undo="--uninstall"
  if [ "$SYSTEM" = true ]; then undo="--system --uninstall"; fi
  say "To remove it later: curl -fsSL https://raw.githubusercontent.com/$REPO/main/get-pulse.sh | bash -s -- $undo"
}

# The icons Pulse draws in its own window, such as the Sensors card's thermometer. Pulse looks for them
# in the icons folder next to pulse.py.
install_symbolic_icons() {
  local icon
  for icon in "$TMP/src/icons/"*-symbolic.svg; do
    [ -e "$icon" ] || continue  # releases before 1.3.0 have none
    $RUN install -m 644 "$icon" "$SHARE/icons/"
  done
}

main "$@"
