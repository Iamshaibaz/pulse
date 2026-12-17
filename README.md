<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="icons/logo-dark.svg">
    <img src="icons/logo.svg" alt="Pulse" height="104">
  </picture>
</h1>

<p align="center">A lightweight live system monitor for Linux and macOS, built with GTK 4 and libadwaita.<br>
It also lists what your computer is made of, all on one page.</p>

<p align="center">
  <img src="docs/macos-dark.png" alt="Pulse on macOS in dark mode" width="49%">
  <img src="docs/macos-light.png" alt="Pulse on macOS in light mode" width="49%">
</p>

## Install

One command, on Linux and macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/Iamshaibaz/pulse/main/get-pulse.sh | bash
```

Then open Pulse from your app menu on Linux, or from Launchpad or Spotlight on macOS.

If GTK 4, libadwaita or PyGObject is missing, the installer asks, then installs it with your package
manager. On macOS that is [Homebrew](https://brew.sh), which you need to have first.

| To | Run |
| --- | --- |
| Update Pulse | the same command again |
| Remove Pulse | `curl -fsSL https://raw.githubusercontent.com/Iamshaibaz/pulse/main/get-pulse.sh \| bash -s -- --uninstall` |
| Install for every user (Linux) | `curl -fsSL https://raw.githubusercontent.com/Iamshaibaz/pulse/main/get-pulse.sh \| bash -s -- --system` |
| See every option | `curl -fsSL https://raw.githubusercontent.com/Iamshaibaz/pulse/main/get-pulse.sh \| bash -s -- --help` |

### Where it works

| System | Version |
| --- | --- |
| Ubuntu | 24.04 or newer |
| Debian | 13 or newer |
| Fedora | 40 or newer |
| Arch Linux | current |
| openSUSE | Tumbleweed |
| macOS | with Homebrew |

Other Linux distributions work too if they have libadwaita 1.5 or newer: install the packages below
yourself, then run the installer with `--no-deps`.

### From source

Install what Pulse needs:

| System | Command |
| --- | --- |
| Ubuntu, Debian | `sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1` |
| Fedora | `sudo dnf install python3-gobject python3-cairo gtk4 libadwaita` |
| Arch | `sudo pacman -S python-gobject python-cairo gtk4 libadwaita` |
| openSUSE | `sudo zypper install python3-gobject python3-gobject-Gdk python3-gobject-cairo typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1` |
| macOS | `brew install gtk4 libadwaita pygobject3 adwaita-icon-theme` |

Then get Pulse and run it:

```bash
git clone https://github.com/Iamshaibaz/pulse.git
cd pulse
python3 pulse.py
```

On macOS, use Homebrew's Python, which is the one PyGObject is installed for:
`"$(brew --prefix)/bin/python3" pulse.py`

To add that copy to your app menu, or to `~/Applications` on macOS:

```bash
./install.sh     # no admin password needed
./uninstall.sh   # removes it
```

## What it shows

Pulse has two pages: **Live**, which shows what your computer is doing, and **Specs**, which shows
what it is made of. Both follow your system's light or dark mode.

<kbd>Ctrl</kbd> <kbd>+</kbd> and <kbd>Ctrl</kbd> <kbd>-</kbd> zoom both pages in and out, as in a web browser,
and <kbd>Ctrl</kbd> <kbd>0</kbd> goes back to 100%. On a Mac, <kbd>⌘</kbd> works as well. Pulse remembers
your zoom.

### Live

<img src="docs/linux.png" alt="Pulse's Live page on Linux, showing every section" width="46%" align="right">

- **Processor**: total use, each core, and a graph of the last 60 seconds
- **Memory** and **swap**: used and total
- **Disk**: used and free
- **Network**: download and upload speed
- **CPU temperature**
- **Battery**, on laptops
- **Busiest apps**, sorted by processor use
- **System**: name, version and uptime

It updates once a second, and you can pause it.

On Linux it reads everything directly from `/proc` and `/sys`. On macOS it asks the kernel through
Python's built-in `ctypes`.

<br clear="right">

### Specs

<p align="center"><img src="docs/macos-specs.png" alt="Pulse's Specs page on a Mac mini" width="80%"></p>

- **Processor**: model, cores (performance and efficiency cores, where a chip has both), threads, and top speed
- **Memory**: size, type (such as DDR5 or LPDDR5X), speed, maker, and the slots in use
- **Graphics**: each graphics chip, with its memory and driver on Linux, or its cores and Metal version on a Mac
- **Displays**: each screen's model, resolution, refresh rate and size, and the highest refresh rate it supports
- **Storage**: each drive's model, size and kind (NVMe or SATA SSD, hard disk, USB drive), how it is
  connected and, on Linux, that connection's top speed
- **Network**: the Wi-Fi generation and 802.11 standards your card supports, with its bands, and the
  top speed of each Ethernet port, with the speed it is connected at

**Copy** puts it all on the clipboard as text, ready to paste into a message or a support ticket.
To print it in a terminal instead:

| Pulse installed | Run |
| --- | --- |
| with the command above, on Linux | `pulse --specs` |
| with the command above, on macOS | `"$(brew --prefix)/bin/python3" ~/.local/share/pulse/pulse.py --specs` |
| from source | `python3 pulse.py --specs` |

The Storage section's **Test** button measures how fast the drive with your home folder reads and
writes: it writes a 2 GB file to your cache folder, reads it back, then deletes it. It usually takes
a few seconds, and only runs when you click it.

On Linux, Specs needs no admin rights. Two details depend on your system:

- **Memory type and speed** come from the firmware's tables, which most systems share through udev.
  Where they don't, the Memory section says so, and `sudo dmidecode -t memory` shows them.
- **Wi-Fi standards** come from `iw`. If the Wi-Fi row asks for it, install the `iw` package.

## What macOS can't show

- **CPU temperature.** Apple Silicon has no public API for it, so that row says "Not available on this machine".
- **Other users' processes**, such as the system services that run as root. Without admin rights macOS
  only lets an app look at its own user's processes, so "Busiest apps" lists yours.
- **Network speeds below 1 KB/s.** macOS rounds the byte counts it gives ordinary apps to whole KB, so
  speeds move in steps of about 1 KB/s.
- **Memory speed on Apple Silicon.** macOS doesn't report it, so Specs shows the type and speed Apple
  gives for your chip, such as LPDDR5X at 7500 MT/s for the M4, and says where they come from.
- **How fast a drive's connection is.** macOS names the connection, such as Apple Fabric, USB or
  Thunderbolt, but not its speed. The speed test measures the drive itself instead.

The Disk card measures the Data volume, where your apps and files live.

## License

[MIT](LICENSE)
