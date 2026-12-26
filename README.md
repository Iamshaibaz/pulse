<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="icons/logo-dark.svg">
    <img src="icons/logo.svg" alt="Pulse" height="104">
  </picture>
</h1>

<p align="center">A lightweight live system monitor for Linux and macOS, built with GTK 4 and libadwaita.<br>
It shows what each part of your computer is doing, which apps are using it, and what it is made of.</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/macos-dark.png">
    <img src="docs/macos-light.png" alt="Pulse's Live page on a Mac: the Processor, Memory, Graphics, Network, Disk and Sensors cards side by side in three columns, most with their graphs open" width="100%">
  </picture>
</p>

## Install

One command, on Linux and macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/Iamshaibaz/pulse/main/get-pulse.sh | bash
```

Then open Pulse from your app menu on Linux, or from Launchpad or Spotlight on macOS.

That one command is all it takes. The installer also installs what Pulse needs, GTK 4, libadwaita and
PyGObject, with your package manager, which may ask for your password. On macOS they come from
[Homebrew](https://brew.sh): if you don't have it, the installer installs it first, which takes an
administrator's password.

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
| macOS | any version Homebrew supports |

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

Pulse has three pages: **Live**, which shows what your computer is doing, **Apps**, which shows what is
using it, and **Specs**, which shows what it is made of. They follow your system's light or dark mode.

<kbd>Ctrl</kbd> <kbd>+</kbd> and <kbd>Ctrl</kbd> <kbd>-</kbd> zoom the pages in and out, as in a web browser,
and <kbd>Ctrl</kbd> <kbd>0</kbd> goes back to 100%. On a Mac, <kbd>⌘</kbd> works as well. Pulse remembers
your zoom.

### Live

<p align="center"><img src="docs/linux.png" alt="Pulse's Live page on a Linux laptop: the Processor, Memory, Graphics, Network, Disk, Battery and Sensors cards in three columns, with the graphs of the processor and the battery over the last hour" width="100%"></p>

A card for each part of your computer, side by side so that you see them all at once:

- **Processor**: how busy it is and where the time goes (apps, the system, waiting for the disk), the
  load, clock speed and temperature, and each core, with performance and efficiency cores named
- **Memory**: what it holds, how short of it your computer is, and how much swap is in use and moving
- **Graphics**: how busy the GPU is and how much memory it uses, with its temperature and power where
  it reports them, for Apple, AMD, Intel and NVIDIA graphics
- **Network**: download and upload speeds, counted once even through a VPN or Docker; each connection
  with its address, Wi-Fi signal and link speed; how fast your router answers; and the totals since
  Pulse started
- **Disks**: read and write speeds, for each disk, and the free space on every volume
- **Battery**, on laptops: charge, time left, health, charge cycles and power
- **Sensors**: temperatures, fans and power draw, and on a Mac, macOS's thermal state

The window opens wide enough to show every card without scrolling, as far as your screen has the room.
The cards stand in three columns, and in two or one when you make the window narrower or zoom in.

Every card but Sensors has a graph of the last minute, 10 minutes or hour. The graphs start folded, to
keep the page short: the arrow at the right of a card opens its graph, and Pulse remembers which ones
you open.

It updates once a second, and you can pause it.

The **record** button, or <kbd>Ctrl</kbd> <kbd>R</kbd> (<kbd>⌘</kbd> <kbd>R</kbd> on a Mac), writes
each second's readings to a CSV file in **Documents › Pulse**, ready for a spreadsheet: CPU, memory,
swap, GPU, network, disk, load, temperature and battery. It keeps recording while paused, and on every
page.

On Linux, Pulse reads everything directly from `/proc` and `/sys`. On macOS it asks the kernel through
Python's built-in `ctypes`. It needs no admin rights on either.

### Apps

Every app with its share of the processor, its memory, threads and disk traffic, and on a Mac its
network traffic. Sort by any column, search by name, or switch to one row for each process, with its
PID. **Quit…** asks the selected app to stop, or force-quits it.

CPU % is the share of the whole processor, as on the Processor card. Activity Monitor and `top` count
100% for each core instead, so they show up to as many times as much as your computer has cores.

### Specs

<p align="center"><img src="docs/macos-specs.png" alt="Pulse's Specs page on a Mac mini" width="100%"></p>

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

- **Other users' processes**, such as the system services that run as root. Without admin rights macOS
  only lets an app look at its own user's processes, so the Apps page lists yours.
- **Network speeds below 1 KB/s.** macOS rounds the byte counts it gives ordinary apps to whole KB, so
  speeds move in steps of about 1 KB/s, for each app too.
- **Memory speed on Apple Silicon.** macOS doesn't report it, so Specs shows the type and speed Apple
  gives for your chip, such as LPDDR5X at 7500 MT/s for the M4, and says where they come from.
- **How fast a drive's connection is.** macOS names the connection, such as Apple Fabric, USB or
  Thunderbolt, but not its speed. The speed test measures the drive itself instead.

On a Mac, temperatures and fans come from interfaces Apple doesn't document, so a new Mac or macOS
version may show fewer of them.

## On Linux

- **Disk traffic for each app** shows for your own processes only: Linux lets only root read other
  users'.
- **Network traffic for each app** isn't shown: Linux doesn't count it, and the tools that work it out,
  such as `nethogs`, need root.
- **Intel graphics** show how busy they are on Linux 5.19 or newer, counting your own apps' use.
  **NVIDIA** graphics need NVIDIA's own driver.
- **Temperatures and fans** come from the kernel's sensors, so which ones show depends on the drivers
  your hardware has.
- **Memory pressure** shows where the kernel tracks it (pressure stall information). Most do; Debian's
  needs `psi=1` among its boot options.

## License

[MIT](LICENSE)
