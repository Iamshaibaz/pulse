<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="icons/logo-dark.svg">
    <img src="icons/logo.svg" alt="Pulse" height="96">
  </picture>
</h1>

A lightweight live system monitor for Linux and macOS, built with GTK4 and libadwaita.

Pulse shows:
- CPU usage, with a 60-second history graph
- Memory use
- Disk space used and free
- Swap use
- Network download and upload speed
- CPU temperature
- Battery, uptime, and system info
- Running processes

On Linux it reads everything directly from `/proc` and `/sys`. On macOS it asks the kernel through
Python's built-in `ctypes`. Either way it needs no extra Python packages.

## Requirements

- Python 3
- GTK 4, libadwaita, and PyGObject (included by default on most GNOME desktops; for macOS see below)

## Run

```bash
python3 pulse.py
```

## Add to your app menu

```bash
./install.sh     # adds Pulse to your app menu (no admin password needed)
./uninstall.sh   # removes it
```

## macOS

Install GTK 4, libadwaita and PyGObject with [Homebrew](https://brew.sh):

```bash
brew install gtk4 libadwaita pygobject3 adwaita-icon-theme
```

Then run Pulse with Homebrew's Python, which is the one PyGObject was installed for
(`/usr/local/bin/python3` on Intel Macs):

```bash
/opt/homebrew/bin/python3 pulse.py
```

`./install.sh` puts a Pulse app in `~/Applications`, so you can open it from Launchpad or Spotlight;
`./uninstall.sh` removes it. The Disk card measures the Data volume, where your apps and files live.

What macOS can't show:
- **CPU temperature.** Apple Silicon has no public API for it, so that row says "Not available on this machine".
- **Other users' processes**, such as the system services that run as root. Without admin rights macOS
  only lets an app look at its own user's processes, so "Busiest apps" lists yours.
- **Network speeds below 1 KB/s.** macOS rounds the byte counts it gives ordinary apps to whole KB, so
  speeds move in steps of about 1 KB/s.

## License

MIT
