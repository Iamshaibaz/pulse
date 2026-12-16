# Pulse

A lightweight live system monitor for Linux, built with GTK4 and libadwaita.

Pulse shows:
- CPU usage, with a 60-second history graph
- Memory use
- Disk space used and free
- Swap use
- Network download and upload speed
- CPU temperature
- Battery, uptime, and system info
- Running processes

It reads everything directly from `/proc` and `/sys`, so it needs no extra Python packages.

## Requirements

- Python 3
- GTK 4, libadwaita, and PyGObject (included by default on most GNOME desktops)

## Run

```bash
python3 pulse.py
```

## Add to your app menu

```bash
./install.sh     # adds Pulse to your app menu (no admin password needed)
./uninstall.sh   # removes it
```

## License

MIT
