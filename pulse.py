#!/usr/bin/env python3
"""Pulse - a lightweight live system monitor for Linux and macOS (GTK4 + libadwaita).

On Linux it reads everything straight from /proc and /sys; on macOS it asks the kernel through
ctypes. Either way it needs no extra packages.

Its Specs page lists what the computer is made of; `pulse.py --specs` prints the same in a terminal.
"""
import os
import re
import sys
import csv
import glob
import gzip
import json
import math
import mmap
import time
import fcntl
import ctypes
import shutil
import signal
import socket
import struct
import platform
import plistlib
import itertools
import threading
import subprocess
from collections import deque

import gi

try:
    import cairo  # pycairo: PyGObject can't call the graph's draw function without it anyway
except ImportError:
    cairo = None

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gsk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gtk, Adw, GLib, GObject, Gdk, Gio, Gsk, Pango  # noqa: E402

APP_ID = "io.github.pulse.Monitor"
VERSION = "1.4.0"  # install.sh reads it from here for the Mac app
REFRESH_MS = 1000
HISTORY = 3600  # seconds of readings kept for the graphs: an hour
GRAPH_RANGES = {60: "1 min", 600: "10 min", 3600: "1 hour"}  # what the graphs can show, in seconds
IS_MAC = sys.platform == "darwin"
ICON_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "icons")
# pulse.py also works copied on its own; then it uses the desktop's generic monitor icon
APP_ICON = APP_ID if os.path.exists(os.path.join(ICON_DIR, APP_ID + ".svg")) else "utilities-system-monitor"
ZOOM_LEVELS = (0.5, 0.67, 0.75, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0)  # the steps of Ctrl + and Ctrl -
# Pulse's settings, such as the zoom; not in ~/.config/pulse, which is PulseAudio's
SETTINGS_FILE = os.path.join(GLib.get_user_config_dir(), APP_ID, "settings.json")


# ---------------------------------------------------------------- data readers
def read_cpu_times():
    """Clock ticks since boot, for all cores together and then each: [(idle, total, user, system, I/O wait,
    steal)]. Idle includes I/O wait; user includes nice; system includes the time on interrupts."""
    out = []
    with open("/proc/stat") as f:
        for line in f:
            if not line.startswith("cpu"):
                break
            user, nice, system, idle, iowait, irq, softirq, steal = ([int(v) for v in line.split()[1:9]] + [0] * 8)[:8]
            # guest time is counted in user time already, so it isn't added again
            out.append((idle + iowait, user + nice + system + idle + iowait + irq + softirq + steal,
                        user + nice, system + irq + softirq, iowait, steal))
    return out


_freq_files = []  # each core's cpufreq file, found once


def read_cpu_clock():
    """The cores' clock now, in Hz: (average, fastest), or None where Linux doesn't say (some virtual
    machines)."""
    if not _freq_files:
        _freq_files.extend(glob.glob(f"{SYSFS}/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq") or [""])
    khz = [k for k in (_int(_read(path)) for path in _freq_files if path) if k]
    return (sum(khz) / len(khz) * 1000, max(khz) * 1000) if khz else None


def read_core_kinds():
    """For processors with two kinds of core, "P" (performance) or "E" (efficiency) for each CPU in
    /proc/stat's order; otherwise None. Intel lists its hybrid processors' cores apart; ARM ones tell each
    core's capacity, the smallest being the efficiency cores."""
    base = f"{SYSFS}/devices/system/cpu"
    online = sorted(_cpulist(_read(f"{base}/online")))  # /proc/stat lists these, in this order
    perf = _cpulist(_read(f"{SYSFS}/devices/cpu_core/cpus"))
    eff = _cpulist(_read(f"{SYSFS}/devices/cpu_atom/cpus"))
    if perf and eff:
        return ["P" if i in perf else "E" if i in eff else None for i in online]
    caps = [_int(_read(f"{base}/cpu{i}/cpu_capacity")) for i in online]
    if caps and all(caps) and len(set(caps)) > 1:
        return ["E" if c == min(caps) else "P" for c in caps]
    return None


def read_smt():
    """Whether cores run two threads each (Hyper-Threading, SMT)."""
    siblings = _read(f"{SYSFS}/devices/system/cpu/cpu0/topology/thread_siblings_list") or ""
    return "," in siblings or "-" in siblings


def read_task_counts():
    """(processes, threads) on the computer now."""
    procs = sum(1 for d in os.listdir(PROCFS) if d.isdigit())
    loadavg = (_read(f"{PROCFS}/loadavg") or "").split()  # "0.52 0.58 0.59 3/1012 12345"
    threads = _int(loadavg[3].partition("/")[2]) if len(loadavg) > 3 else None
    return procs, threads


def read_load():
    """How many tasks were running or waiting for a core, on average over the last 1, 5 and 15 minutes;
    None where the system doesn't say."""
    try:
        return os.getloadavg()
    except OSError:
        return None


def read_meminfo():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            key, val = line.split(":", 1)
            info[key] = int(val.split()[0]) * 1024
    return info


CACHE_NOTE = "Files kept in memory so they open faster, given back as soon as apps need the room"


def memory_parts(mi):
    """What memory holds, from read_meminfo's numbers: [(name, bytes, what it is)]; the rest is free.
    The parts in use add up to the Memory card's "in use"."""
    if "Wired" in mi:  # macOS: as Activity Monitor splits it
        return [("App", mi["App"], "Memory apps are using"),
                ("Wired", mi["Wired"], "Memory the system keeps for itself, which can't be compressed or swapped"),
                ("Compressed", mi["Compressed"], "Memory apps haven't used lately, squeezed to make room"),
                ("Cached files", mi["Cached files"], CACHE_NOTE)]
    total, available = mi.get("MemTotal", 0), mi.get("MemAvailable", 0)
    return [("In use", total - available, "Memory apps and the system are using"),
            ("Cache", max(available - mi.get("MemFree", 0), 0), CACHE_NOTE)]


def read_memory_pressure():
    """How short of memory the computer is, as (value, explanation); None where the kernel doesn't say
    (before Linux 4.20, or with pressure stall information turned off)."""
    line = (_read(f"{PROCFS}/pressure/memory") or "").partition("\n")[0]  # "some avg10=0.00 avg60=0.00 …"
    avg = dict(part.split("=", 1) for part in line.split()[1:] if "=" in part)
    try:
        ten, sixty = float(avg["avg10"]), float(avg.get("avg60", 0))
    except (KeyError, ValueError):
        return None
    return (f"{ten:.0f}%", f"The share of time some app had to wait for memory: {ten:.1f}% over the last "
                           f"10 seconds, {sixty:.1f}% over the last minute")


def read_swap_bytes():
    """Bytes read back from swap and written out to it since the computer started: (in, out)."""
    pages = {}
    for line in (_read(f"{PROCFS}/vmstat") or "").splitlines():
        key, _, value = line.partition(" ")
        if key in ("pswpin", "pswpout"):
            pages[key] = _int(value) or 0
    return pages.get("pswpin", 0) * PAGE, pages.get("pswpout", 0) * PAGE


_net_kinds = {}  # interface -> what it is; asked again every minute, as adapters come and go
_net_kinds_at = [0.0]


def net_kind(iface):
    """What a Linux network interface is: "wifi", "ethernet", "vpn", "virtual" or "loopback"."""
    path = f"{SYSFS}/class/net/{iface}"
    arp_type = _read(path + "/type")
    if iface == "lo" or arp_type == "772":
        return "loopback"
    if os.path.exists(path + "/device"):  # hardware: an adapter, or a virtual machine's own
        return "wifi" if os.path.isdir(path + "/wireless") or os.path.exists(path + "/phy80211") else "ethernet"
    # VPNs: tun devices (IFF_TUN), WireGuard and other links without Ethernet framing, PPP, IP tunnels.
    # A tap device (IFF_TAP) is usually a virtual machine's network card instead.
    try:
        tun = int(_read(path + "/tun_flags") or "", 0)  # written in hex, as "0x1001"
    except ValueError:
        tun = None
    if (tun is not None and tun & 1) or arp_type in ("65534", "512", "768", "776", "778") \
            or iface.startswith(("wg", "tun", "tailscale", "zt", "ppp", "vpn")):
        return "vpn"
    return "virtual"  # bridges, Docker's and virtual machines' links, VLANs


def read_interfaces():
    """Each network interface's bytes received and sent since boot, and what it is:
    {iface: (in, out, kind)}."""
    now = time.monotonic()
    if now - _net_kinds_at[0] > 60:
        _net_kinds.clear()
        _net_kinds_at[0] = now
    out = {}
    with open(f"{PROCFS}/net/dev") as f:
        for line in f.readlines()[2:]:
            name, data = line.split(":", 1)
            name = name.strip()
            if name not in _net_kinds:
                _net_kinds[name] = net_kind(name)
            fields = data.split()
            out[name] = (int(fields[0]), int(fields[8]), _net_kinds[name])
    return out


def hardware_ifaces(interfaces):
    """The interfaces of read_interfaces() whose traffic makes the network's total.

    Only adapters count: a VPN's traffic also crosses the Wi-Fi or Ethernet port, and so does a
    container's or a virtual machine's, through their bridges, so adding those up would count the same
    bytes two or three times. Where there is no adapter at all, as inside a container, every interface but
    loopback and VPNs counts."""
    hw = [name for name, v in interfaces.items() if v[2] in ("wifi", "ethernet")]
    return hw or [name for name, v in interfaces.items() if v[2] not in ("loopback", "vpn")] \
        or [name for name, v in interfaces.items() if v[2] != "loopback"]


def net_totals(interfaces):
    """Bytes received and sent over the network hardware, from read_interfaces()."""
    names = hardware_ifaces(interfaces)
    return sum(interfaces[n][0] for n in names), sum(interfaces[n][1] for n in names)


def read_net_bytes():
    return net_totals(read_interfaces())


# network detail: each connection's address, the Wi-Fi signal, how fast the router answers. Some of these
# run commands, so the Worker reads them, away from the window.
class IfAddrs(ctypes.Structure):  # struct ifaddrs, <ifaddrs.h>
    pass


IfAddrs._fields_ = [("ifa_next", ctypes.POINTER(IfAddrs)), ("ifa_name", ctypes.c_char_p),
                    ("ifa_flags", ctypes.c_uint), ("ifa_addr", ctypes.c_void_p), ("ifa_netmask", ctypes.c_void_p),
                    ("ifa_dstaddr", ctypes.c_void_p), ("ifa_data", ctypes.c_void_p)]
_libc_any = []  # the C library, loaded when first wanted


def read_addresses():
    """Each interface's IP addresses, IPv4 first: {iface: ["192.168.1.20", "2a02:…"]}. Link-local ones
    (169.254.…, fe80::…), which any connection has, are left out."""
    if not _libc_any:
        libc = ctypes.CDLL(None)
        libc.getifaddrs.argtypes = [ctypes.POINTER(ctypes.POINTER(IfAddrs))]
        libc.freeifaddrs.argtypes = [ctypes.POINTER(IfAddrs)]
        _libc_any.append(libc)
    libc, head = _libc_any[0], ctypes.POINTER(IfAddrs)()
    if libc.getifaddrs(ctypes.byref(head)):
        return {}
    out = {}
    try:
        node = head
        while node:
            ifa = node.contents
            addr = None
            if ifa.ifa_addr:
                raw = ctypes.string_at(ifa.ifa_addr, 2)  # BSD's sockaddr starts with its length
                family = raw[1] if IS_MAC else int.from_bytes(raw, sys.byteorder)
                if family == socket.AF_INET:
                    addr = socket.inet_ntop(family, ctypes.string_at(ifa.ifa_addr + 4, 4))
                    addr = None if addr.startswith("169.254.") else addr
                elif family == socket.AF_INET6:
                    addr = socket.inet_ntop(family, ctypes.string_at(ifa.ifa_addr + 8, 16))
                    addr = None if addr.lower().startswith("fe80") else addr
            if addr:
                out.setdefault(ifa.ifa_name.decode(errors="replace"), []).append(addr)
            node = ifa.ifa_next
    finally:
        libc.freeifaddrs(head)
    return {name: sorted(addrs, key=lambda a: ":" in a) for name, addrs in out.items()}


def read_gateway():
    """The router: (its IPv4 address, the interface that reaches it), from the default route; or None."""
    best = None
    for line in (_read(f"{PROCFS}/net/route") or "").splitlines()[1:]:
        f = line.split()  # Iface Destination Gateway Flags RefCnt Use Metric Mask…, in hex
        if len(f) >= 8 and f[1] == "00000000" and int(f[3], 16) & 2:  # to anywhere, through a gateway
            if best is None or int(f[6]) < best[0]:
                best = (int(f[6]), socket.inet_ntoa(struct.pack("=I", int(f[2], 16))), f[0])
    return best[1:] if best else None


def find_tool(name):
    """A command's path, looking in the admin folders too (iw is in /usr/sbin, out of most users' PATH)."""
    return shutil.which(name, path=os.pathsep.join((os.environ.get("PATH", ""), "/usr/sbin", "/sbin",
                                                   "/usr/bin", "/bin")))


def ping_ms(host):
    """How long host takes to answer one ping, in ms; None if it doesn't answer within a second, False
    where there's no ping command."""
    ping = "/sbin/ping" if IS_MAC else find_tool("ping")
    if not ping:
        return False
    wait = ("-t", "1") if IS_MAC else ("-W", "1")  # macOS's -W is in ms, Linux's in seconds
    m = re.search(r"time[=<]([\d.]+) ?ms", _run(ping, "-n", "-c", "1", *wait, host, timeout=3))
    return float(m.group(1)) if m else None


def read_wifi():
    """The Wi-Fi connection now: {"iface", "signal" and "noise" in dBm, "rate" in Mb/s}; None if there's
    none. Linux gives the signal in /proc/net/wireless, and iw (when installed) the speed."""
    for line in (_read(f"{PROCFS}/net/wireless") or "").splitlines()[2:]:
        iface, _, rest = line.partition(":")
        f = rest.split()  # status, link quality, signal level, noise level…
        if len(f) < 4:
            continue
        signal, noise = float(f[2].rstrip(".")), float(f[3].rstrip("."))
        if signal > 0:  # some drivers give it as an unsigned byte
            signal -= 256
        if signal <= -256 or signal == 0:  # not connected
            continue
        wifi = {"iface": iface.strip(), "signal": signal, "noise": noise if -256 < noise < 0 else None, "rate": None}
        iw = find_tool("iw")
        link = iw and iw_link(_run(iw, "dev", wifi["iface"], "link", timeout=3))
        if link:
            wifi["rate"] = link.get("rate")
        return wifi
    return None


def read_link_speeds(interfaces):
    """Each Ethernet port's speed now, in Mb/s: {iface: speed}."""
    speeds = {}
    for name, (_, _, kind) in interfaces.items():
        if kind == "ethernet":
            try:
                speed = ethtool_link(name).get("speed")
            except OSError:  # a driver that doesn't say, as many virtual machines' don't
                speed = None
            if speed:
                speeds[name] = speed
    return speeds


VPN_NAMES = (("wg", "WireGuard"), ("tailscale", "Tailscale"), ("zt", "ZeroTier"), ("ppp", "PPP"))  # by name


def wifi_quality(dbm):
    return "excellent" if dbm >= -55 else "good" if dbm >= -65 else "fair" if dbm >= -75 else "weak"


# sensors: what the kernel's hardware monitors (hwmon) give, named by the chip they belong to
HWMON_TITLES = (("coretemp", "Processor"), ("k10temp", "Processor"), ("zenpower", "Processor"),
                ("cpu_thermal", "Processor"), ("soc_thermal", "Processor"), ("nvme", "SSD"), ("drivetemp", "Disk"),
                ("amdgpu", "Graphics"), ("radeon", "Graphics"), ("nouveau", "Graphics"), ("i915", "Graphics"),
                ("xe", "Graphics"), ("iwlwifi", "Wi-Fi"), ("mt7", "Wi-Fi"), ("ath1", "Wi-Fi"), ("pch_", "Chipset"),
                ("acpitz", "Motherboard"), ("nct", "Motherboard"), ("it87", "Motherboard"), ("f718", "Motherboard"),
                ("thinkpad", "Laptop"), ("dell_smm", "Laptop"), ("asus", "Laptop"), ("hp", "Laptop"),
                ("applesmc", "Mac"), ("BAT", "Battery"), ("spd", "Memory"), ("jc42", "Memory"))


def _numbered(path):
    """temp2_input before temp10_input."""
    return [int(n) for n in re.findall(r"\d+", os.path.basename(path))]


def read_sensors():
    """Temperatures, fans and power: {"temps": [(title, hottest °C, note)], "fans": [(title, rpm, slowest,
    fastest)], "power": [(title, W, note)], "cpu": the processor's °C or None, "thermal": None}."""
    out = {"temps": [], "fans": [], "power": [], "cpu": None, "thermal": None}
    for hw in sorted(glob.glob(f"{SYSFS}/class/hwmon/hwmon*"), key=_numbered):
        chip = _read(hw + "/name") or ""
        title = next((t for prefix, t in HWMON_TITLES if chip.startswith(prefix)), chip)
        model = " ".join((_read(hw + "/device/model") or "").split())  # an NVMe drive's
        readings = []
        inputs = sorted(glob.glob(hw + "/temp*_input"), key=_numbered)
        for path in inputs:
            value = _int(_read(path))  # m°C
            if value is not None and -40000 < value < 150000 and value != 0:
                label = _read(path[:-6] + "_label") or (f"sensor {_numbered(path)[0]}" if len(inputs) > 1 else "")
                readings.append((label, value / 1000))
        if readings:
            hottest = max(t for _, t in readings)
            shown = ", ".join(f"{label} {t:.0f} °C" for label, t in readings[:4] if label)
            more = f" and {len(readings) - 4} more" if len(readings) > 4 else ""
            out["temps"].append((title, hottest, " · ".join(filter(None, (model, shown + more)))))
            if title == "Processor" and (out["cpu"] is None or hottest > out["cpu"]):
                out["cpu"] = hottest
        fans = sorted(glob.glob(hw + "/fan*_input"), key=_numbered)
        for path in fans:
            rpm = _int(_read(path))
            # a board lists headers with no fan on them at 0; a laptop's only fan can stop when cool
            if rpm is None or (rpm == 0 and len(fans) > 2):
                continue
            label = _read(path[:-6] + "_label") or (f"Fan {_numbered(path)[0]}" if len(fans) > 1 else "Fan")
            out["fans"].append((label, rpm, _int(_read(path[:-6] + "_min")), _int(_read(path[:-6] + "_max"))))
        for path in sorted(glob.glob(hw + "/power*_average") + glob.glob(hw + "/power*_input"), key=_numbered):
            microwatts = _int(_read(path))
            if microwatts:
                label = _read(re.sub(r"_(average|input)$", "_label", path))
                out["power"].append((f"{title} power", microwatts / 1e6, label or ""))
                break  # one per chip: average and input are the same reading
    if out["cpu"] is None:  # no processor chip in hwmon: the ACPI thermal zone is the nearest
        out["cpu"] = next((t for title, t, _ in out["temps"] if title == "Motherboard"), None)
    order = [title for _, title in HWMON_TITLES]
    out["temps"].sort(key=lambda temp: order.index(temp[0]) if temp[0] in order else len(order))
    return out


def read_battery():
    """The battery: {"percent", "status" (Charging, Discharging, Full, Not charging), "time_left" in s,
    "health" in % of its first capacity, "cycles", "watts" going in or out, "temp" in °C}, leaving out what it
    doesn't tell; None without one."""
    for path in sorted(glob.glob(f"{SYSFS}/class/power_supply/*")):
        # "Device": a mouse's or headphones' battery, not the computer's
        if _read(path + "/type") != "Battery" or _read(path + "/scope") == "Device":
            continue
        percent = _int(_read(path + "/capacity"))
        if percent is None:
            continue
        bat = {"percent": percent, "status": _read(path + "/status") or "Unknown"}
        # energy in µWh and power in µW, or else charge in µAh and current in µA
        now, full, design = (_int(_read(f"{path}/energy_{k}")) for k in ("now", "full", "full_design"))
        rate = _int(_read(path + "/power_now"))
        watts = rate and abs(rate) / 1e6
        if now is None:
            now, full, design = (_int(_read(f"{path}/charge_{k}")) for k in ("now", "full", "full_design"))
            rate, volts = _int(_read(path + "/current_now")), _int(_read(path + "/voltage_now"))
            watts = rate and volts and abs(rate) * volts / 1e12
        rate = abs(rate or 0)  # some drivers give it below 0 while draining
        if rate and now is not None:
            if bat["status"] == "Discharging":
                bat["time_left"] = now / rate * 3600
            elif bat["status"] == "Charging" and full:
                bat["time_left"] = max(full - now, 0) / rate * 3600
        if full and design:
            bat["health"] = 100 * full / design
        bat["cycles"] = _int(_read(path + "/cycle_count")) or None  # 0: it doesn't count them
        bat["watts"] = watts or None
        temp = _int(_read(path + "/temp"))  # tenths of °C
        bat["temp"] = temp / 10 if temp else None
        return bat
    return None


def read_uptime():
    with open("/proc/uptime") as f:
        return format_uptime(int(float(f.read().split()[0])))


def format_uptime(secs):
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}d {h}h {m}m"
    if h:
        return f"{h}h {m}m"
    return f"{m}m"


def read_os_name():
    try:
        with open("/etc/os-release") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return "Linux"


def read_cpu_model():
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return "CPU"


DISK_PATH = "/"
DISK_UNIT = 1024  # bytes per KB on the Disk card


PAGE = os.sysconf("SC_PAGE_SIZE")
CLK = os.sysconf("SC_CLK_TCK")


_full_names = {}  # (pid, start time) -> its full name, where the kernel's is cut at 15 characters


def _full_name(pid, comm, start):
    """A process's name in full: /proc/<pid>/stat cuts it at 15 characters ("gnome-shell-cal"), but its
    command line starts with the whole of it ("gnome-shell-calendar-server")."""
    if len(comm) < 15:
        return comm
    key = (pid, start)
    if key not in _full_names:
        base = os.path.basename((_read(f"{PROCFS}/{pid}/cmdline") or "").split("\0")[0])
        _full_names[key] = base if base.startswith(comm) else comm
    return _full_names[key]


PF_KTHREAD = 0x00200000  # a process's flag: it is one of the kernel's own threads


def read_processes(io=False):
    """Each process: {pid: (name, CPU time in clock ticks, memory in bytes, threads, bytes read from disk,
    bytes written)}. The disk counts come from /proc/<pid>/io, only when io is asked, and only for the
    user's own processes (others' say None). The kernel's own threads (kworker/0:1 and a hundred more)
    are left out, as htop does: they aren't apps, and hold no memory of their own."""
    procs = {}
    for pid in os.listdir(PROCFS):
        if not pid.isdigit():
            continue
        try:
            with open(f"{PROCFS}/{pid}/stat") as f:
                data = f.read()
            # the name is in parentheses and may hold spaces and parentheses itself
            lpar, rpar = data.index("("), data.rindex(")")
            rest = data[rpar + 2:].split()
            # state ppid … flags(6) … utime(11) stime(12) … num_threads(17) … starttime(19) vsize rss(21)
            if int(rest[6]) & PF_KTHREAD:
                continue
            name = _full_name(int(pid), data[lpar + 1:rpar], rest[19])
            ticks, threads, rss = int(rest[11]) + int(rest[12]), int(rest[17]), int(rest[21]) * PAGE
        except (OSError, ValueError, IndexError):
            continue
        read = written = None
        if io:
            try:
                with open(f"{PROCFS}/{pid}/io") as f:
                    counts = dict(line.split(": ", 1) for line in f.read().splitlines() if ": " in line)
                read, written = int(counts["read_bytes"]), int(counts["write_bytes"])
            except (OSError, KeyError, ValueError):
                pass
        procs[int(pid)] = (name, ticks, rss, threads, read, written)
    if len(_full_names) > 2 * len(procs) + 100:  # forget the processes that ended
        for key in [k for k in _full_names if k[0] not in procs]:
            del _full_names[key]
    return procs


# disks: whole ones only, not their partitions or what is built on them (loop devices, LVM, RAID,
# encryption), so no byte is counted twice
SKIP_BLOCK = ("loop", "ram", "zram", "dm-", "md", "sr", "fd", "nbd", "zd", "drbd")


def is_disk(name):
    """Whether a /sys/block name is a disk of its own, not a virtual one or a hidden part of one."""
    return not name.startswith(SKIP_BLOCK) and not re.search(r"boot\d|rpmb|^nvme\d+c\d+", name)


def linux_disk_model(path):
    """A disk's maker and model from its /sys/block folder, such as "Samsung SSD 980 PRO 1TB"; or ""."""
    dev = path + "/device"
    model = " ".join((_read(dev + "/model") or _read(dev + "/name") or "").split())
    vendor = (_read(dev + "/vendor") or "").strip()  # SCSI's, such as "SanDisk"; a number on virtio
    if model and vendor and vendor.upper() not in ("ATA", "NVME") and not vendor.startswith("0x") \
            and not model.lower().startswith(vendor.lower()):
        model = f"{vendor} {model}"
    return model


def read_disk_io():
    """Bytes each disk has read and written since the computer started, and how long it was busy in ms:
    {name: (read, written, busy)}."""
    out = {}
    for line in (_read(f"{PROCFS}/diskstats") or "").splitlines():
        # major minor name reads merged sectors-read ms writes merged sectors-written ms in-flight busy-ms …
        f = line.split()
        # partitions are listed too, but have no folder of their own in /sys/block
        if len(f) >= 13 and is_disk(f[2]) and os.path.exists(f"{SYSFS}/block/{f[2]}/device"):
            out[f[2]] = (int(f[5]) * 512, int(f[9]) * 512, int(f[12]))  # always 512-byte sectors here
    return out


_disk_labels = {}  # disk -> (model, note): asked once each


def disk_label(name):
    """(model, note) for a disk that read_disk_io names, such as ("Samsung SSD 980 1TB", "nvme0n1")."""
    if name not in _disk_labels:
        path = f"{SYSFS}/block/{name}"
        real = os.path.realpath(path)
        removable = _read(path + "/removable") == "1" or "/usb" in real
        virtual = name.startswith(("vd", "xvd")) or "/virtio" in real  # a virtual machine's: they have no model
        _disk_labels[name] = (linux_disk_model(path) or ("Virtual disk" if virtual else "Disk"),
                              f"{name} · removable" if removable else name)
    return _disk_labels[name]


# the file systems of disks: others are in memory (tmpfs), the system's own (proc, cgroup…), on the network
# or read-only images (squashfs, iso9660), whose space says nothing
LOCAL_FILESYSTEMS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "vfat", "exfat", "ntfs", "ntfs3",
                     "fuseblk", "zfs", "bcachefs", "jfs", "reiserfs", "hfsplus", "nilfs2"}
FS_NAMES = {"vfat": "FAT", "exfat": "exFAT", "ntfs": "NTFS", "ntfs3": "NTFS", "fuseblk": "FUSE",
            "apfs": "APFS", "hfs": "Mac OS Extended", "msdos": "FAT"}


def _unescape_mount(text):
    r"""/proc/mounts writes spaces and tabs in paths as octal, such as \040."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), text)


def read_volumes():
    """The space on each mounted volume: [(mount point, name, file system, total, used, free)], "/"
    first. A volume mounted twice (bind mounts, btrfs subvolumes, a ZFS pool's datasets) is there once."""
    seen, out = set(), []
    for line in (_read(f"{PROCFS}/self/mounts") or "").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        device, mount, kind = _unescape_mount(parts[0]), _unescape_mount(parts[1]), parts[2]
        key = device.split("/")[0] if kind == "zfs" else device
        # "/" always: in a container or a live session it is an overlay
        if (mount != "/" and kind not in LOCAL_FILESYSTEMS) or key in seen or not os.path.isdir(mount):
            continue
        try:
            st = os.statvfs(mount)
        except OSError:
            continue
        if st.f_blocks:
            seen.add(key)
            name = os.path.basename(mount) if mount.startswith(("/media/", "/run/media/")) else mount
            out.append((mount, name, FS_NAMES.get(kind, kind), st.f_blocks * st.f_frsize,
                        (st.f_blocks - st.f_bfree) * st.f_frsize, st.f_bavail * st.f_frsize))
    return sorted(out, key=lambda v: (v[0] != "/", v[0]))


def disk_path_volume():
    """Where read_volumes finds none: the space where Pulse looks by default."""
    du = shutil.disk_usage(DISK_PATH)
    return [(DISK_PATH, DISK_PATH, "", du.total, du.used, du.free)]


# graphics: AMD's driver tells its use in sysfs and NVIDIA's through its NVML library; the others (Intel's,
# and most ARM boards') tell how long each app used the GPU in /proc/<pid>/fdinfo, as `intel_gpu_top`
# and nvtop read it
_gpu_devices = []  # the PCI display controllers, found once


def _linux_gpu_devices():
    if not _gpu_devices:
        for dev in sorted(glob.glob(f"{SYSFS}/bus/pci/devices/*")):
            if (_read(dev + "/class") or "").startswith("0x03"):
                _gpu_devices.append({"dir": dev, "slot": os.path.basename(dev), "driver": _driver(dev),
                                     "name": pci_device_name(dev)})
        _gpu_devices.append(None)  # looked
    return [g for g in _gpu_devices if g]


class NvmlUtilization(ctypes.Structure):  # nvmlUtilization_t, <nvml.h>
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class NvmlMemory(ctypes.Structure):  # nvmlMemory_t
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


class NvmlPciInfo(ctypes.Structure):  # nvmlPciInfo_t
    _fields_ = [("busIdLegacy", ctypes.c_char * 16), ("domain", ctypes.c_uint), ("bus", ctypes.c_uint),
                ("device", ctypes.c_uint), ("pciDeviceId", ctypes.c_uint), ("pciSubSystemId", ctypes.c_uint),
                ("busId", ctypes.c_char * 32)]


_nvml = []  # NVIDIA's library once started, or None where there is none


def read_nvidia():
    """Each NVIDIA GPU's use, by its PCI slot's last 7 characters ("01:00.0")."""
    if not _nvml:
        try:
            lib = ctypes.CDLL("libnvidia-ml.so.1")
            _nvml.append(lib if lib.nvmlInit_v2() == 0 else None)
        except OSError:
            _nvml.append(None)
    lib, out = _nvml[0], {}
    count = ctypes.c_uint()
    if not lib or lib.nvmlDeviceGetCount_v2(ctypes.byref(count)):
        return out
    for i in range(count.value):
        handle = ctypes.c_void_p()
        pci = NvmlPciInfo()
        if lib.nvmlDeviceGetHandleByIndex_v2(i, ctypes.byref(handle)) or \
                lib.nvmlDeviceGetPciInfo_v3(handle, ctypes.byref(pci)):
            continue
        util, mem, temp, power = NvmlUtilization(), NvmlMemory(), ctypes.c_uint(), ctypes.c_uint()
        gpu = {"busy": None if lib.nvmlDeviceGetUtilizationRates(handle, ctypes.byref(util)) else util.gpu}
        if not lib.nvmlDeviceGetMemoryInfo(handle, ctypes.byref(mem)):
            gpu["memory"], gpu["memory_total"] = mem.used, mem.total
        if not lib.nvmlDeviceGetTemperature(handle, 0, ctypes.byref(temp)):  # NVML_TEMPERATURE_GPU
            gpu["temp"] = temp.value
        if not lib.nvmlDeviceGetPowerUsage(handle, ctypes.byref(power)):  # in mW
            gpu["power"] = power.value / 1000
        out[pci.busId.decode()[-7:].lower()] = gpu
    return out


_drm_prev = {}  # (device, client) -> (when, {engine: GPU time used in ns, or (cycles, total cycles)})


def read_drm_busy():
    """How busy each GPU was since the last call, from its clients' fdinfo: {PCI slot or driver: %}, the
    busiest engine's share of the time (3D, video, copying…). Only apps Pulse may look into count: the
    user's own, which on a desktop includes the compositor that draws the screen."""
    now, clients = time.monotonic(), {}
    for pid in os.listdir(PROCFS):
        if not pid.isdigit():
            continue
        try:
            fds = os.listdir(f"{PROCFS}/{pid}/fd")
        except OSError:  # another user's, or gone
            continue
        for fd in fds:
            try:
                if not os.readlink(f"{PROCFS}/{pid}/fd/{fd}").startswith("/dev/dri/"):
                    continue
                with open(f"{PROCFS}/{pid}/fdinfo/{fd}") as f:
                    info = dict((k.strip(), v.strip()) for k, _, v in (line.partition(":") for line in f))
            except OSError:
                continue
            device = info.get("drm-pdev") or info.get("drm-driver")
            if not device or not info.get("drm-client-id"):
                continue
            engines = {}
            for key, value in info.items():
                if key.startswith("drm-engine-") and value.endswith(" ns"):  # "drm-engine-render: 1234 ns"
                    # an engine class may have several engines, such as two for video
                    capacity = _int(info.get(f"drm-engine-capacity-{key[11:]}")) or 1
                    engines[key[11:]] = int(value.split()[0]) / capacity
                elif key.startswith("drm-cycles-"):  # Intel's xe: busy cycles out of the GPU's total cycles
                    total = _int(info.get(f"drm-total-cycles-{key[11:]}"))
                    if total:
                        engines[key[11:]] = (int(value.split()[0]), total)
            clients[(device, info["drm-client-id"])] = (now, engines)  # an app's fds can share one client
    busy = {}
    for (device, client), (when, engines) in clients.items():
        old = _drm_prev.get((device, client))
        if not old:  # new since the last time: it counts from the next
            busy.setdefault(device, {})
            continue
        shares = busy.setdefault(device, {})
        for engine, value in engines.items():
            before = old[1].get(engine)
            if isinstance(value, tuple) and isinstance(before, tuple) and value[1] > before[1]:
                share = (value[0] - before[0]) / (value[1] - before[1])
            elif isinstance(value, float) and isinstance(before, float):
                share = (value - before) / 1e9 / max(when - old[0], 1e-3)
            else:
                continue
            shares[engine] = shares.get(engine, 0) + max(share, 0)
    _drm_prev.clear()
    _drm_prev.update(clients)
    return {device: min(100 * max(shares.values(), default=0), 100) for device, shares in busy.items()}


def read_gpus():
    """Each GPU's use now: [{"name", "busy" %, "memory" and "memory_total" in bytes, "temp" in °C, "power"
    in W, "own_apps": counted from the user's apps only}], leaving out what a GPU doesn't tell."""
    drivers = {d["driver"] for d in _linux_gpu_devices()}
    nvidia = read_nvidia() if "nvidia" in drivers else {}
    drm = read_drm_busy() if not drivers or drivers - {"amdgpu", "nvidia"} else {}
    gpus = []
    for dev in _linux_gpu_devices():
        gpu, path = {"name": dev["name"]}, dev["dir"]
        if dev["driver"] == "amdgpu":
            gpu["busy"] = _int(_read(path + "/gpu_busy_percent"))
            gpu["memory"], gpu["memory_total"] = (_int(_read(path + f"/mem_info_vram_{k}")) for k in ("used", "total"))
            for hwmon in glob.glob(path + "/hwmon/hwmon*")[:1]:
                temp = _int(_read(hwmon + "/temp1_input"))  # m°C, at the chip's edge
                power = _int(_read(hwmon + "/power1_average") or _read(hwmon + "/power1_input"))  # µW
                gpu["temp"], gpu["power"] = temp and temp / 1000, power and power / 1e6
        gpu.update(nvidia.get(dev["slot"][-7:].lower(), {}))
        if gpu.get("busy") is None and dev["slot"] in drm:
            gpu["busy"], gpu["own_apps"] = drm[dev["slot"]], True
        if gpu.get("busy") is not None:
            gpus.append(gpu)
    if not _linux_gpu_devices():  # boards whose graphics aren't on PCI, such as the Raspberry Pi's
        gpus = [{"name": f"Built-in graphics ({device})", "busy": share, "own_apps": True}
                for device, share in drm.items() if ":" not in device]
    return gpus


# ---------------------------------------------------------------- macOS readers
# The same readings as above, asked from the kernel through ctypes. The structs copy the macOS SDK
# headers named next to them.
CPU_STATE_MAX = 4  # <mach/machine.h>: user, system, idle, nice
PROCESSOR_CPU_LOAD_INFO = 2  # <mach/processor_info.h>
HOST_VM_INFO64 = 4  # <mach/host_info.h>
CTL_NET, PF_ROUTE, NET_RT_IFLIST2 = 4, 17, 6  # <sys/sysctl.h>, <sys/socket.h>
RTM_IFINFO2 = 0x12  # <net/route.h>
IFF_LOOPBACK = 0x8  # <net/if.h>
PROC_PIDTASKINFO = 4  # <sys/proc_info.h>
MAC_DATA_VOLUME = "/System/Volumes/Data"
U8, U32, I32, U64 = ctypes.c_uint8, ctypes.c_uint32, ctypes.c_int32, ctypes.c_uint64


class VMStatistics64(ctypes.Structure):  # struct vm_statistics64, <mach/vm_statistics.h>
    _fields_ = [("free_count", U32), ("active_count", U32), ("inactive_count", U32), ("wire_count", U32),
                ("zero_fill_count", U64), ("reactivations", U64), ("pageins", U64), ("pageouts", U64),
                ("faults", U64), ("cow_faults", U64), ("lookups", U64), ("hits", U64), ("purges", U64),
                ("purgeable_count", U32), ("speculative_count", U32),
                ("decompressions", U64), ("compressions", U64), ("swapins", U64), ("swapouts", U64),
                ("compressor_page_count", U32), ("throttled_count", U32),
                ("external_page_count", U32), ("internal_page_count", U32),
                ("total_uncompressed_pages_in_compressor", U64), ("swapped_count", U64)]


class XswUsage(ctypes.Structure):  # struct xsw_usage, <sys/sysctl.h>
    _fields_ = [("xsu_total", U64), ("xsu_avail", U64), ("xsu_used", U64),
                ("xsu_pagesize", U32), ("xsu_encrypted", ctypes.c_int)]


class IfData64(ctypes.Structure):  # struct if_data64, <net/if_var.h>
    # declared under #pragma pack(4), but every field already sits on its natural boundary
    _fields_ = [("ifi_type", U8), ("ifi_typelen", U8), ("ifi_physical", U8), ("ifi_addrlen", U8),
                ("ifi_hdrlen", U8), ("ifi_recvquota", U8), ("ifi_xmitquota", U8), ("ifi_unused1", U8),
                ("ifi_mtu", U32), ("ifi_metric", U32), ("ifi_baudrate", U64),
                ("ifi_ipackets", U64), ("ifi_ierrors", U64), ("ifi_opackets", U64), ("ifi_oerrors", U64),
                ("ifi_collisions", U64), ("ifi_ibytes", U64), ("ifi_obytes", U64),
                ("ifi_imcasts", U64), ("ifi_omcasts", U64), ("ifi_iqdrops", U64), ("ifi_noproto", U64),
                ("ifi_recvtiming", U32), ("ifi_xmittiming", U32),
                ("ifi_lastchange", I32 * 2)]  # struct timeval32


class IfMsgHdr2(ctypes.Structure):  # struct if_msghdr2, <net/if.h>
    _fields_ = [("ifm_msglen", ctypes.c_ushort), ("ifm_version", U8), ("ifm_type", U8),
                ("ifm_addrs", ctypes.c_int), ("ifm_flags", ctypes.c_int), ("ifm_index", ctypes.c_ushort),
                ("ifm_snd_len", ctypes.c_int), ("ifm_snd_maxlen", ctypes.c_int),
                ("ifm_snd_drops", ctypes.c_int), ("ifm_timer", ctypes.c_int), ("ifm_data", IfData64)]


class ProcTaskInfo(ctypes.Structure):  # struct proc_taskinfo, <sys/proc_info.h>
    _fields_ = [("pti_virtual_size", U64), ("pti_resident_size", U64),
                ("pti_total_user", U64), ("pti_total_system", U64),
                ("pti_threads_user", U64), ("pti_threads_system", U64),
                ("pti_policy", I32), ("pti_faults", I32), ("pti_pageins", I32), ("pti_cow_faults", I32),
                ("pti_messages_sent", I32), ("pti_messages_received", I32),
                ("pti_syscalls_mach", I32), ("pti_syscalls_unix", I32), ("pti_csw", I32),
                ("pti_threadnum", I32), ("pti_numrunning", I32), ("pti_priority", I32)]


class Timeval(ctypes.Structure):  # struct timeval, <sys/_types/_timeval.h>
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", I32)]


class StatFs(ctypes.Structure):  # struct statfs with 64-bit inode numbers, <sys/mount.h>
    _fields_ = [("f_bsize", U32), ("f_iosize", I32), ("f_blocks", U64), ("f_bfree", U64), ("f_bavail", U64),
                ("f_files", U64), ("f_ffree", U64), ("f_fsid", I32 * 2), ("f_owner", U32), ("f_type", U32),
                ("f_flags", U32), ("f_fssubtype", U32), ("f_fstypename", ctypes.c_char * 16),
                ("f_mntonname", ctypes.c_char * 1024), ("f_mntfromname", ctypes.c_char * 1024),
                ("f_flags_ext", U32), ("f_reserved", U32 * 7)]


MNT_RDONLY, MNT_LOCAL, MNT_DONTBROWSE = 0x1, 0x1000, 0x100000  # <sys/mount.h>
MNT_NOWAIT = 2  # getfsstat: what each file system last said, without asking (a network one could hang)


def mac_sysctl(name, buf):
    """Fill the ctypes object buf with the sysctl value called name, and return it."""
    size = ctypes.c_size_t(ctypes.sizeof(buf))
    if _libc.sysctlbyname(name.encode(), ctypes.byref(buf), ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), f"sysctl {name} failed")
    return buf


def mac_read_cpu_times():
    """Like read_cpu_times: [(idle, total, user, system, I/O wait, steal)] for all cores, then each.
    macOS doesn't count I/O wait or steal: they stay 0."""
    ncpu, count = ctypes.c_uint(), ctypes.c_uint()
    ticks = ctypes.POINTER(ctypes.c_uint)()
    if _libc.host_processor_info(_HOST, PROCESSOR_CPU_LOAD_INFO, ctypes.byref(ncpu),
                                 ctypes.byref(ticks), ctypes.byref(count)):
        raise OSError("host_processor_info failed")
    try:
        cores = []
        for i in range(ncpu.value):
            user, system, idle, nice = ticks[i * CPU_STATE_MAX:(i + 1) * CPU_STATE_MAX]
            cores.append((idle, user + system + idle + nice, user + nice, system, 0, 0))
    finally:
        # the kernel maps a new array into our memory on every call: hand it back
        _libc.vm_deallocate(_TASK, ctypes.cast(ticks, ctypes.c_void_p).value,
                            count.value * ctypes.sizeof(ctypes.c_int))
    return [tuple(map(sum, zip(*cores)))] + cores


# --- CoreFoundation and IOKit: the I/O Registry tells what the kernel's other calls don't, such as each
# disk's traffic, the GPU's use, the battery and which cores are which
CF_UTF8 = 0x08000100  # kCFStringEncodingUTF8
CF_SINT64, CF_FLOAT64 = 4, 6  # kCFNumberSInt64Type, kCFNumberFloat64Type
IO_SEARCH_CHILDREN, IO_SEARCH_PARENTS = 1, 3  # kIORegistryIterateRecursively, and | kIORegistryIterateParents


def cf_string(text):
    """A new CFString, which the caller releases."""
    return _cf.CFStringCreateWithCString(None, text.encode(), CF_UTF8)


def cf_to_py(ref):
    """A CoreFoundation value as str, int, float, bool, bytes, list or dict; None for other kinds."""
    if not ref:
        return None
    kind = _cf.CFGetTypeID(ref)
    if kind == _CF_TYPES["string"]:
        size = _cf.CFStringGetMaximumSizeForEncoding(_cf.CFStringGetLength(ref), CF_UTF8) + 1
        buf = ctypes.create_string_buffer(size)
        return buf.value.decode(errors="replace") if _cf.CFStringGetCString(ref, buf, size, CF_UTF8) else ""
    if kind == _CF_TYPES["number"]:
        floating = _cf.CFNumberIsFloatType(ref)
        value = ctypes.c_double() if floating else ctypes.c_int64()
        _cf.CFNumberGetValue(ref, CF_FLOAT64 if floating else CF_SINT64, ctypes.byref(value))
        return value.value
    if kind == _CF_TYPES["boolean"]:
        return bool(_cf.CFBooleanGetValue(ref))
    if kind == _CF_TYPES["data"]:
        return ctypes.string_at(_cf.CFDataGetBytePtr(ref), _cf.CFDataGetLength(ref))
    if kind == _CF_TYPES["array"]:
        return [cf_to_py(_cf.CFArrayGetValueAtIndex(ref, i)) for i in range(_cf.CFArrayGetCount(ref))]
    if kind == _CF_TYPES["dictionary"]:
        n = _cf.CFDictionaryGetCount(ref)
        keys, values = (ctypes.c_void_p * n)(), (ctypes.c_void_p * n)()
        _cf.CFDictionaryGetKeysAndValues(ref, keys, values)
        return {cf_to_py(k): cf_to_py(v) for k, v in zip(keys, values)}
    return None


def io_property(entry, key, search=0):
    """One property of an I/O Registry entry, as Python; with search, the first found in the entry or its
    children (IO_SEARCH_CHILDREN) or parents (IO_SEARCH_PARENTS)."""
    name = cf_string(key)
    try:
        ref = (_iokit.IORegistryEntrySearchCFProperty(entry, b"IOService", name, None, search) if search
               else _iokit.IORegistryEntryCreateCFProperty(entry, name, None, 0))
    finally:
        _cf.CFRelease(name)
    if not ref:
        return None
    try:
        return cf_to_py(ref)
    finally:
        _cf.CFRelease(ref)


def io_properties(entry):
    """All of an I/O Registry entry's properties, as a dict."""
    props = ctypes.c_void_p()
    if _iokit.IORegistryEntryCreateCFProperties(entry, ctypes.byref(props), None, 0) or not props.value:
        return {}
    try:
        return cf_to_py(props.value) or {}
    finally:
        _cf.CFRelease(props.value)


def io_each(iterator, read):
    """read(entry) for each entry an I/O Kit iterator gives, releasing them and the iterator."""
    out = []
    try:
        while True:
            entry = _iokit.IOIteratorNext(iterator)
            if not entry:
                return out
            try:
                out.append(read(entry))
            finally:
                _iokit.IOObjectRelease(entry)
    finally:
        _iokit.IOObjectRelease(iterator)


def io_services(class_name, read):
    """read(service) for each I/O Registry service of a class, such as "IOBlockStorageDriver"."""
    iterator = ctypes.c_uint()
    # IOServiceGetMatchingServices consumes the matching dictionary, so it isn't released here
    if _iokit.IOServiceGetMatchingServices(0, _iokit.IOServiceMatching(class_name.encode()),
                                           ctypes.byref(iterator)):
        return []
    return io_each(iterator.value, read)


def mac_read_core_kinds():
    """"P" or "E" for each core, as read_core_kinds: the device tree has a node for each (cpu0, cpu1…)
    saying its cluster's type. None on Intel Macs, which have one kind."""
    cpus = _iokit.IORegistryEntryFromPath(0, b"IODeviceTree:/cpus")
    if not cpus:
        return None
    try:
        iterator = ctypes.c_uint()
        if _iokit.IORegistryEntryGetChildIterator(cpus, b"IODeviceTree", ctypes.byref(iterator)):
            return None
        found = io_each(iterator.value, lambda c: (io_property(c, "logical-cpu-id"), io_property(c, "cluster-type")))
    finally:
        _iokit.IOObjectRelease(cpus)
    kinds = {n: kind[:1].decode() for n, kind in found if isinstance(n, int) and isinstance(kind, bytes)}
    if len(set(kinds.values())) < 2 or not set(kinds.values()) <= {"P", "E"}:
        return None
    return [kinds.get(i) for i in range(max(kinds) + 1)]


def mac_read_smt():
    return mac_sysctl("hw.logicalcpu", ctypes.c_int()).value > mac_sysctl("hw.physicalcpu", ctypes.c_int()).value


def mac_read_task_counts():
    """(processes, threads), as top's header counts them: from the kernel's default processor set."""
    load = (ctypes.c_int * 4)()  # struct processor_set_load_info: tasks, threads, load, mach factor
    count = ctypes.c_uint(4)
    if _libc.processor_set_statistics(_PSET, PROCESSOR_SET_LOAD_INFO, load, ctypes.byref(count)):
        return None, None
    return load[0], load[1]


def mac_vm_statistics():
    vm = VMStatistics64()
    count = ctypes.c_uint(ctypes.sizeof(vm) // ctypes.sizeof(ctypes.c_int))  # HOST_VM_INFO64_COUNT
    if _libc.host_statistics64(_HOST, HOST_VM_INFO64, ctypes.byref(vm), ctypes.byref(count)):
        raise OSError("host_statistics64 failed")
    return vm


def mac_read_meminfo():
    """Memory and swap in bytes, under the /proc/meminfo names that the Sampler uses, and the parts of
    Activity Monitor's "Memory Used" (App, Wired, Compressed) and its "Cached files"."""
    vm = mac_vm_statistics()
    total = mac_sysctl("hw.memsize", ctypes.c_uint64()).value
    app = max(vm.internal_page_count - vm.purgeable_count, 0) * _VM_PAGE  # anonymous memory, less purgeable
    wired, compressed = vm.wire_count * _VM_PAGE, vm.compressor_page_count * _VM_PAGE
    used = app + wired + compressed
    swap = mac_sysctl("vm.swapusage", XswUsage())
    return {"MemTotal": total, "MemAvailable": max(total - used, 0),
            "SwapTotal": swap.xsu_total, "SwapFree": swap.xsu_avail,
            "App": app, "Wired": wired, "Compressed": compressed,
            "Cached files": min((vm.external_page_count + vm.purgeable_count) * _VM_PAGE, max(total - used, 0))}


MAC_PRESSURE = {1: "Normal", 2: "Warning", 4: "Critical"}  # kern.memorystatus_vm_pressure_level


def mac_read_memory_pressure():
    level = mac_sysctl("kern.memorystatus_vm_pressure_level", ctypes.c_int()).value
    return (MAC_PRESSURE.get(level, str(level)),
            "macOS's own reading: Normal; Warning when it asks apps to give memory back; Critical when "
            "memory is running out")


def mac_read_swap_bytes():
    """Like read_swap_bytes: the compressor's pages read back from swap and written out to it."""
    vm = mac_vm_statistics()
    return vm.swapins * _VM_PAGE, vm.swapouts * _VM_PAGE


_mac_disks = {}  # BSD name -> (model, note, counted): asked once each


def mac_read_disk_io():
    """Like read_disk_io, from each disk driver's statistics. Disk images are left out: what they read
    comes from a real disk, which counts it already. macOS keeps no busy time to compare, so that's None."""
    def read(driver):
        name = io_property(driver, "BSD Name", IO_SEARCH_CHILDREN)
        if name and name not in _mac_disks:
            chars = io_property(driver, "Device Characteristics", IO_SEARCH_PARENTS) or {}
            proto = io_property(driver, "Protocol Characteristics", IO_SEARCH_PARENTS) or {}
            where = proto.get("Physical Interconnect Location") or ""  # Internal, External, or File
            _mac_disks[name] = ((chars.get("Product Name") or name).strip(),
                                f"{name} · {where.lower()}" if where else name,
                                proto.get("Physical Interconnect") != "Virtual Interface" and where != "File")
        return name, io_property(driver, "Statistics")
    out = {}
    for name, stats in io_services("IOBlockStorageDriver", read):
        if name and isinstance(stats, dict) and _mac_disks[name][2]:
            out[name] = (stats.get("Bytes (Read)", 0), stats.get("Bytes (Write)", 0), None)
    return out


def mac_disk_label(name):
    return _mac_disks.get(name, (name, name))[:2]


def mac_read_volumes():
    """Like read_volumes: the volumes Finder shows. "/" stands for the startup disk, whose volumes share
    their space, so what's used is all of it but what's free."""
    count = _getfsstat(None, 0, MNT_NOWAIT)
    found = (StatFs * (max(count, 0) + 4))()  # room for any mounted meanwhile
    count = _getfsstat(found, ctypes.sizeof(found), MNT_NOWAIT)
    names = {}
    try:  # "/" is "Macintosh HD", or as its owner renamed it: /Volumes has a link to it by that name
        for entry in os.scandir("/Volumes"):
            if entry.is_symlink() and os.path.realpath(entry.path) == "/":
                names["/"] = entry.name
    except OSError:
        pass
    out = []
    for listed in found[:max(count, 0)]:
        mount = listed.f_mntonname.decode(errors="replace")
        flags = listed.f_flags
        # local and shown in Finder; read-only ones but the system's are disk images, full by design
        if not flags & MNT_LOCAL or flags & MNT_DONTBROWSE or (flags & MNT_RDONLY and mount != "/"):
            continue
        st = StatFs()
        if _statfs(mount.encode(), ctypes.byref(st)) or not st.f_blocks:  # fresh numbers, local only
            continue
        total, free = st.f_blocks * st.f_bsize, st.f_bavail * st.f_bsize
        kind = st.f_fstypename.decode(errors="replace")
        out.append((mount, names.get(mount) or os.path.basename(mount) or mount, FS_NAMES.get(kind, kind),
                    total, total - free, free))
    return sorted(out, key=lambda v: (v[0] != "/", v[0]))


def mac_read_gpus():
    """Like read_gpus, from each GPU driver's performance statistics. Apple silicon's GPU shares the
    memory with the processor: what it uses is part of the Memory card's."""
    def read(accelerator):
        stats = io_property(accelerator, "PerformanceStatistics") or {}
        busy = stats.get("Device Utilization %", stats.get("GPU Activity(%)"))
        if busy is None:
            return None
        name = io_property(accelerator, "model", IO_SEARCH_PARENTS)  # on the GPU itself, or its PCI card
        name = (name.decode(errors="replace") if isinstance(name, bytes) else name or "GPU").strip("\0 ")
        gpu = {"name": name, "busy": busy, "cores": io_property(accelerator, "gpu-core-count")}
        if "vramUsedBytes" in stats:  # a graphics card with its own memory
            gpu["memory"] = stats["vramUsedBytes"]
            gpu["memory_total"] = stats["vramUsedBytes"] + stats.get("vramFreeBytes", 0) or None
        elif "In use system memory" in stats:
            gpu["memory"], gpu["shared"] = stats["In use system memory"], True
        return gpu
    return [gpu for gpu in io_services("IOAccelerator", read) if gpu]


_if_names = {}  # interface index -> name


def mac_net_kind(name, flags):
    """What a macOS network interface is, by its name: en0, en1… are the Wi-Fi and Ethernet ports (and
    Thunderbolt and USB adapters); utun, ipsec and ppp ones are VPNs; the rest are the system's own links,
    such as AirDrop's (awdl0), bridges and virtual machines'."""
    if flags & IFF_LOOPBACK:
        return "loopback"
    if re.fullmatch(r"en\d+", name):
        return "wifi" if name == _mac_wifi_port[0] else "ethernet"
    if name.startswith(("utun", "ipsec", "ppp", "tun", "wg", "zt")):
        return "vpn"
    return "virtual"


_mac_wifi_port = [None]  # the Wi-Fi port's interface, such as "en1", once known


def mac_read_interfaces():
    """Each network interface's bytes received and sent since Pulse started counting, and what it is:
    {iface: (in, out, kind)}."""
    mib = (ctypes.c_int * 6)(CTL_NET, PF_ROUTE, 0, 0, NET_RT_IFLIST2, 0)
    size = ctypes.c_size_t()
    if _libc.sysctl(mib, 6, None, ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), "sysctl NET_RT_IFLIST2 failed")
    buf = ctypes.create_string_buffer(size.value + 4096)  # room for an interface added meanwhile
    size.value = len(buf)
    if _libc.sysctl(mib, 6, buf, ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), "sysctl NET_RT_IFLIST2 failed")
    # one RTM_IFINFO2 message per interface, carrying 64-bit counters, each followed by its addresses.
    # macOS rounds these counters down to whole KB for apps like Pulse (only netstat & co. see exact ones).
    out, off = {}, 0
    seen = set()
    while off < size.value:
        msglen, _version, kind = struct.unpack_from("HBB", buf, off)
        if msglen == 0:
            break
        if kind == RTM_IFINFO2:
            ifm = IfMsgHdr2.from_buffer(buf, off)
            index = ifm.ifm_index
            seen.add(index)
            name = _if_names.get(index)
            if name is None:
                try:
                    name = _if_names[index] = socket.if_indextoname(index)
                except OSError:  # gone already
                    name = f"if{index}"
            out[name] = (_net_total(index, 0, ifm.ifm_data.ifi_ibytes),
                         _net_total(index, 1, ifm.ifm_data.ifi_obytes), mac_net_kind(name, ifm.ifm_flags))
            _mac_link_bps[name] = ifm.ifm_data.ifi_baudrate
        off += msglen
    for key in [k for k in _net_counters if k[0] not in seen]:  # interfaces that went away
        del _net_counters[key]
    for index in [i for i in _if_names if i not in seen]:  # and their names: an index can come back
        del _if_names[index]
    return out


# (interface index, 0 = received / 1 = sent) -> [last counter from the kernel, running total]
_net_counters = {}
_mac_link_bps = {}  # interface -> its link's speed in bits/s, as the driver says


def _net_total(index, direction, counter):
    """The interface's byte count, carried on past the kernel counter wrapping around.

    Some apps (e.g. Homebrew's Python) get only the low 32 bits of each counter, so it wraps every 4 GiB.
    Only the change between two readings matters to Pulse, so the total starts from the first counter.
    """
    entry = _net_counters.get((index, direction))
    if entry is None:
        _net_counters[(index, direction)] = [counter, counter]
        return counter
    last, total = entry
    if counter >= last:
        total += counter - last
    elif last - counter > 1 << 31:  # wrapped past 2**32 (a reset back to 0 drops far less)
        total += counter + (1 << 32) - last
    else:  # counter was reset: start counting again from 0
        total += counter
    entry[:] = [counter, total]
    return total


def mac_read_link_speeds(interfaces):
    """Like read_link_speeds, from what the interfaces' drivers told the last mac_read_interfaces."""
    return {name: _mac_link_bps[name] // 1_000_000 for name, (_, _, kind) in interfaces.items()
            if kind == "ethernet" and _mac_link_bps.get(name, 0) >= 1_000_000}


def mac_read_gateway():
    """Like read_gateway, from `route get default`."""
    text = _run("/sbin/route", "-n", "get", "default", timeout=3)
    gateway, iface = re.search(r"gateway:\s*(\d+\.\d+\.\d+\.\d+)", text), re.search(r"interface:\s*(\S+)", text)
    return (gateway.group(1), iface and iface.group(1)) if gateway else None


def mac_port_names():
    """What System Settings calls each network port: {"en0": "Ethernet", "en1": "Wi-Fi", …}."""
    names, port = {}, None
    for line in _run("/usr/sbin/networksetup", "-listallhardwareports", timeout=10).splitlines():
        key, _, value = line.partition(":")
        if key == "Hardware Port":
            port = value.strip()
        elif key == "Device" and port:
            names[value.strip()] = port
            if port in ("Wi-Fi", "AirPort"):
                _mac_wifi_port[0] = value.strip()
    return names


_objc_calls = {}  # (return type, argument types) -> objc_msgSend as a function of those


def objc_send(restype, target, selector, *args, argtypes=()):
    """Call target's Objective-C method selector, which returns restype."""
    key = (restype, tuple(argtypes))
    if key not in _objc_calls:
        _objc_calls[key] = ctypes.CFUNCTYPE(restype, ctypes.c_void_p, ctypes.c_void_p, *argtypes)(
            ("objc_msgSend", _objc))
    return _objc_calls[key](target, _objc.sel_registerName(selector), *args)


def mac_read_wifi():
    """Like read_wifi, from CoreWLAN, which needs no Location permission for the signal (only for the
    network's name, which Pulse doesn't show)."""
    if not _objc_calls.get("wlan"):
        ctypes.CDLL("/System/Library/Frameworks/CoreWLAN.framework/CoreWLAN")
        _objc_calls["wlan"] = True
    pool = _objc.objc_autoreleasePoolPush()  # this thread's: what the calls below hand back is freed here
    try:
        client = objc_send(ctypes.c_void_p, _objc.objc_getClass(b"CWWiFiClient"), b"sharedWiFiClient")
        iface = client and objc_send(ctypes.c_void_p, client, b"interface")
        signal = iface and objc_send(ctypes.c_long, iface, b"rssiValue")
        if not signal:  # no Wi-Fi, or not connected
            return None
        name = objc_send(ctypes.c_void_p, iface, b"interfaceName")
        name = name and objc_send(ctypes.c_char_p, name, b"UTF8String").decode()
        if name:
            _mac_wifi_port[0] = name
        return {"iface": name, "signal": signal, "noise": objc_send(ctypes.c_long, iface, b"noiseMeasurement") or None,
                "rate": objc_send(ctypes.c_double, iface, b"transmitRate") or None}
    finally:
        _objc.objc_autoreleasePoolPop(pool)


class SMCVersion(ctypes.Structure):  # the AppleSMC user client's structs, as smcFanControl and Stats copy them
    _fields_ = [("major", U8), ("minor", U8), ("build", U8), ("reserved", U8), ("release", ctypes.c_uint16)]


class SMCPLimit(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint16), ("length", ctypes.c_uint16), ("cpu", U32), ("gpu", U32), ("mem", U32)]


class SMCKeyInfo(ctypes.Structure):
    _fields_ = [("dataSize", U32), ("dataType", U32), ("dataAttributes", U8)]


class SMCKeyData(ctypes.Structure):
    _fields_ = [("key", U32), ("vers", SMCVersion), ("pLimitData", SMCPLimit), ("keyInfo", SMCKeyInfo),
                ("result", U8), ("status", U8), ("data8", U8), ("data32", U32), ("bytes", U8 * 32)]


SMC_CALL, SMC_READ, SMC_KEY_INFO = 2, 5, 9  # the user client's method, and its commands (in data8)
_smc = []  # the connection to the SMC once opened, or None where it can't be
_smc_keys = {}  # key -> (size, type), or None where the SMC hasn't the key


def smc_read(key):
    """One of the System Management Controller's readings, such as "F0Ac" (fan 0's speed), as a number;
    None where this Mac hasn't it. Anyone may read them."""
    if not _smc:
        service = _iokit.IOServiceGetMatchingService(0, _iokit.IOServiceMatching(b"AppleSMC"))
        conn = ctypes.c_uint()
        opened = service and not _iokit.IOServiceOpen(service, _TASK, 0, ctypes.byref(conn))
        if service:
            _iokit.IOObjectRelease(service)
        _smc.append(conn.value if opened else None)
    if not _smc[0]:
        return None

    def call(command, size=0):
        sent, got = SMCKeyData(key=struct.unpack(">I", key.encode())[0], data8=command), SMCKeyData()
        sent.keyInfo.dataSize = size
        length = ctypes.c_size_t(ctypes.sizeof(got))
        if _iokit.IOConnectCallStructMethod(_smc[0], SMC_CALL, ctypes.byref(sent), ctypes.sizeof(sent),
                                            ctypes.byref(got), ctypes.byref(length)) or got.result:
            return None
        return got
    if key not in _smc_keys:
        info = call(SMC_KEY_INFO)
        _smc_keys[key] = info and (info.keyInfo.dataSize, struct.pack(">I", info.keyInfo.dataType).decode("latin-1"))
    if not _smc_keys[key]:
        return None
    size, kind = _smc_keys[key]
    got = call(SMC_READ, size)
    if not got:
        return None
    data = bytes(got.bytes[:size])
    if kind == "flt " and size == 4:
        return struct.unpack("<f", data)[0]  # Apple silicon's: a float, in the chip's byte order
    if kind == "fpe2" and size == 2:
        return struct.unpack(">H", data)[0] / 4  # Intel Macs' fan speeds
    if kind == "sp78" and size == 2:
        return struct.unpack(">h", data)[0] / 256  # Intel Macs' temperatures
    if kind in ("ui8 ", "ui16", "ui32"):
        return int.from_bytes(data, "big")
    return None


_hid = []  # the HID event system client, made once


def mac_hid_temperatures():
    """Apple silicon's temperature sensors: {name: °C}, such as "PMU tdie3" (the chip) or "NAND CH0 temp"
    (the SSD). They are HID services giving temperature events; reading them takes some 50 ms."""
    if not _hid:
        client = _iokit.IOHIDEventSystemClientCreate(None)
        if client:
            matching = _cf.CFDictionaryCreateMutable(None, 0, *_CF_DICT_CALLBACKS)
            for name, number in (("PrimaryUsagePage", 0xff00), ("PrimaryUsage", 5)):  # Apple's: temperature
                key, value = cf_string(name), _cf.CFNumberCreate(None, CF_SINT64, ctypes.byref(ctypes.c_int64(number)))
                _cf.CFDictionarySetValue(matching, key, value)
                _cf.CFRelease(key)
                _cf.CFRelease(value)
            _iokit.IOHIDEventSystemClientSetMatching(client, matching)
            _cf.CFRelease(matching)
        _hid.append(client)
    if not _hid[0]:
        return {}
    temps = {}
    services = _iokit.IOHIDEventSystemClientCopyServices(_hid[0])
    if not services:
        return temps
    product = cf_string("Product")
    try:
        for i in range(_cf.CFArrayGetCount(services)):
            service = _cf.CFArrayGetValueAtIndex(services, i)
            name_ref = _iokit.IOHIDServiceClientCopyProperty(service, product)
            name = cf_to_py(name_ref)
            if name_ref:
                _cf.CFRelease(name_ref)
            event = _iokit.IOHIDServiceClientCopyEvent(service, 15, 0, 0)  # kIOHIDEventTypeTemperature
            if event:
                value = _iokit.IOHIDEventGetFloatValue(event, 15 << 16)  # its temperature level field
                _cf.CFRelease(event)
                if isinstance(name, str) and 0 < value < 130:
                    temps[name] = value
    finally:
        _cf.CFRelease(product)
        _cf.CFRelease(services)
    return temps


THERMAL_STATES = ("Nominal", "Fair", "Serious", "Critical")  # NSProcessInfoThermalState


def mac_thermal_state():
    """macOS's own measure of how hot the Mac runs: from Serious it slows the processor down to cool it."""
    if not _objc_calls.get("foundation"):
        ctypes.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")
        _objc_calls["foundation"] = True
    pool = _objc.objc_autoreleasePoolPush()
    try:
        info = objc_send(ctypes.c_void_p, _objc.objc_getClass(b"NSProcessInfo"), b"processInfo")
        state = objc_send(ctypes.c_long, info, b"thermalState") if info else -1
    finally:
        _objc.objc_autoreleasePoolPop(pool)
    return THERMAL_STATES[state] if 0 <= state < len(THERMAL_STATES) else None


# Apple silicon's sensors by name, for read_sensors' titles: its chip's dies, the GPU's, the SSD's, the battery's
MAC_SENSOR_GROUPS = (("Processor", ("tdie", "ACC MTR", "SOC MTR")), ("Graphics", ("GPU MTR",)),
                     ("SSD", ("NAND",)), ("Battery", ("battery", "Battery")))
# Intel Macs': the SMC's keys for the same
MAC_SMC_TEMPS = (("Processor", ("TC0P", "TC0D", "TC0E", "TC0F")), ("Graphics", ("TG0P", "TG0D")),
                 ("Battery", ("TB0T",)))


def mac_read_sensors():
    """Like read_sensors: the temperature sensors (Apple silicon's, or the SMC's on Intel), the fans, the
    whole Mac's power draw, and macOS's thermal state."""
    out = {"temps": [], "fans": [], "power": [], "cpu": None, "thermal": mac_thermal_state()}
    sensors = mac_hid_temperatures()
    for title, marks in MAC_SENSOR_GROUPS:
        values = [t for name, t in sensors.items() if any(mark in name for mark in marks)]
        if values:
            note = f"the hottest of {len(values)} sensors" if len(values) > 1 else ""
            out["temps"].append((title, max(values), note))
    if not out["temps"]:
        for title, keys in MAC_SMC_TEMPS:
            values = [t for t in map(smc_read, keys) if t and 0 < t < 130]
            if values:
                out["temps"].append((title, max(values), ""))
    out["cpu"] = next((t for title, t, _ in out["temps"] if title == "Processor"), None)
    fans = int(smc_read("FNum") or 0)
    for i in range(fans):
        rpm = smc_read(f"F{i}Ac")
        if rpm is not None:
            out["fans"].append((f"Fan {i + 1}" if fans > 1 else "Fan", round(rpm), smc_read(f"F{i}Mn"),
                                smc_read(f"F{i}Mx")))
    watts = smc_read("PSTR")  # the whole system's power, as the SMC measures it
    if watts and 0 < watts < 1000:
        out["power"].append(("Power", watts, "What the whole Mac draws now, from the wall or the battery"))
    return out


def mac_battery_from(props):
    """read_battery's dict from AppleSmartBattery's properties."""
    def signed(value):  # the registry keeps a negative current as its 64-bit two's complement
        return value - (1 << 64) if isinstance(value, int) and value >= 1 << 63 else value
    current, maximum = props.get("CurrentCapacity"), props.get("MaxCapacity")
    if current is None or not maximum:
        return None
    # percents on Apple silicon (out of 100), mAh on Intel Macs
    percent = round(100 * current / maximum)
    plugged = props.get("ExternalConnected")
    status = ("Charging" if props.get("IsCharging") else "Full" if props.get("FullyCharged")
              else "Not charging" if plugged else "Discharging")
    bat = {"percent": percent, "status": status}
    minutes = props.get("AvgTimeToFull" if status == "Charging" else "AvgTimeToEmpty")
    if status in ("Charging", "Discharging") and minutes and minutes < 65535:  # 65535: still working it out
        bat["time_left"] = minutes * 60
    design = props.get("DesignCapacity")
    full = props.get("AppleRawMaxCapacity") or props.get("NominalChargeCapacity")
    if design and full:
        bat["health"] = 100 * full / design
    bat["cycles"] = props.get("CycleCount")
    volts, amps = props.get("Voltage"), signed(props.get("InstantAmperage", props.get("Amperage")))
    if volts and amps:
        bat["watts"] = abs(volts * amps) / 1e6  # mV × mA
    if props.get("Temperature"):
        bat["temp"] = props["Temperature"] / 100
    return bat


def mac_read_battery():
    batteries = io_services("AppleSmartBattery", io_properties)
    return mac_battery_from(batteries[0]) if batteries else None


def mac_read_uptime():
    boot = mac_sysctl("kern.boottime", Timeval())
    return format_uptime(int(time.time() - boot.tv_sec - boot.tv_usec / 1e6))


def mac_read_os_name():
    version = platform.mac_ver()[0]
    return f"macOS {version}" if version else "macOS"


def mac_read_cpu_model():
    try:
        return mac_sysctl("machdep.cpu.brand_string", ctypes.create_string_buffer(256)).value.decode()
    except OSError:
        return "CPU"


class RUsageInfoV2(ctypes.Structure):  # struct rusage_info_v2, <sys/resource.h>
    _fields_ = [("ri_uuid", U8 * 16)] + [(name, U64) for name in (
        "ri_user_time", "ri_system_time", "ri_pkg_idle_wkups", "ri_interrupt_wkups", "ri_pageins",
        "ri_wired_size", "ri_resident_size", "ri_phys_footprint", "ri_proc_start_abstime", "ri_proc_exit_abstime",
        "ri_child_user_time", "ri_child_system_time", "ri_child_pkg_idle_wkups", "ri_child_interrupt_wkups",
        "ri_child_pageins", "ri_child_elapsed_abstime", "ri_diskio_bytesread", "ri_diskio_byteswritten")]


RUSAGE_INFO_V2 = 2
_mac_names = {}  # pid -> (proc_name's name, the full one)


def _mac_full_name(pid, short):
    """A process's name in full: proc_name cuts it at 32 bytes ("Google Chrome Helper (Aperitif "), but its
    executable's file is named in full."""
    cached = _mac_names.get(pid)
    if cached and cached[0] == short:
        return cached[1]
    full = short
    if len(short.encode()) >= 31:
        path = ctypes.create_string_buffer(4096)  # PROC_PIDPATHINFO_MAXSIZE
        if _libc.proc_pidpath(pid, path, ctypes.sizeof(path)) > 0:
            base = os.path.basename(path.value.decode(errors="replace"))
            full = base if base.startswith(short.rstrip()) else short
    _mac_names[pid] = (short, full)
    return full


def mac_read_processes(io=False):
    """Like read_processes. The memory is the footprint, as Activity Monitor's Memory column shows it,
    and the disk counts come along always. Other users' processes, such as root's daemons, are left out:
    macOS lets only root read them."""
    n = _libc.proc_listallpids(None, 0)
    pids = (ctypes.c_int * (n + 100))()  # room for processes started meanwhile
    n = _libc.proc_listallpids(pids, ctypes.sizeof(pids))
    info, size = ProcTaskInfo(), ctypes.sizeof(ProcTaskInfo)
    usage = RUsageInfoV2()
    name = ctypes.create_string_buffer(64)
    procs = {}
    for pid in pids[:max(n, 0)]:
        if _libc.proc_pidinfo(pid, PROC_PIDTASKINFO, 0, ctypes.byref(info), size) != size:
            continue
        if _libc.proc_name(pid, name, ctypes.sizeof(name)) <= 0:
            continue
        # CPU times come in the hardware timebase's ticks: to nanoseconds, then to Linux-style clock ticks
        ns = (info.pti_total_user + info.pti_total_system) * 1_000_000_000 // _TB_HZ
        memory, read, written = info.pti_resident_size, None, None
        if _libc.proc_pid_rusage(pid, RUSAGE_INFO_V2, ctypes.byref(usage)) == 0:
            memory, read, written = usage.ri_phys_footprint, usage.ri_diskio_bytesread, usage.ri_diskio_byteswritten
        procs[pid] = (_mac_full_name(pid, name.value.decode(errors="replace")), ns * CLK // 1_000_000_000,
                      memory, info.pti_threadnum, read, written)
    for pid in [p for p in _mac_names if p not in procs]:
        del _mac_names[pid]
    return procs


if IS_MAC:
    _libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    _UINT_P = ctypes.POINTER(ctypes.c_uint)
    _SIZE_P = ctypes.POINTER(ctypes.c_size_t)
    _libc.mach_host_self.restype = ctypes.c_uint
    _libc.host_processor_info.argtypes = [ctypes.c_uint, ctypes.c_int, _UINT_P,
                                          ctypes.POINTER(_UINT_P), _UINT_P]
    _libc.host_statistics64.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.c_void_p, _UINT_P]
    _libc.vm_deallocate.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_size_t]
    _libc.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p, _SIZE_P,
                             ctypes.c_void_p, ctypes.c_size_t]
    _libc.sysctlbyname.argtypes = [ctypes.c_char_p, ctypes.c_void_p, _SIZE_P, ctypes.c_void_p,
                                   ctypes.c_size_t]
    _libc.proc_listallpids.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _libc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p,
                                   ctypes.c_int]
    _libc.proc_name.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    _libc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    _libc.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    _HOST = _libc.mach_host_self()  # asked once: each call takes another reference on the port
    _TASK = ctypes.c_uint.in_dll(_libc, "mach_task_self_").value
    _VM_PAGE = ctypes.c_size_t.in_dll(_libc, "vm_kernel_page_size").value  # 16 KB on Apple Silicon
    # ticks per second of process CPU times: 24 MHz on Apple Silicon, 1 GHz (ns) on Intel. Not
    # mach_timebase_info, which says 1/1 under Rosetta although the times stay in 24 MHz ticks.
    _TB_HZ = mac_sysctl("hw.tbfrequency", ctypes.c_uint64()).value
    _libc.processor_set_default.argtypes = [ctypes.c_uint, _UINT_P]
    _libc.processor_set_statistics.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.c_void_p, _UINT_P]
    PROCESSOR_SET_LOAD_INFO = 4  # <mach/processor_info.h>
    _pset = ctypes.c_uint()
    _libc.processor_set_default(_HOST, ctypes.byref(_pset))  # its name port, which anyone may ask
    _PSET = _pset.value
    # Intel Macs need the 64-bit-inode versions, which the SDK picks by these names; Apple silicon has
    # only those, under the plain names
    _getfsstat = getattr(_libc, "getfsstat$INODE64", None) or _libc.getfsstat
    _getfsstat.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    _statfs = getattr(_libc, "statfs$INODE64", None) or _libc.statfs
    _statfs.argtypes = [ctypes.c_char_p, ctypes.c_void_p]

    _VP = ctypes.c_void_p
    _objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    _objc.objc_getClass.restype = _objc.sel_registerName.restype = _objc.objc_autoreleasePoolPush.restype = _VP
    _objc.objc_getClass.argtypes = _objc.sel_registerName.argtypes = [ctypes.c_char_p]
    _objc.objc_autoreleasePoolPop.argtypes = [_VP]
    _cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    _iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
    for fn, res, args in (
            ("CFRelease", None, [_VP]), ("CFGetTypeID", ctypes.c_ulong, [_VP]),
            ("CFStringCreateWithCString", _VP, [_VP, ctypes.c_char_p, ctypes.c_uint32]),
            ("CFStringGetLength", ctypes.c_long, [_VP]),
            ("CFStringGetMaximumSizeForEncoding", ctypes.c_long, [ctypes.c_long, ctypes.c_uint32]),
            ("CFStringGetCString", ctypes.c_bool, [_VP, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]),
            ("CFNumberIsFloatType", ctypes.c_bool, [_VP]),
            ("CFNumberGetValue", ctypes.c_bool, [_VP, ctypes.c_int, _VP]),
            ("CFBooleanGetValue", ctypes.c_bool, [_VP]),
            ("CFDataGetLength", ctypes.c_long, [_VP]), ("CFDataGetBytePtr", _VP, [_VP]),
            ("CFArrayGetCount", ctypes.c_long, [_VP]), ("CFArrayGetValueAtIndex", _VP, [_VP, ctypes.c_long]),
            ("CFDictionaryGetCount", ctypes.c_long, [_VP]),
            ("CFDictionaryGetKeysAndValues", None, [_VP, _VP, _VP]),
            ("CFNumberCreate", _VP, [_VP, ctypes.c_int, _VP]),
            ("CFDictionaryCreateMutable", _VP, [_VP, ctypes.c_long, _VP, _VP]),
            ("CFDictionarySetValue", None, [_VP, _VP, _VP])):
        getattr(_cf, fn).restype, getattr(_cf, fn).argtypes = res, args
    _CF_DICT_CALLBACKS = [ctypes.addressof(ctypes.c_char.in_dll(_cf, name)) for name in
                          ("kCFTypeDictionaryKeyCallBacks", "kCFTypeDictionaryValueCallBacks")]
    _CF_TYPES = {name: getattr(_cf, f"CF{name.capitalize()}GetTypeID")() for name in
                 ("string", "number", "boolean", "data", "array", "dictionary")}
    for fn, res, args in (
            ("IOServiceMatching", _VP, [ctypes.c_char_p]),
            ("IOServiceGetMatchingServices", ctypes.c_int, [ctypes.c_uint, _VP, _UINT_P]),
            ("IOServiceGetMatchingService", ctypes.c_uint, [ctypes.c_uint, _VP]),
            ("IOIteratorNext", ctypes.c_uint, [ctypes.c_uint]), ("IOObjectRelease", ctypes.c_int, [ctypes.c_uint]),
            ("IORegistryEntryFromPath", ctypes.c_uint, [ctypes.c_uint, ctypes.c_char_p]),
            ("IORegistryEntryGetChildIterator", ctypes.c_int, [ctypes.c_uint, ctypes.c_char_p, _UINT_P]),
            ("IORegistryEntryCreateCFProperty", _VP, [ctypes.c_uint, _VP, _VP, ctypes.c_uint32]),
            ("IORegistryEntryCreateCFProperties", ctypes.c_int,
             [ctypes.c_uint, ctypes.POINTER(_VP), _VP, ctypes.c_uint32]),
            ("IORegistryEntrySearchCFProperty", _VP, [ctypes.c_uint, ctypes.c_char_p, _VP, _VP, ctypes.c_uint32]),
            ("IOServiceOpen", ctypes.c_int, [ctypes.c_uint, ctypes.c_uint, ctypes.c_uint32, _UINT_P]),
            ("IOConnectCallStructMethod", ctypes.c_int,
             [ctypes.c_uint, ctypes.c_uint32, _VP, ctypes.c_size_t, _VP, ctypes.POINTER(ctypes.c_size_t)]),
            # the HID event system's, which Apple doesn't publish; Stats and macmon read the sensors this way
            ("IOHIDEventSystemClientCreate", _VP, [_VP]),
            ("IOHIDEventSystemClientSetMatching", ctypes.c_int, [_VP, _VP]),
            ("IOHIDEventSystemClientCopyServices", _VP, [_VP]),
            ("IOHIDServiceClientCopyProperty", _VP, [_VP, _VP]),
            ("IOHIDServiceClientCopyEvent", _VP, [_VP, ctypes.c_int64, ctypes.c_int32, ctypes.c_int64]),
            ("IOHIDEventGetFloatValue", ctypes.c_double, [_VP, ctypes.c_int32])):
        getattr(_iokit, fn).restype, getattr(_iokit, fn).argtypes = res, args

    read_cpu_times = mac_read_cpu_times
    read_cpu_clock = lambda: None  # noqa: E731 - only powermetrics, as root, can tell on a Mac
    read_core_kinds = mac_read_core_kinds
    read_smt = mac_read_smt
    read_task_counts = mac_read_task_counts
    read_meminfo = mac_read_meminfo
    read_memory_pressure = mac_read_memory_pressure
    read_swap_bytes = mac_read_swap_bytes
    read_disk_io = mac_read_disk_io
    disk_label = mac_disk_label
    read_volumes = mac_read_volumes
    read_interfaces = mac_read_interfaces
    read_link_speeds = mac_read_link_speeds
    read_gateway = mac_read_gateway
    read_wifi = mac_read_wifi
    read_gpus = mac_read_gpus
    read_sensors = mac_read_sensors
    read_battery = mac_read_battery
    read_uptime = mac_read_uptime
    read_os_name = mac_read_os_name
    read_cpu_model = mac_read_cpu_model
    read_processes = mac_read_processes
    if os.path.isdir(MAC_DATA_VOLUME):  # "/" is the small read-only system volume
        DISK_PATH = MAC_DATA_VOLUME
    DISK_UNIT = 1000  # as Finder and System Settings count disks (memory stays in 1024s, as Activity Monitor)


def human_bytes(n, per_sec=False, base=1024):
    units = ["B", "KB", "MB", "GB", "TB"]
    n = float(n)
    for u in units:
        digits = 0 if u in ("B", "KB") else 1
        if round(n, digits) < base or u == units[-1]:  # 1023.7 B is "1 KB", not "1024 B"
            return f"{n:.{digits}f} {u}" + ("/s" if per_sec else "")
        n /= base


# ---------------------------------------------------------------- system specs
# What the computer is made of, for the Specs page and `pulse.py --specs`. Read once, away from the
# window (system_profiler takes seconds), and without admin rights. Whatever can't be read is left
# out, and the page says "Not available" there.
NA = "Not available"
SYSFS, PROCFS = "/sys", "/proc"
UDEV_DMI = "/run/udev/data/+dmi:id"  # udev's copy of the firmware's memory tables, which anyone may read


def _read(path, default=None):
    """A small file's text, such as a /sys entry, stripped; or default if it can't be read."""
    try:
        with open(path, errors="replace") as f:
            return f.read().strip()
    except OSError:
        return default


def _run(*cmd, timeout=15, env=None):
    """What a command prints, or "" if it is missing, fails or takes too long."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout,
                              env=env).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _int(text):
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def _safe(what, read, default):
    """read(), or default if it fails: one part that can't be read mustn't cost the others."""
    try:
        return read()
    except Exception as e:  # each part comes from a different place, with its own surprises
        print(f"Pulse: couldn't read the {what}: {e!r}", file=sys.stderr)
        return default


def format_size(n, base=1000):
    """24 GB, 251 GB, 1.9 TB: whole numbers from 100 up, else one decimal unless it is .0"""
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    i = 0
    while n >= base and i < len(units) - 1:
        n /= base
        i += 1
    text = f"{n:.1f}"
    if n >= 100 or text.endswith(".0"):
        text = f"{n:.0f}"
    return f"{text} {units[i]}"


def format_duration(seconds):
    """1 h 20 min, or 45 min."""
    minutes = round(seconds / 60)
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"


def format_ghz(hz):
    return f"{hz / 1e9:.2f}".rstrip("0").rstrip(".") + " GHz"


def format_mbps(mbps):
    """272 Mb/s, 1 Gb/s, 2.5 Gb/s."""
    return f"{round(mbps / 1000, 1):g} Gb/s" if mbps >= 1000 else f"{round(mbps):g} Mb/s"


def format_res(size):
    return f"{size[0]} × {size[1]}"


def join_and(items):
    """"a", "a and b", "a, b and c"."""
    items = [str(i) for i in items]
    return ", ".join(items[:-1]) + " and " + items[-1] if len(items) > 1 else "".join(items)


# short names for makers that hardware tables spell out in full
SHORT_MAKERS = (("advanced micro devices", "AMD"), ("asustek", "ASUS"), ("hewlett", "HP"), ("micro-star", "MSI"),
                ("nvidia", "NVIDIA"), ("mediatek", "MediaTek"), ("qualcomm", "Qualcomm"), ("realtek", "Realtek"),
                ("intel", "Intel"), ("broadcom", "Broadcom"), ("samsung", "Samsung"), ("lenovo", "Lenovo"),
                ("dell", "Dell"), ("gigabyte", "Gigabyte"), ("apple", "Apple"), ("red hat", "Red Hat"),
                ("marvell", "Marvell"), ("aquantia", "Aquantia"), ("microsoft", "Microsoft"), ("acer", "Acer"),
                ("innotek", "VirtualBox"), ("vmware", "VMware"), ("sk hynix", "SK hynix"), ("hynix", "SK hynix"),
                ("micron", "Micron"), ("kingston", "Kingston"), ("toshiba", "Toshiba"),
                ("western digital", "Western Digital"))


def short_maker(name):
    """"Intel Corporation" -> "Intel", "ASUSTeK COMPUTER INC." -> "ASUS"."""
    if not name:
        return None
    low = name.lower()
    for key, short in SHORT_MAKERS:
        if low.startswith(key):
            return short
    short = re.sub(r"[,.]?\s+(inc|corp|corporation|co|ltd|llc|gmbh|limited|technologies|technology)\b\.?",
                   "", name, flags=re.I).strip(" ,.")
    return short.title() if short.isupper() and len(short) > 4 else short or name


def _maker(name):
    """A memory maker's name, or None for the placeholders and raw numbers firmware often has instead."""
    if not name or re.fullmatch(r"(?i)\s*(unknown|undefined|not specified|manufacturer\s*\d*|0x[0-9a-f]+|"
                                r"[0-9a-f]{4,})\s*", name):
        return None
    return short_maker(name.strip())


# ---- displays: their EDID, which Linux and macOS both pass on as the display sends it
# display makers by the three-letter code in their EDID
DISPLAY_MAKERS = {"ACI": "ASUS", "ACR": "Acer", "AOC": "AOC", "APP": "Apple", "AUO": "AU Optronics",
                  "AUS": "ASUS", "BNQ": "BenQ", "BOE": "BOE", "CMN": "Innolux", "CSO": "CSOT", "DEL": "Dell",
                  "ENC": "EIZO", "GBT": "Gigabyte", "GSM": "LG", "HKC": "HKC", "HPN": "HP", "HSD": "HannStar",
                  "HWP": "HP", "IVM": "iiyama", "IVO": "InfoVision", "LEN": "Lenovo", "LGD": "LG Display",
                  "MEI": "Panasonic", "MSI": "MSI", "NEC": "NEC", "PHL": "Philips", "SAM": "Samsung",
                  "SDC": "Samsung Display", "SHP": "Sharp", "SNY": "Sony", "TMA": "Tianma", "VSC": "ViewSonic",
                  "XMI": "Xiaomi"}


def edid_maker(code):
    """The maker named by an EDID's 16-bit maker code: three letters, five bits each."""
    letters = "".join(chr(64 + (code >> shift & 31)) for shift in (10, 5, 0))
    return DISPLAY_MAKERS.get(letters, letters)


def parse_edid(data):
    """Name, maker, native resolution, top refresh rate and size (mm) from a display's EDID."""
    if len(data) < 128 or data[:8] != b"\x00\xff\xff\xff\xff\xff\xff\x00":
        return {}
    d = {"maker": edid_maker(data[8] << 8 | data[9])}
    timings, text = [], None
    for off in range(54, 126, 18):  # four descriptors: timings, or text such as the display's name
        block = data[off:off + 18]
        if block[0] or block[1]:
            timings.append(_edid_timing(block))
        elif block[3] == 0xFC:
            d["name"] = _edid_text(block)
        elif block[3] == 0xFE and text is None:
            text = _edid_text(block)
    if not d.get("name") and text:  # laptop panels put their part number here instead
        d["name"] = text
    for start in range(128, len(data) - 127, 128):
        ext = data[start:start + 128]
        if ext[0] == 0x02 and 4 <= ext[2] < 128:  # CTA-861: more timings after its data blocks
            for off in range(ext[2], 110, 18):
                if not (ext[off] or ext[off + 1]):
                    break
                timings.append(_edid_timing(ext[off:off + 18]))
        elif ext[0] == 0x70:  # DisplayID: where fast monitors often list their highest refresh rates
            off, end = 5, min(5 + ext[2], 127)
            while off + 3 <= end and (ext[off] or ext[off + 2]):
                tag, size = ext[off], ext[off + 2]
                if tag in (0x03, 0x22):  # detailed timings, type I (10 kHz units) and type VII (1 kHz)
                    for t in range(off + 3, min(off + 3 + size, end) - 19, 20):
                        timings.append(_displayid_timing(ext[t:t + 20], 10_000 if tag == 0x03 else 1_000))
                off += 3 + size
    timings = [t for t in timings if t]
    if timings:
        d["native"] = timings[0][:2]  # the first timing is the display's preferred one
        d["max_hz"] = max(hz for w, h, hz in timings if (w, h) == d["native"])
    # the size: in mm in the preferred timing, else in cm in the header (0 for projectors)
    mm = (data[66] | (data[68] & 0xF0) << 4, data[67] | (data[68] & 0x0F) << 8) if data[54] or data[55] else (0, 0)
    if min(mm) < 50:  # some put the aspect ratio there instead
        mm = (data[21] * 10, data[22] * 10)
    if min(mm) >= 50:
        d["mm"] = mm
    return d


def _edid_timing(b):
    """(width, height, refresh rate) of an EDID detailed timing."""
    clock = (b[0] | b[1] << 8) * 10_000
    w, h = b[2] | (b[4] & 0xF0) << 4, b[5] | (b[7] & 0xF0) << 4
    total = (w + (b[3] | (b[4] & 0x0F) << 8)) * (h + (b[6] | (b[7] & 0x0F) << 8))
    return (w, h, clock / total) if w and h and clock else None


def _displayid_timing(b, unit):
    """(width, height, refresh rate) of a DisplayID detailed timing, whose numbers are stored minus one."""
    clock = ((b[0] | b[1] << 8 | b[2] << 16) + 1) * unit
    w, h = (b[4] | b[5] << 8) + 1, (b[12] | b[13] << 8) + 1
    return w, h, clock / ((w + (b[6] | b[7] << 8) + 1) * (h + (b[14] | b[15] << 8) + 1))


def _edid_text(b):
    return b[5:18].split(b"\n")[0].decode("cp437").strip() or None


# ---- Wi-Fi standards
WIFI_STANDARDS = ("a", "b", "g", "n", "ac", "ax", "be")  # 802.11 letters, oldest first
WIFI_GENERATIONS = (("be", "Wi-Fi 7"), ("ax", "Wi-Fi 6"), ("ac", "Wi-Fi 5"), ("n", "Wi-Fi 4"))


def wifi_generation(standards, bands):
    """"Wi-Fi 6E" for 802.11ax on the 6 GHz band, and so on."""
    for std, name in WIFI_GENERATIONS:
        if std in standards:
            return name + "E" if std == "ax" and "6" in bands else name
    return None


# ---------------------------------------------------------------- Linux specs
def _dmi(key):
    value = (_read(f"{SYSFS}/class/dmi/id/{key}") or "").strip()
    junk = {"", "to be filled by o.e.m.", "system product name", "system manufacturer", "system version",
            "default string", "not applicable", "not specified", "none", "o.e.m.", "oem", "x.x",
            "0123456789", "type1productconfigid", "invalid", "unknown", "base board product name"}
    return None if value.lower() in junk else value


def linux_computer():
    vendor, name = _dmi("sys_vendor"), _dmi("product_name")
    if vendor and vendor.upper() == "LENOVO" and _dmi("product_version"):
        name = _dmi("product_version")  # Lenovo puts the model's name here, and a part number in product_name
    if not name:  # most home-built PCs: the motherboard instead
        vendor, name = _dmi("board_vendor"), _dmi("board_name")
    if not name:  # the Raspberry Pi and other boards described by a device tree
        vendor, name = None, (_read(f"{PROCFS}/device-tree/model") or "").strip("\x00 ") or None
    maker = short_maker(vendor)
    if name and maker and not name.lower().startswith(maker.lower()):
        name = f"{maker} {name}"
    return {"model": name, "os": read_os_name(), "kernel": f"Linux {platform.release()}",
            "arch": platform.machine()}


def _cpulist(text):
    """The CPU numbers in a kernel list such as "0-3,8-11"."""
    cpus = set()
    for part in (text or "").split(","):
        first, _, last = part.strip().partition("-")
        if first.isdigit() and (not last or last.isdigit()):
            cpus.update(range(int(first), int(last or first) + 1))
    return cpus


def linux_cpu():
    cpu, names = {}, []
    for line in (_read(f"{PROCFS}/cpuinfo") or "").splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "model name" and value.strip() not in names:
            names.append(value.strip())
    if not names:  # ARM's /proc/cpuinfo has only part numbers; lscpu knows the cores' names
        for line in _run("lscpu", env=dict(os.environ, LC_ALL="C")).splitlines():
            key, _, value = line.partition(":")
            if key.strip() == "Model name" and value.strip() not in names + ["-", ""]:  # "-": unknown
                names.append(value.strip())
    if names:
        cpu["model"] = " + ".join(" ".join(re.sub(r"\((R|TM)\)", "", n, flags=re.I).split()) for n in names)

    base = f"{SYSFS}/devices/system/cpu"
    online = _cpulist(_read(f"{base}/online")) or set(range(os.cpu_count() or 1))
    core_of = {}  # cpu -> its core; hyper-threads share one
    for n in online:
        topo = f"{base}/cpu{n}/topology"
        core = _read(f"{topo}/core_id")
        if core is not None:
            core_of[n] = (_read(f"{topo}/physical_package_id"), _read(f"{topo}/cluster_id"), core)
    cpu["threads"] = len(online)
    if core_of:
        cpu["cores"] = len(set(core_of.values()))
        packages = {core[0] for core in core_of.values()}
        if len(packages) > 1:
            cpu["sockets"] = len(packages)
    # Intel's hybrid processors list their performance and efficiency cores apart
    perf = _cpulist(_read(f"{SYSFS}/devices/cpu_core/cpus")) & online
    eff = _cpulist(_read(f"{SYSFS}/devices/cpu_atom/cpus")) & online
    if perf and eff and core_of:
        cpu["perf_cores"] = len({core_of.get(n) for n in perf})
        cpu["eff_cores"] = len({core_of.get(n) for n in eff})

    def hz(n, name):
        khz = _int(_read(f"{base}/cpu{n}/cpufreq/{name}"))
        return khz * 1000 if khz else None
    tops = {n: hz(n, "cpuinfo_max_freq") for n in online}
    if any(tops.values()):
        cpu["max_hz"] = max(t for t in tops.values() if t)
        eff_tops = [tops[n] for n in eff if tops.get(n)]
        if eff_tops and max(eff_tops) < cpu["max_hz"]:
            cpu["eff_max_hz"] = max(eff_tops)
    bases = [b for b in (hz(n, "base_frequency") for n in (perf or online)) if b]
    if bases:
        cpu["base_hz"] = max(bases)
    else:  # Intel's names end with it, as in "@ 2.90GHz"
        m = re.search(r"@\s*([\d.]+)\s*GHz", cpu.get("model", ""))
        if m:
            cpu["base_hz"] = float(m.group(1)) * 1e9
    return cpu


PCI_IDS = ("/usr/share/hwdata/pci.ids", "/usr/share/misc/pci.ids", "/usr/share/pci.ids",
           "/usr/share/hwdata/pci.ids.gz", "/usr/share/misc/pci.ids.gz")
_pci_ids = []  # the list of PCI names, read once


def pci_name(vendor, device, subvendor=None, subdevice=None):
    """(vendor, device, subsystem) names for PCI ids such as "0x10de", from the pci.ids file most Linux
    systems have. The subsystem is the card built around the chip, if pci.ids knows it."""
    if not _pci_ids:
        text = ""
        for path in PCI_IDS:
            try:
                with (gzip.open if path.endswith(".gz") else open)(path, "rt", errors="replace") as f:
                    text = f.read()
                break
            except OSError:
                continue
        _pci_ids.append(text)
    text = _pci_ids[0]
    v, d, sv, sd = ((x or "")[2:].lower() for x in (vendor, device, subvendor, subdevice))
    m = re.search(rf"^{v}  (.+)$", text, re.M) if re.fullmatch(r"[0-9a-f]{4}", v) else None
    if not m:
        return None, None, None
    end = re.compile(r"^[^\t#\n]", re.M).search(text, m.end() + 1)  # the next vendor
    section = text[m.end():end.start() if end else len(text)]
    dm = re.search(rf"^\t{d}  (.+)$", section, re.M) if re.fullmatch(r"[0-9a-f]{4}", d) else None
    sub = None
    if dm and re.fullmatch(r"[0-9a-f]{4}", sv) and re.fullmatch(r"[0-9a-f]{4}", sd):
        rest = section[dm.end():]
        stop = re.search(r"^\t[^\t]", rest, re.M)  # the next device
        sm = re.search(rf"^\t\t{sv} {sd}  (.+)$", rest[:stop.start() if stop else len(rest)], re.M)
        sub = sm and sm.group(1).strip()
    return m.group(1).strip(), dm and dm.group(1).strip(), sub


def pci_device_name(device_dir, card=False):
    """"NVIDIA GeForce RTX 3070" for a PCI device. With card, the name of the card built around the chip
    if pci.ids knows it, as in "Wi-Fi 6E AX211" for an Intel chip it calls "CNVi WiFi"."""
    vendor, device = _read(device_dir + "/vendor"), _read(device_dir + "/device")
    vname, dname, sub = pci_name(vendor, device, _read(device_dir + "/subsystem_vendor"),
                                 _read(device_dir + "/subsystem_device"))
    maker = short_maker(vname)
    if card and sub:  # "Dual Band Wi-Fi 6E(802.11ax) AX211 160MHz 2x2 [Garfield Peak]": code name in brackets
        dname = re.sub(r"\s*\[[^\]]*\]\s*$", "", sub)
    elif dname:  # "GA104 [GeForce RTX 3070]": the brackets hold the product
        m = re.search(r"\[([^\]]+)\]\s*$", dname)
        if m and not dname.startswith("["):
            dname = m.group(1)
    else:
        ids = f"{(vendor or '')[2:]}:{(device or '')[2:]}"
        return f"{maker} device {ids}" if maker else f"PCI device {ids}"
    return dname if not maker or dname.lower().startswith(maker.lower()) else f"{maker} {dname}"


def _driver(device_dir):
    link = os.path.join(device_dir, "driver")
    return os.path.basename(os.path.realpath(link)) if os.path.islink(link) else None


def linux_gpus():
    gpus = []
    for dev in sorted(glob.glob(f"{SYSFS}/bus/pci/devices/*")):
        if not (_read(dev + "/class") or "").startswith("0x03"):  # display controllers
            continue
        slot = os.path.basename(dev)
        gpu = {"name": pci_device_name(dev), "driver": _driver(dev), "slot": slot}
        m = re.search(r"^Model:\s*(.+)$", _read(f"{PROCFS}/driver/nvidia/gpus/{slot}/information") or "", re.M)
        if m:  # NVIDIA's own driver knows the exact model
            gpu["name"] = m.group(1).strip()
        vram = _int(_read(dev + "/mem_info_vram_total"))  # AMD's driver tells its memory
        if vram:
            gpu["vram"] = vram
        gpus.append(gpu)
    if any(g["driver"] == "nvidia" for g in gpus):  # NVIDIA's tells it through nvidia-smi
        for line in _run("nvidia-smi", "--query-gpu=pci.bus_id,memory.total",
                         "--format=csv,noheader,nounits").splitlines():
            bus, _, mib = line.partition(",")
            for g in gpus:
                if bus.strip() and g["slot"][-7:].lower() == bus.strip()[-7:].lower() and _int(mib.strip()):
                    g["vram"] = _int(mib.strip()) << 20
    if not gpus:  # boards whose graphics aren't on PCI, such as the Raspberry Pi's
        for card in sorted(glob.glob(f"{SYSFS}/class/drm/card*")):
            driver = _driver(card + "/device") if re.fullmatch(r"card\d+", os.path.basename(card)) else None
            if driver:
                gpus.append({"name": f"Built-in graphics ({driver})"})
    return gpus


def linux_memory():
    udev = {}
    for line in (_read(UDEV_DMI) or "").splitlines():
        key, sep, value = line[2:].partition("=")
        if line.startswith("E:") and sep:
            udev[key] = value
    slots = sorted({int(m.group(1)) for m in (re.match(r"MEMORY_DEVICE_(\d+)_", k) for k in udev) if m})
    modules = []
    for i in slots:
        p = f"MEMORY_DEVICE_{i}_"
        size = _int(udev.get(p + "SIZE"))
        if size and udev.get(p + "PRESENT") != "0":
            modules.append({"size": size, "type": udev.get(p + "TYPE"), "speed": _int(udev.get(p + "SPEED_MTS")),
                            "running": _int(udev.get(p + "CONFIGURED_SPEED_MTS")),
                            "maker": _maker(udev.get(p + "MANUFACTURER")), "form": udev.get(p + "FORM_FACTOR")})
    if not modules:
        return {"total": _linux_installed_memory(),
                "why": "Here Linux shares the type and speed only with administrators: "
                       "sudo dmidecode -t memory shows them"}

    def known(values):
        return list(dict.fromkeys(v for v in values if v and v.lower() not in ("unknown", "other")))
    forms = known(m["form"] for m in modules)
    speeds = [m["speed"] for m in modules if m["speed"]]
    running = [m["running"] for m in modules if m["running"]]
    soldered = "Row Of Chips" in forms or any((m["type"] or "").startswith("LPDDR") for m in modules)
    return {"total": sum(m["size"] for m in modules), "modules": [m["size"] for m in modules],
            "slots": None if soldered else _int(udev.get("MEMORY_ARRAY_NUM_DEVICES")) or len(slots),
            "type": "/".join(known(m["type"] for m in modules)) or None,
            "makers": known(m["maker"] for m in modules),
            "form": None if soldered else "/".join(forms) or None,
            "speed": max(speeds) if speeds else None, "running": min(running) if running else None}


def _linux_installed_memory():
    """Installed memory from the kernel's memory blocks: a little more than MemTotal, which leaves out
    what the kernel keeps for itself."""
    try:
        block = int(_read(f"{SYSFS}/devices/system/memory/block_size_bytes"), 16)
    except (TypeError, ValueError):
        block = 0
    online = [b for b in glob.glob(f"{SYSFS}/devices/system/memory/memory[0-9]*") if _read(b + "/online") == "1"]
    if block and online:
        return block * len(online)
    m = re.search(r"^MemTotal:\s+(\d+) kB", _read(f"{PROCFS}/meminfo") or "", re.M)
    return int(m.group(1)) * 1024 if m else None


# PCIe link speed in GT/s -> (generation, GB/s each lane carries)
PCIE_GENERATIONS = {2.5: ("1.0", 0.25), 5.0: ("2.0", 0.5), 8.0: ("3.0", 0.985), 16.0: ("4.0", 1.969),
                    32.0: ("5.0", 3.938), 64.0: ("6.0", 7.563)}


def pcie_link(device_dir):
    """("PCIe 4.0 ×4", its top speed in bytes/s) for a PCI device's link, or (None, None)."""
    speed = re.match(r"([\d.]+) GT/s", _read(device_dir + "/current_link_speed") or "")
    width = _int(_read(device_dir + "/current_link_width"))
    gen = speed and PCIE_GENERATIONS.get(float(speed.group(1)))
    return (f"PCIe {gen[0]} ×{width}", gen[1] * width * 1e9) if gen and width else (None, None)


def _usb_mbps(real_path):
    """The link speed in Mb/s of the USB device a /sys path sits under, or None."""
    parts = real_path.split("/")
    for i in range(len(parts) - 1, 0, -1):
        if re.fullmatch(r"\d+-[\d.]+", parts[i]):
            try:
                return float(_read("/".join(parts[:i + 1]) + "/speed"))
            except (TypeError, ValueError):
                return None
    return None


def linux_disks():
    disks = []
    for path in sorted(glob.glob(f"{SYSFS}/block/*")):
        name = os.path.basename(path)
        size = (_int(_read(path + "/size")) or 0) * 512  # in 512-byte sectors, whatever the disk's own
        if not size or not is_disk(name):
            continue
        real, dev = os.path.realpath(path), path + "/device"
        disk = {"model": linux_disk_model(path) or name, "size": size, "internal": _read(path + "/removable") != "1"}
        if name.startswith("nvme"):
            pci_dev = os.path.realpath(dev + "/device")
            disk["kind"] = "NVMe SSD"
            disk["link"], disk["max_bps"] = pcie_link(pci_dev)
            if _read(pci_dev + "/removable") == "removable":  # behind a Thunderbolt or USB4 port
                disk["internal"] = False
        elif "/usb" in real:
            disk.update(kind="USB drive", internal=False)
            mbps = _usb_mbps(real)
            disk["link"] = mbps and f"USB {format_mbps(mbps)}"
        elif name.startswith("mmcblk"):
            disk["kind"] = {"SD": "SD card", "MMC": "eMMC"}.get(_read(dev + "/type"), "memory card")
        elif name.startswith(("vd", "xvd")) or "/virtio" in real:
            disk["kind"] = "virtual disk"
        else:
            disk["kind"] = "hard disk" if _read(path + "/queue/rotational") == "1" else "SSD"
            m = re.search(r"/ata(\d+)/", real)
            sata = (m and _read(f"{SYSFS}/class/ata_link/link{m.group(1)}/sata_spd")) or ""
            if sata[:1].isdigit():  # "6.0 Gbps"
                disk["link"] = f"SATA {float(sata.split()[0]):g} Gb/s"
        disks.append(disk)
    return disks


def linux_displays():
    displays = []
    for conn in sorted(glob.glob(f"{SYSFS}/class/drm/card*-*")):
        if _read(conn + "/status") != "connected":
            continue
        try:
            with open(conn + "/edid", "rb") as f:
                d = parse_edid(f.read())
        except OSError:
            d = {}
        d["connector"] = os.path.basename(conn).split("-", 1)[1]  # "HDMI-A-1"
        d["builtin"] = d["connector"].startswith(("eDP", "LVDS", "DSI"))
        m = re.match(r"(\d+)x(\d+)", _read(conn + "/modes") or "")
        if not d.get("native") and m:  # without an EDID, the driver lists the preferred mode first
            d["native"] = (int(m.group(1)), int(m.group(2)))
        displays.append(d)
    return sorted(displays, key=lambda d: not d["builtin"])  # a laptop's own screen first


def _net_chip(device_dir, card=False):
    """A network adapter's name: from pci.ids for a card, from the device itself over USB."""
    real = os.path.realpath(device_dir)
    for _ in range(3):  # USB adapters and virtio ones sit a level below the device that names them
        if os.path.exists(real + "/idVendor"):
            return " ".join(filter(None, (_read(real + "/manufacturer"), _read(real + "/product")))) or None
        if os.path.exists(real + "/vendor") and os.path.exists(real + "/class"):
            return pci_device_name(real, card)
        real = os.path.dirname(real)
    return None


def iw_capabilities(text):
    """The standards and bands a Wi-Fi adapter supports, from `iw phy <phy> info`."""
    freqs = [float(f) for f in re.findall(r"\*\s+([\d.]+) MHz", text)]
    bands = [band for band, low, high in (("2.4", 2400, 2500), ("5", 4900, 5900), ("6", 5925, 7125))
             if any(low <= f <= high for f in freqs)]
    standards = (["a"] if "5" in bands else []) + (["b", "g"] if "2.4" in bands else [])
    for std, mark in (("n", r"HT20|HT Max RX|HT TX/RX MCS"), ("ac", r"VHT Capabilities"),
                      ("ax", r"\bHE (Iftypes|MAC Capabilities)"), ("be", r"\bEHT (Iftypes|MAC Capabilities)")):
        if re.search(mark, text):
            standards.append(std)
    return {"standards": standards, "bands": bands}


def iw_link(text):
    """The Wi-Fi connection now (standard, band, speed), from `iw dev <dev> link`, or None."""
    if not text.startswith("Connected"):
        return None
    link = {}
    freq = re.search(r"freq:\s*([\d.]+)", text)
    if freq:
        f = float(freq.group(1))
        link["band"] = "2.4" if f < 2500 else "5" if f < 5925 else "6"
    rate = re.search(r"tx bitrate:\s*([\d.]+) MBit/s(.*)", text)
    if rate:
        link["rate"] = float(rate.group(1))
        link["standard"] = next((f"802.11{std}" for mark, std in (("EHT-MCS", "be"), ("HE-MCS", "ax"),
                                 ("VHT-MCS", "ac"), ("MCS", "n")) if mark in rate.group(2)), None)
    return link


SIOCETHTOOL, ETHTOOL_GSET, ETHTOOL_GLINKSETTINGS = 0x8946, 0x1, 0x4C  # <linux/sockios.h>, <linux/ethtool.h>
# the speed in Mb/s of each ethtool link mode bit (enum ethtool_link_mode_bit_indices)
ETHTOOL_MODES = {0: 10, 1: 10, 2: 100, 3: 100, 4: 1000, 5: 1000, 12: 10000, 15: 2500, 17: 1000, 18: 10000,
                 19: 10000, 21: 20000, 22: 20000, 23: 40000, 24: 40000, 25: 40000, 26: 40000, 27: 56000,
                 28: 56000, 29: 56000, 30: 56000, 31: 25000, 32: 25000, 33: 25000, 34: 50000, 35: 50000,
                 36: 100000, 37: 100000, 38: 100000, 39: 100000, 40: 50000, 41: 1000, 42: 10000, 43: 10000,
                 44: 10000, 45: 10000, 46: 10000, 47: 2500, 48: 5000}


def ethtool_link(iface):
    """An Ethernet port's fastest supported speed and its speed now (Mb/s), asked from its driver
    the way `ethtool` does (reading needs no admin rights)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        def ask(buf):  # struct ifreq: the interface's name, then a pointer to buf
            ifreq = struct.pack("16sP", iface.encode()[:15], ctypes.addressof(buf)).ljust(40, b"\0")
            fcntl.ioctl(sock.fileno(), SIOCETHTOOL, ifreq)
        try:
            # struct ethtool_link_settings: asked twice, first for how many 32-bit words a mask of modes takes
            head = ctypes.create_string_buffer(48)
            struct.pack_into("I", head, 0, ETHTOOL_GLINKSETTINGS)
            ask(head)
            words = -struct.unpack_from("b", head, 15)[0]
            if words <= 0:
                raise OSError("no link modes")
            buf = ctypes.create_string_buffer(48 + 3 * 4 * words)  # supported, advertised, partner's
            struct.pack_into("I", buf, 0, ETHTOOL_GLINKSETTINGS)
            struct.pack_into("b", buf, 15, words)
            ask(buf)
            speed, duplex = struct.unpack_from("IB", buf, 4)
            supported = sum(w << 32 * i for i, w in enumerate(struct.unpack_from(f"{words}I", buf, 48)))
        except OSError:  # drivers from before it: struct ethtool_cmd
            buf = ctypes.create_string_buffer(44)
            struct.pack_into("I", buf, 0, ETHTOOL_GSET)
            ask(buf)
            supported, = struct.unpack_from("I", buf, 4)
            low, duplex = struct.unpack_from("HB", buf, 12)
            speed = low | struct.unpack_from("H", buf, 28)[0] << 16
    modes = [mbps for bit, mbps in ETHTOOL_MODES.items() if supported >> bit & 1]
    return {"max": max(modes) if modes else None, "speed": speed if 0 < speed < 0xFFFFFFFF else None,
            "half_duplex": duplex == 0}


def linux_network():
    """(Wi-Fi adapters, Ethernet ports): what each supports, and its connection now."""
    wifi, wired = [], []
    iw = shutil.which("iw", path=os.pathsep.join((os.environ.get("PATH", ""), "/usr/sbin", "/sbin")))
    for path in sorted(glob.glob(f"{SYSFS}/class/net/*")):
        iface = os.path.basename(path)
        if not os.path.exists(path + "/device"):  # bridges, VPNs, containers': not hardware
            continue
        connected = _read(path + "/carrier") == "1"
        if os.path.isdir(path + "/wireless") or os.path.exists(path + "/phy80211"):
            chip = _net_chip(path + "/device", card=True)
            w = {"iface": iface, "name": chip, "standards": [], "bands": [], "connected": connected}
            phy = _read(path + "/phy80211/name")
            if iw and phy:
                w.update(iw_capabilities(_run(iw, "phy", phy, "info")))
                w["link"] = iw_link(_run(iw, "dev", iface, "link")) if connected else None
            m = re.search(r"Wi-?Fi\s?(7|6E|6|5)\b", chip or "", re.I)
            if not w["standards"] and m:  # without iw, a chip name such as "Wi-Fi 6E AX211" still says
                w["generation"] = f"Wi-Fi {m.group(1).upper()}"
            w["no_iw"] = not iw
            wifi.append(w)
        elif _read(path + "/type") == "1":  # Ethernet
            port = {"iface": iface, "name": _net_chip(path + "/device"), "connected": connected}
            try:
                port.update(ethtool_link(iface))
            except OSError:  # a driver that doesn't say, such as many virtual ones
                pass
            if connected and not port.get("speed"):
                port["speed"] = _int(_read(path + "/speed"))
            wired.append(port)
    return wifi, wired


def linux_specs():
    wifi, wired = _safe("network adapters", linux_network, ([], []))
    return {"computer": _safe("computer's model", linux_computer, {}), "cpu": _safe("processor", linux_cpu, {}),
            "gpus": _safe("graphics", linux_gpus, []), "memory": _safe("memory", linux_memory, {}),
            "disks": _safe("disks", linux_disks, []), "displays": _safe("displays", linux_displays, []),
            "wifi": wifi, "ethernet": wired}


# ---------------------------------------------------------------- macOS specs
# Apple's chips don't report their memory's speed: their rated type and speed (MT/s), from Apple's specs
APPLE_MEMORY = {"M1": ("LPDDR4X", 4266), "M1 Pro": ("LPDDR5", 6400), "M1 Max": ("LPDDR5", 6400),
                "M1 Ultra": ("LPDDR5", 6400), "M2": ("LPDDR5", 6400), "M2 Pro": ("LPDDR5", 6400),
                "M2 Max": ("LPDDR5", 6400), "M2 Ultra": ("LPDDR5", 6400), "M3": ("LPDDR5", 6400),
                "M3 Pro": ("LPDDR5", 6400), "M3 Max": ("LPDDR5", 6400), "M3 Ultra": ("LPDDR5", 6400),
                "M4": ("LPDDR5X", 7500), "M4 Pro": ("LPDDR5X", 8533), "M4 Max": ("LPDDR5X", 8533),
                "M5": ("LPDDR5X", 9600)}
# resolutions system_profiler names instead of giving numbers
NAMED_RESOLUTIONS = {"720p": (1280, 720), "1080p": (1920, 1080), "1440p": (2560, 1440), "qhd": (2560, 1440),
                     "wqhd": (2560, 1440), "2160p": (3840, 2160), "4k": (3840, 2160), "uhd": (3840, 2160),
                     "5k": (5120, 2880), "wuxga": (1920, 1200)}


def mac_profile(*types):
    """system_profiler's report on some of its data types, as a dict."""
    try:
        return json.loads(_run("/usr/sbin/system_profiler", "-json", *types, timeout=60) or "{}")
    except ValueError:
        return {}


def mac_plist(*cmd):
    """A command's property-list output, such as ioreg's or diskutil's, or {}."""
    try:
        return plistlib.loads(_run(*cmd).encode())
    except Exception:  # empty or cut-off output: plistlib raises its own and expat's errors
        return {}


def mac_cpu():
    def number(name):
        try:
            return mac_sysctl(name, ctypes.c_int64()).value or None
        except OSError:
            return None
    cpu = {"model": read_cpu_model(), "cores": number("hw.physicalcpu"), "threads": number("hw.logicalcpu")}
    if (number("hw.nperflevels") or 0) >= 2:  # Apple silicon: performance and efficiency cores
        cpu["perf_cores"] = number("hw.perflevel0.physicalcpu")
        cpu["eff_cores"] = number("hw.perflevel1.physicalcpu")
    cpu["max_hz"], cpu["eff_max_hz"] = mac_core_clocks()
    if not cpu["max_hz"]:  # Intel Macs report their base clock
        cpu["base_hz"] = number("hw.cpufrequency_max") or number("hw.cpufrequency")
    return cpu


def mac_core_clocks():
    """Top clock speeds in Hz of Apple silicon's (performance, efficiency) cores, or Nones.

    macOS has no call for them, but its power manager keeps each kind of core's speed steps in the
    I/O registry, as (frequency, voltage) pairs of 32-bit numbers: voltage-states5-sram for the
    performance cores, voltage-states1-sram for the efficiency cores. Older chips count in Hz, the M4 in kHz.
    """
    entries = mac_plist("/usr/sbin/ioreg", "-a", "-r", "-d", "1", "-n", "pmgr")
    entry = entries[0] if isinstance(entries, list) and entries else {}

    def top(key):
        data = entry.get(key)
        if not isinstance(data, bytes) or len(data) < 8:
            return None
        hz = max(freq for freq, _volts in struct.iter_unpack("<II", data[:len(data) // 8 * 8]))
        hz = hz * 1000 if hz < 100_000_000 else hz
        return hz if 5e8 <= hz <= 8e9 else None
    return top("voltage-states5-sram"), top("voltage-states1-sram")


def _size_in(text):
    m = re.search(r"(\d+)\s*x\s*(\d+)", text or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def mac_graphics(sp):
    """(GPUs, displays), from system_profiler and the displays' own EDIDs."""
    gpus, displays = [], []
    for g in sp.get("SPDisplaysDataType", []):
        metal = re.search(r"metal(\d+)", g.get("spdisplays_mtlgpufamilysupport", ""))
        gpus.append({"name": g.get("sppci_model") or g.get("_name"), "cores": _int(g.get("sppci_cores")),
                     "vram_text": g.get("spdisplays_vram") or g.get("spdisplays_vram_shared"),
                     "metal": metal and f"Metal {metal.group(1)}"})
        displays += [mac_display(d) for d in g.get("spdisplays_ndrvs", [])]
    # system_profiler leaves out the screens' sizes and top refresh rates: their EDIDs have them
    nodes = mac_plist("/usr/sbin/ioreg", "-a", "-r", "-d", "1", "-c", "IOPortTransportStateDisplayPort")
    edids = [parse_edid(n["EDID"]) for n in (nodes if isinstance(nodes, list) else [])
             if isinstance(n, dict) and isinstance(n.get("EDID"), bytes)]
    external = [d for d in displays if not d["builtin"]]
    for d in external:
        edid = next((e for e in edids if e.get("name") and e["name"] == d["name"]), None)
        if edid is None and len(external) == 1 and len(edids) == 1:
            edid = edids[0]
        if edid:
            d.update({k: v for k, v in edid.items() if k in ("native", "max_hz", "mm") or not d.get(k)})
    for d in displays:  # macOS's mode is the size things look on the screen, in points
        if d["mode"] and d["mode"] != d["native"]:
            d["looks_like"] = d["mode"]
    return gpus, displays


def mac_display(d):
    builtin = d.get("spdisplays_connection_type") == "spdisplays_internal" or d.get("_name") == "Color LCD"
    mode = d.get("_spdisplays_resolution") or d.get("spdisplays_resolution") or ""  # "1512 x 982 @ 120.00Hz"
    panel = d.get("spdisplays_pixelresolution", "").replace("spdisplays_", "")  # "3456x2234Retina", "1080p"
    native = _size_in(panel) or NAMED_RESOLUTIONS.get(panel.lower()) or _size_in(mode)
    hz = re.search(r"@\s*([\d.]+)\s*Hz", mode)
    display = {"name": d.get("_name"), "native": native, "mode": _size_in(mode), "hz": hz and float(hz.group(1)),
               "builtin": builtin, "main": d.get("spdisplays_main") == "spdisplays_yes"}
    try:
        display["maker"] = edid_maker(int(d["_spdisplays_display-vendor-id"], 16))
    except (KeyError, TypeError, ValueError):
        pass
    kind = d.get("spdisplays_display_type", "")  # e.g. "spdisplays_built-in-liquid-retina-xdr"
    if builtin:
        words = kind.replace("spdisplays_", "").replace("built-in", "").split("-")
        kind = " ".join(w.upper() if w in ("xdr", "hdr", "lcd", "led") else w.capitalize() for w in words if w)
        display["name"] = f"Built-in {kind} display" if kind else "Built-in display"
    return display


def mac_memory(sp, chip):
    mem = {"total": mac_sysctl("hw.memsize", ctypes.c_uint64()).value}
    slots = []
    for item in sp.get("SPMemoryDataType", []):
        if item.get("dimm_type"):  # Apple silicon: one entry for the memory in the chip
            mem.update(type=item["dimm_type"], makers=[m for m in [_maker(item.get("dimm_manufacturer"))] if m])
        slots += item.get("_items", [])  # Intel Macs: one per slot, "Empty" or "8 GB"
    modules = [s for s in slots if re.match(r"[\d.]+ [MGT]B", s.get("dimm_size", ""))]
    if modules:
        def size(text):
            number, unit = text.split()[:2]
            return int(float(number) * 1024 ** {"MB": 2, "GB": 3, "TB": 4}[unit])
        speeds = [re.match(r"\d+", s.get("dimm_speed", "")) for s in modules]  # "2667 MHz", meaning MT/s
        mem.update(modules=[size(s["dimm_size"]) for s in modules], slots=len(slots),
                   type="/".join(dict.fromkeys(s["dimm_type"] for s in modules if s.get("dimm_type"))) or None,
                   makers=list(dict.fromkeys(m for m in (_maker(s.get("dimm_manufacturer")) for s in modules) if m)),
                   speed=max((int(m.group()) for m in speeds if m), default=None))
    rated = APPLE_MEMORY.get((chip or "").removeprefix("Apple "))
    if rated and not mem.get("speed"):
        mem["type"], mem["speed"] = rated
        mem["speed_note"] = f"Apple's rating for the {chip.removeprefix('Apple ')}: macOS doesn't report the speed"
    return mem


def mac_disks():
    disks = []
    for name in mac_plist("/usr/sbin/diskutil", "list", "-plist", "physical").get("WholeDisks", []):
        info = mac_plist("/usr/sbin/diskutil", "info", "-plist", name)
        bus = info.get("BusProtocol")
        if not info or bus == "Disk Image":
            continue
        kind = "SSD" if info.get("SolidState") else "USB drive" if bus == "USB" else "hard disk"
        disks.append({"model": info.get("MediaName") or name, "size": info.get("TotalSize") or info.get("Size"),
                      "kind": kind, "link": bus, "internal": info.get("Internal")})
    return disks


def mac_ethernet(sp):
    ports = []
    for e in sp.get("SPEthernetDataType", []):
        iface = e.get("spethernet_BSD_Device_Name") or e.get("spethernet_bsd_device_name")
        top = re.search(r"(\d+)\s*(g?)", (e.get("spethernet_max_link_speed") or "").lower().replace("ethernet_speed_", ""))
        text = _run("/sbin/ifconfig", iface) if iface else ""
        connected = "status: active" in text
        now = re.search(r"media:.*?\((\d+)(G?)base", text, re.I)  # "media: autoselect (1000baseT <full-duplex>)"
        ports.append({"iface": iface, "name": e.get("_name"), "connected": connected,
                      "max": top and int(top.group(1)) * (1000 if top.group(2) else 1),
                      "speed": now and connected and int(now.group(1)) * (1000 if now.group(2) else 1),
                      "half_duplex": connected and "half-duplex" in text})
    return ports


def mac_wifi():
    adapters = []
    for group in mac_profile("SPAirPortDataType").get("SPAirPortDataType", []):
        for iface in group.get("spairport_airport_interfaces", []):
            modes = iface.get("spairport_supported_phymodes")  # "802.11 a/b/g/n/ac/ax"
            if not modes:  # AirDrop's interface and the like
                continue
            channels = " ".join(map(str, iface.get("spairport_supported_channels", [])))  # "149 (5GHz)"
            w = {"iface": iface.get("_name"), "standards": re.findall(r"[a-z]+", modes.split("802.11", 1)[-1]),
                 "bands": [band for band, mark in (("2.4", "2GHz"), ("5", "5GHz"), ("6", "6GHz")) if mark in channels]}
            maker = re.search(r"\(0x([0-9A-Fa-f]{4})", iface.get("spairport_wireless_card_type", ""))
            w["name"] = maker and {"14e4": "Broadcom", "106b": "Apple"}.get(maker.group(1).lower())
            status = iface.get("spairport_status_information", "")
            w["off"], w["connected"] = status.endswith("_off"), status.endswith("_connected")
            now = iface.get("spairport_current_network_information") or {}
            if w["connected"] and now:
                band = re.search(r"\(([\d.]+)GHz", str(now.get("spairport_network_channel", "")))
                w["link"] = {"standard": now.get("spairport_network_phymode"), "rate": now.get("spairport_network_rate"),
                             "band": band and {"2": "2.4"}.get(band.group(1), band.group(1))}
            adapters.append(w)
    return adapters


def mac_specs():
    sp = mac_profile("SPHardwareDataType", "SPMemoryDataType", "SPDisplaysDataType", "SPEthernetDataType")
    hw = (sp.get("SPHardwareDataType") or [{}])[0]
    cpu = _safe("processor", mac_cpu, {})
    gpus, displays = _safe("graphics", lambda: mac_graphics(sp), ([], []))
    return {"computer": {"model": hw.get("machine_name"), "model_id": hw.get("machine_model"),
                         "os": read_os_name(), "arch": platform.machine()},
            "cpu": cpu, "gpus": gpus, "displays": displays,
            "memory": _safe("memory", lambda: mac_memory(sp, hw.get("chip_type") or cpu.get("model")), {}),
            "disks": _safe("disks", mac_disks, []), "ethernet": _safe("Ethernet ports", lambda: mac_ethernet(sp), []),
            "wifi": None}  # still to come: system_profiler takes seconds over Wi-Fi


def gather_specs(partial=None):
    """Everything for the Specs page. On macOS the Wi-Fi details take seconds, so partial(specs) gets
    the rest first."""
    if not IS_MAC:
        return linux_specs()
    specs = mac_specs()
    if partial:
        partial(dict(specs))
    specs["wifi"] = _safe("Wi-Fi", mac_wifi, [])
    return specs


# ---------------------------------------------------------------- specs as text
def spec_title(s):
    return (s.get("computer") or {}).get("model") or "This computer"


def spec_subtitle(s):
    c = s.get("computer") or {}
    return "  ·  ".join(filter(None, (c.get("model_id"), c.get("os"), c.get("kernel"), c.get("arch"))))


def spec_sections(s):
    """The specs as (title, rows); each row is (label, value, note or None). The page puts the first
    three, what does the work, in its left column, and the rest, what it connects to, in the right."""
    return [("Processor", _cpu_rows(s.get("cpu") or {})), ("Memory", _memory_rows(s.get("memory") or {})),
            ("Graphics", _gpu_rows(s.get("gpus") or [])), ("Displays", _display_rows(s.get("displays") or [])),
            ("Storage", _disk_rows(s)), ("Network", _network_rows(s))]


def _notes(*parts):
    return " · ".join(p for p in parts if p) or None


def _cpu_rows(cpu):
    cores, threads = cpu.get("cores"), cpu.get("threads")
    count = _notes(cores and f"{cores} cores", threads and threads != cores and f"{threads} threads")
    kinds = cpu.get("perf_cores") and cpu.get("eff_cores") and \
        f"{cpu['perf_cores']} performance and {cpu['eff_cores']} efficiency cores"
    top, base, eff = cpu.get("max_hz"), cpu.get("base_hz"), cpu.get("eff_max_hz")
    if top:
        speed = (f"Up to {format_ghz(top)}", _notes(eff and f"Efficiency cores up to {format_ghz(eff)}",
                                                    base and base < top * 0.97 and f"Base {format_ghz(base)}"))
    else:
        speed = (format_ghz(base), "Base speed") if base else (NA, None)
    return [("Model", cpu.get("model") or NA, None),
            ("Cores", count or NA, _notes(kinds, cpu.get("sockets") and f"{cpu['sockets']} processors")),
            ("Speed", *speed)]


def _gpu_rows(gpus):
    rows = []
    for i, g in enumerate(gpus):
        memory = format_size(g["vram"], 1024) if g.get("vram") else g.get("vram_text")
        rows.append(("Model" if len(gpus) == 1 else f"GPU {i + 1}", g.get("name") or NA,
                     _notes(g.get("cores") and f"{g['cores']} cores", g.get("metal"),
                            memory and f"{memory} video memory", g.get("driver") and f"{g['driver']} driver")))
    return rows or [("Model", NA, None)]


def _memory_rows(mem):
    modules, slots = mem.get("modules") or [], mem.get("slots")
    if modules and len(set(modules)) == 1:
        layout = f"{len(modules)} × {format_size(modules[0], 1024)}"
    else:
        layout = " + ".join(format_size(m, 1024) for m in modules)
    if layout and slots and slots >= len(modules):
        layout += f" in {len(modules)} of {slots} slots"
    speed, running = mem.get("speed"), mem.get("running")
    makers = mem.get("makers")
    return [("Installed", format_size(mem["total"], 1024) if mem.get("total") else NA, layout or None),
            ("Type", mem.get("type") or NA, _notes(makers and f"Made by {join_and(makers)}", mem.get("form"))),
            ("Speed", f"{speed} MT/s" if speed else NA,
             f"Running at {running} MT/s" if speed and running and running < speed
             else mem.get("speed_note") if speed else mem.get("why"))]


def _disk_rows(s):
    rows = []
    for d in s.get("disks") or []:
        where = None if d.get("internal") is None or d.get("kind") in ("USB drive", "virtual disk") \
            else "Internal" if d["internal"] else "External"
        rows.append((d.get("model") or "Disk", " ".join(filter(None, (d.get("size") and format_size(d["size"]),
                                                                     d.get("kind")))) or NA,
                     _notes(where, d.get("link"), d.get("max_bps") and f"up to {format_size(d['max_bps'])}/s")))
    if s.get("disk_speed"):
        read, write = s["disk_speed"]
        rows.append(("Speed test", f"Read {format_size(read)}/s · Write {format_size(write)}/s",
                     "Measured on the disk with your home folder"))
    return rows or [("Disks", NA, None)]


def display_name(d, count):
    if d.get("builtin"):
        name = d.get("name") if (d.get("name") or "").startswith("Built-in") else "Built-in display"
        return name
    name, maker = d.get("name"), d.get("maker")
    if name and maker and not name.lower().startswith(maker.lower()):
        return f"{maker} {name}"
    return name or maker or d.get("connector") or ("Display" if count == 1 else "Another display")


def _display_rows(displays):
    rows = []
    for d in displays:
        res, hz, top = d.get("current") or d.get("native"), d.get("hz"), d.get("max_hz")
        inches = d.get("mm") and math.hypot(*d["mm"]) / 25.4
        rows.append((display_name(d, len(displays)),
                     (format_res(res) + (f" at {hz:.0f} Hz" if hz else "")) if res else NA,
                     _notes(d.get("current") and d.get("native") and d["current"] != d["native"]
                            and f"Native {format_res(d['native'])}",
                            d.get("looks_like") and f"Looks like {format_res(d['looks_like'])}",
                            top and (not hz or top > hz + 1) and f"Up to {top:.0f} Hz",
                            inches and f"{inches:.1f}".rstrip("0").rstrip(".") + "-inch",
                            d.get("builtin") and d.get("name") and not d["name"].startswith("Built-in")
                            and " ".join(filter(None, (d.get("maker"), d["name"]))),
                            d.get("main") and len(displays) > 1 and "Main display")))
    return rows or [("Displays", "None connected", None)]


def _network_rows(s):
    rows, wifi, ports = [], s.get("wifi"), s.get("ethernet") or []
    if wifi is None:
        rows.append(("Wi-Fi", "Reading…", None))
    for w in wifi or []:
        standards = [x for x in WIFI_STANDARDS if x in w.get("standards", [])]
        generation = w.get("generation") or wifi_generation(standards, w.get("bands", []))
        link = w.get("link") or {}
        now = " ".join(filter(None, (link.get("standard"), link.get("band") and f"on {link['band']} GHz",
                                     link.get("rate") and f"at {format_mbps(link['rate'])}")))
        rows.append(("Wi-Fi" if len(wifi) == 1 else f"Wi-Fi ({w.get('iface')})",
                     _notes(generation, standards and "802.11 " + "/".join(standards)) or NA,
                     _notes(not standards and w.get("no_iw") and "Install iw to see the standards it supports",
                            w.get("bands") and f"{join_and(w['bands'])} GHz", w.get("name"),
                            f"Connected with {now}" if now else "Off" if w.get("off")
                            else "Connected" if w.get("connected") else "Not connected")))
    if wifi == []:
        rows.append(("Wi-Fi", "None found", None))
    for p in ports:
        top, now = p.get("max"), p.get("speed")
        rows.append(("Ethernet" if len(ports) == 1 else f"Ethernet ({p.get('iface')})",
                     f"Up to {format_mbps(top)}" if top else format_mbps(now) if now else NA,
                     _notes(p.get("name"), ("Connected" + (f" at {format_mbps(now)}" if now else "")
                                            + (", half duplex" if p.get("half_duplex") else ""))
                            if p.get("connected") else "Not connected")))
    if not ports:
        rows.append(("Ethernet", "None found", None))
    return rows


def specs_text(s):
    """The specs as plain text, for the clipboard and `pulse.py --specs`."""
    lines = [spec_title(s), spec_subtitle(s).replace("  ·  ", " · ")]
    for title, rows in spec_sections(s):
        lines += ["", title]
        lines += [f"  {label}: {value}" + (f" ({note})" if note else "") for label, value, note in rows]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- disk speed test
F_NOCACHE, F_FULLFSYNC = 48, 51  # <sys/fcntl.h>: macOS's switches for uncached I/O and a flush to the disk


def speed_test_folder():
    """A folder on the disk with the user's files, for the speed test's file."""
    folder = os.path.expanduser("~/Library/Caches") if IS_MAC else \
        os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return folder if os.path.isdir(folder) else os.path.expanduser("~")


def disk_speed_test(folder, size=2 << 30, seconds=4.0):
    """(read, write) speeds in bytes/s of the disk that holds folder, measured with a temporary file.

    The file skips the system's cache (F_NOCACHE on macOS, O_DIRECT on Linux, or else it is dropped
    from the cache before reading), so the speeds are the disk's own, not memory's. On a slow disk each
    half stops after about `seconds`. The file is always deleted.
    """
    free = shutil.disk_usage(folder).free
    if free < 4 * size:
        size = free // 8 // (8 << 20) * (8 << 20)
        if size < 64 << 20:
            raise OSError("There isn't enough free space for a speed test")
    block = mmap.mmap(-1, 8 << 20)  # page-aligned, as O_DIRECT needs
    block.write(os.urandom(len(block)))  # random: some drives compress or skip repeated data
    path = os.path.join(folder, f".pulse-speed-test-{os.getpid()}")
    direct = getattr(os, "O_DIRECT", 0)
    try:
        try:
            written, write_time = _write_test(path, block, size, seconds, direct)
        except OSError:  # file systems without O_DIRECT, such as tmpfs
            direct = 0
            written, write_time = _write_test(path, block, size, seconds, 0)
        fd = os.open(path, os.O_RDONLY | direct)
        with open(fd, "rb", buffering=0) as f:
            if IS_MAC:
                fcntl.fcntl(fd, F_NOCACHE, 1)
            elif not direct:
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            start, done = time.monotonic(), 0
            while done < written and time.monotonic() - start < seconds:
                n = f.readinto(block)
                if not n:
                    break
                done += n
            read_time = time.monotonic() - start
    finally:
        block.close()
        try:
            os.unlink(path)
        except OSError:
            pass
    return done / max(read_time, 1e-6), written / max(write_time, 1e-6)


def _write_test(path, block, size, seconds, direct):
    """Write block over and over to path, then flush it to the disk: (bytes written, seconds taken)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | direct, 0o600)
    try:
        if IS_MAC:
            fcntl.fcntl(fd, F_NOCACHE, 1)
        start, written = time.monotonic(), 0
        while written < size and time.monotonic() - start < seconds:
            written += os.write(fd, block)
        if IS_MAC:
            fcntl.fcntl(fd, F_FULLFSYNC)  # macOS's fsync leaves the data in the drive's cache
        else:
            os.fsync(fd)
        return written, time.monotonic() - start
    finally:
        os.close(fd)


# ---------------------------------------------------------------- widgets
def squeeze(values, points, peak):
    """values (oldest first; None before there was a reading) as at most `points` numbers, each standing
    for a stretch of them: its peak, or its average. None where a stretch has no reading."""
    n = len(values)
    if n <= points:
        return list(values)
    out = []
    for i in range(points):
        part = [v for v in values[i * n // points:(i + 1) * n // points] if v is not None]
        out.append((max(part) if peak else sum(part) / len(part)) if part else None)
    return out


def graph_top(peak):
    """The top of a speed graph: a round number of bytes per second at or above peak (1, 2 or 5 times a
    power of ten, in KB, MB or GB), and at least 1 KB/s, so a quiet line stays near the bottom."""
    peak = max(peak, 1024.0)
    unit = 1024 ** min(int(math.log(peak, 1024)), 4)
    for times in (1, 2, 5, 10, 20, 50, 100, 200, 500):
        if peak <= times * unit:
            return times * unit
    return 1024 * unit


# the graph's two lines: (fill's top colour, line's colours from oldest to newest, newest value's dot)
GRAPH_STYLES = (
    ((0.49, 0.36, 1.0, 0.42), ((0, 0.13, 0.72, 0.95), (0.55, 0.47, 0.35, 1.0), (1, 0.93, 0.29, 0.60)),
     (0.93, 0.29, 0.60)),  # violet fill, a cyan line through violet to pink
    ((0.98, 0.66, 0.20, 0.24), ((0, 0.98, 0.80, 0.27), (1, 0.98, 0.48, 0.20)),
     (0.98, 0.48, 0.20)),  # amber fill, a yellow line to orange
)


class HistoryGraph(Gtk.DrawingArea):
    """One reading over time, such as the processor's use, or two (a speed in and out), the newest at the
    right. The caller gives the values already squeezed to the width, and the value at the top."""

    def __init__(self):
        super().__init__()
        self.series, self.top = [[]], 100.0
        self.set_content_height(110)
        self.set_hexpand(True)
        self.set_draw_func(self._draw)

    def show(self, series, top):
        self.series, self.top = series, top or 1.0
        self.queue_draw()

    def _draw(self, area, cr, w, h):
        color = self.get_color()
        # grid lines, on whole pixels so they stay crisp
        cr.set_source_rgba(color.red, color.green, color.blue, 0.10)
        for i in range(1, 4):
            y = round(h * i / 4) + 0.5
            cr.move_to(0, y)
            cr.line_to(w, y)
        cr.set_line_width(1)
        cr.stroke()

        pad = 5  # room for the dot on the newest value
        for values, (fill_rgba, line_stops, dot) in reversed(list(zip(self.series, GRAPH_STYLES))):
            first = next((i for i, v in enumerate(values) if v is not None), None)
            if first is None or len(values) < 2:
                continue
            # the line starts where the readings do: before Pulse started there were none
            step = max(w - pad, 1) / (len(values) - 1)
            pts = [(i * step, h - min(max(values[i] or 0, 0) / self.top, 1) * (h - 2 * pad) - pad)
                   for i in range(first, len(values))]
            if len(pts) < 2:
                pts.insert(0, (pts[0][0] - step, pts[0][1]))
            # filled area fading to clear, under a smooth curve
            self._curve(cr, pts)
            cr.line_to(pts[-1][0], h)
            cr.line_to(pts[0][0], h)
            cr.close_path()
            fill = cairo.LinearGradient(0, 0, 0, h)
            fill.add_color_stop_rgba(0, *fill_rgba)
            fill.add_color_stop_rgba(1, *fill_rgba[:3], 0.0)
            cr.set_source(fill)
            cr.fill()
            # the line, from old values to the newest
            self._curve(cr, pts)
            line = cairo.LinearGradient(0, 0, w, 0)
            for stop in line_stops:
                line.add_color_stop_rgb(*stop)
            cr.set_source(line)
            cr.set_line_width(2.5)
            cr.set_line_join(cairo.LINE_JOIN_ROUND)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.stroke()
            # newest value: a dot with a soft halo
            x, y = pts[-1]
            cr.arc(x, y, 5, 0, math.tau)
            cr.set_source_rgba(*dot, 0.25)
            cr.fill()
            cr.arc(x, y, 2.5, 0, math.tau)
            cr.set_source_rgb(*dot)
            cr.fill()

    @staticmethod
    def _curve(cr, pts):
        """Smooth path through evenly spaced pts that never bulges past them (a monotone cubic)."""
        t = (pts[1][0] - pts[0][0]) / 3
        s = [(b[1] - a[1]) / (3 * t) for a, b in zip(pts, pts[1:])]  # slope of each step
        # slope at each point: flat at peaks and dips, never steeper than its neighbours allow
        m = [s[0]] + [(math.copysign(1, a) + math.copysign(1, b)) * min(abs(a), abs(b), abs(a + b) / 4)
                      for a, b in zip(s, s[1:])] + [s[-1]]
        cr.move_to(*pts[0])
        for i, ((x0, y0), (x1, y1)) in enumerate(zip(pts, pts[1:])):
            cr.curve_to(x0 + t, y0 + m[i] * t, x1 - t, y1 - m[i + 1] * t, x1, y1)


# What the pages' widths count in: sp, pixels that grow with the system's text size. On a Mac GTK knows no text
# size, and takes a sp for 3/4 of a pixel.
TEXT_UNIT = Adw.LengthUnit.PX if IS_MAC else Adw.LengthUnit.SP


def text_px(size):
    """A size in TEXT_UNIT, in pixels."""
    return round(Adw.LengthUnit.to_px(TEXT_UNIT, size, Gtk.Settings.get_default()))


class SteadyLabel(Gtk.Label):
    """A label for a number that changes every second. It keeps the widest it has been, so the things
    beside it don't shift each time the number gains or loses a digit. Given widest, a value as wide as
    the number usually gets, it has that room from the start."""

    def __init__(self, widest=None, **kwargs):
        super().__init__(**kwargs)
        self.widest = widest

    def set_label(self, text):
        super().set_label(text)
        width = self.get_layout().get_pixel_size()[0]
        if self.widest and self.get_root():  # in the window, so in the font it shows in
            width = max(width, self.create_pango_layout(self.widest).get_pixel_size()[0])
            self.widest = None
        if width > self.get_size_request()[0]:
            self.set_size_request(width, -1)


class SteadyNote(Gtk.Label):
    """A small line of text that wraps when it has to. At each width it keeps the most lines it has taken, so
    a number in it can't make it wrap and unwrap, and the card grow and shrink, over and over."""

    def __init__(self):
        super().__init__(xalign=0, yalign=0, wrap=True)
        self.add_css_class("caption")
        self.add_css_class("dim-label")
        self.tallest = {}  # width -> height

    def do_measure(self, orientation, for_size):
        least, natural, _, _ = Gtk.Label.do_measure(self, orientation, for_size)
        if orientation == Gtk.Orientation.VERTICAL:
            least = natural = self.tallest[for_size] = max(natural, self.tallest.get(for_size, 0))
        return least, natural, -1, -1


def open_graphs():
    """The cards whose graphs are open, by key. They start folded, to keep the page short."""
    keys = load_settings().get("open_graphs")
    return keys if isinstance(keys, list) else []


class ResourceCard(Gtk.Box):
    """A glass card for one part of the computer: its icon and name with the reading now, a line under
    them, a graph of the reading over time, then details. With two readings in the graph (such as in and
    out), the values stand one above the other, each with its line's coloured dot. The graph starts folded
    away; a button opens it, and the card remembers that by its key."""

    def __init__(self, title, icon, values=1, graph=True, key=None, widest=("100%",)):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        for cls in ("card", "glass", "big-section"):
            self.add_css_class(cls)
        self.key = key
        head = Gtk.Grid(column_spacing=8, row_spacing=8)
        img = Gtk.Image.new_from_icon_name(icon)
        img.add_css_class("dim-label")
        self.title = Gtk.Label(label=title, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.title.add_css_class("heading")
        head.attach(img, 0, 0, 1, 1)
        head.attach(self.title, 1, 0, 1, 1)
        self.values = []
        for i in range(values):
            place = Gtk.Align.START if i else Gtk.Align.CENTER  # the line under the title may wrap
            if values > 1:
                dot = Gtk.Label(label="●", valign=place)
                dot.add_css_class(f"series-{'ab'[i]}")
                head.attach(dot, 2, i, 1, 1)
            # one number stays at the right edge; two stay each beside its dot
            value = SteadyLabel(label="—", xalign=1 if values == 1 else 0, widest=widest[i], valign=place)
            value.add_css_class("title-2" if values == 1 else "title-4")
            value.add_css_class("numeric")
            head.attach(value, 3, i, 1, 1)
            self.values.append(value)
        self.sub = Gtk.Label(xalign=0, wrap=True)
        self.sub.add_css_class("dim-label")
        head.attach(self.sub, 0, 1, 2 if values > 1 else 5, 1)
        self.graph = HistoryGraph()
        self.scale = Gtk.Label(halign=Gtk.Align.START, valign=Gtk.Align.START, margin_start=2)
        self.scale.add_css_class("caption")
        self.scale.add_css_class("dim-label")
        overlay = Gtk.Overlay(child=self.graph, margin_top=4)
        overlay.add_overlay(self.scale)
        shown = graph and key in open_graphs()
        self.graph_area = Gtk.Revealer(child=overlay, reveal_child=shown, visible=shown,
                                       transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.graph_area.connect("notify::child-revealed", self._on_folded)
        if graph:
            self.fold_btn = Gtk.Button(valign=Gtk.Align.CENTER)
            self.fold_btn.add_css_class("flat")
            self.fold_btn.add_css_class("fold")
            self.fold_btn.connect("clicked", self._on_fold)
            head.attach(self.fold_btn, 4, 0, 1, 1)
            self._show_fold(shown)
        else:  # the room of the button, so this card's number lines up with the others'
            head.attach(Gtk.Box(css_classes=["fold"]), 4, 0, 1, 1)
        self.details = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=4)
        for w in (head, self.graph_area, self.details):
            self.append(w)

    def _on_fold(self, _button):
        shown = not self.graph_area.get_reveal_child()
        self.graph_area.set_visible(True)
        self.graph_area.set_reveal_child(shown)
        self._show_fold(shown)
        others = [key for key in open_graphs() if key != self.key]
        save_setting("open_graphs", others + [self.key] if shown else others)

    def _on_folded(self, area, _pspec):
        if not area.get_reveal_child() and not area.get_child_revealed():
            area.set_visible(False)  # folded: it leaves no gap behind

    def _show_fold(self, shown):
        self.fold_btn.set_icon_name("pan-down-symbolic" if shown else "pan-end-symbolic")
        self.fold_btn.set_tooltip_text("Hide the graph" if shown else "Show the graph")

    def show_graph(self, series, top=100.0, scale=None):
        self.graph.show(series, top)
        self.scale.set_label(scale or "")
        self.scale.set_visible(bool(scale))

    def folded_height(self, width):
        """How tall the card is at this width with its graph folded, whether it is or not."""
        height = self.measure(Gtk.Orientation.VERTICAL, width)[1]
        if self.graph_area.get_visible():
            height -= self.graph_area.measure(Gtk.Orientation.VERTICAL, width)[1] + self.get_spacing()
        return height


class InfoRow(Gtk.Box):
    """A line in a card's details: a name with its value at the right, a note under them, and if asked a
    level bar across the bottom. The note has a line of its own, so that a longer value can't make it wrap."""

    def __init__(self, bar=False):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        line = Gtk.Box(spacing=12)
        self.title = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.value = SteadyLabel(xalign=1)
        self.value.add_css_class("numeric")
        line.append(self.title)
        line.append(self.value)
        self.note = SteadyNote()
        self.append(line)
        self.append(self.note)
        self.bar = None
        if bar:
            self.bar = Gtk.LevelBar(min_value=0, max_value=1, margin_top=3)
            self.bar.add_offset_value("low", 0.6)
            self.bar.add_offset_value("high", 0.85)
            self.bar.add_offset_value("full", 1.0)
            self.append(self.bar)

    def set(self, title, note="", value="", level=None):
        self.title.set_label(title)
        self.note.set_label(note or "")
        self.note.set_visible(bool(note))
        self.value.set_label(value or "")
        if self.bar is not None:
            self.bar.set_value(min(max(level or 0, 0), 1))


class Facts(Gtk.FlowBox):
    """Small readings side by side, each a caption over its value, wrapping onto more lines when the card
    is narrow."""

    # values as wide as each reading gets: with room for them from the start, none moves to another line later
    WIDEST = {"User": "100%", "System": "100%", "I/O wait": "100%", "Steal": "100%", "Clock": "9.99 GHz",
              "Load": "99.99", "Temperature": "100 °C", "Processes": "9,999", "Threads": "99,999",
              "Pressure": "Warning", "Router": "No answer", "Health": "100%", "Cycles": "9,999", "Power": "999.9 W"}

    def __init__(self):
        super().__init__(selection_mode=Gtk.SelectionMode.NONE, column_spacing=22, row_spacing=8,
                         min_children_per_line=2, max_children_per_line=8,
                         can_focus=False)  # nothing to do there: Tab goes past
        self.add_css_class("facts")
        self.keys, self.cells = [], []  # captions; (box, value label) for each

    def set(self, items):
        """items: (caption, value[, tooltip[, colour]]) for each reading, in order. A colour ("#rrggbb")
        puts a dot of it before the caption, to tell a StackBar's parts apart."""
        if [item[0] for item in items] != self.keys:
            while self.get_first_child():
                self.remove(self.get_first_child())
            self.keys, self.cells = [item[0] for item in items], []
            for item in items:
                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
                text = GLib.markup_escape_text(item[0])
                colour = item[3] if len(item) > 3 else None
                caption = Gtk.Label(xalign=0, use_markup=True,
                                    label=f'<span foreground="{colour}">●</span> {text}' if colour else text)
                caption.add_css_class("caption")
                caption.add_css_class("dim-label")
                value = SteadyLabel(xalign=0, widest=self.WIDEST.get(item[0], "1023.9 MB"))
                value.add_css_class("numeric")
                box.append(caption)
                box.append(value)
                self.append(box)
                self.cells.append((box, value))
        for (box, value), item in zip(self.cells, items):
            value.set_label(item[1])
            box.set_tooltip_text(item[2] if len(item) > 2 else None)
        self.set_visible(bool(items))


def hex_rgb(colour):
    """"#rrggbb" as cairo's (red, green, blue), each from 0 to 1."""
    return tuple(int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5))


# the colours of what memory holds, on the Memory card's bar and its legend
PART_COLOURS = {"App": "#7c5cff", "In use": "#7c5cff", "Wired": "#ed4a99", "Compressed": "#f5a524",
                "Cached files": "#20b8a5", "Cache": "#20b8a5"}


class StackBar(Gtk.DrawingArea):
    """A rounded bar split into coloured parts, such as what memory holds; what's left stays empty."""

    def __init__(self):
        super().__init__(content_height=10, hexpand=True)
        self.parts = []  # (share of the whole, "#rrggbb")
        self.set_draw_func(self._draw)

    def show(self, parts):
        self.parts = parts
        self.queue_draw()

    def _draw(self, area, cr, w, h):
        r = h / 2
        cr.arc(r, r, r, math.pi / 2, 3 * math.pi / 2)
        cr.arc(w - r, r, r, -math.pi / 2, math.pi / 2)
        cr.close_path()
        color = self.get_color()
        cr.set_source_rgba(color.red, color.green, color.blue, 0.12)  # the empty trough
        cr.fill_preserve()
        cr.clip()
        x = 0.0
        for share, colour in self.parts:
            width = min(max(share, 0), 1) * w
            cr.rectangle(x, 0, width, h)
            cr.set_source_rgb(*hex_rgb(colour))
            cr.fill()
            x += width


class RowList(Gtk.Box):
    """InfoRows for a list that changes, such as the disks or the network connections: rows are kept by
    key, so a row that stays only gets its new text."""

    def __init__(self, bar=False, spacing=10):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)
        self.bar = bar
        self.rows = {}

    def sync(self, items):
        """items: (key, title, note, value[, level]) for each row, in order."""
        keys = [item[0] for item in items]
        if keys != list(self.rows):
            while self.get_first_child():
                self.remove(self.get_first_child())
            self.rows = {key: self.rows.get(key) or InfoRow(self.bar) for key in keys}
            for row in self.rows.values():
                self.append(row)
        for key, *args in items:
            self.rows[key].set(*args)
        self.set_visible(bool(items))


CSS = b"""
.big-section { padding: 18px; }
.core-label { font-size: 0.8em; }
/* the dots that tell a graph's two lines apart, in their colours */
.series-a { color: #ed4a99; }
.series-b { color: #fa7a33; }

/* Glass: GTK has no backdrop blur, so the window gets a soft colourful backdrop and the cards are
   frosted panes on top of it. The window carries .pulse, plus .dark while the system is dark. */
window.pulse {
  background-color: #eceefb;
  background-image:
    radial-gradient(100% 100% at 0% 0%, rgba(255, 138, 190, 0.55), rgba(255, 138, 190, 0)),
    radial-gradient(100% 100% at 100% 0%, rgba(92, 172, 255, 0.55), rgba(92, 172, 255, 0)),
    radial-gradient(100% 100% at 0% 100%, rgba(150, 118, 255, 0.45), rgba(150, 118, 255, 0)),
    radial-gradient(100% 100% at 100% 100%, rgba(64, 210, 188, 0.40), rgba(64, 210, 188, 0)),
    radial-gradient(closest-side, rgba(255, 186, 140, 0.32), rgba(255, 186, 140, 0)),
    linear-gradient(160deg, #f5f1ff, #e7f0ff);
  /* each glow paints only its own box: far fewer pixels to redraw when there is no GPU */
  background-size: 70% 60%, 65% 60%, 60% 55%, 70% 60%, 90% 70%, 100% 100%;
  background-position: left top, right top, left bottom, right bottom, 50% 45%, center;
  background-repeat: no-repeat;
}
window.pulse.dark {
  background-color: #0e1022;
  background-image:
    radial-gradient(100% 100% at 0% 0%, rgba(124, 84, 255, 0.45), rgba(124, 84, 255, 0)),
    radial-gradient(100% 100% at 100% 0%, rgba(0, 144, 255, 0.32), rgba(0, 144, 255, 0)),
    radial-gradient(100% 100% at 0% 100%, rgba(255, 64, 156, 0.26), rgba(255, 64, 156, 0)),
    radial-gradient(100% 100% at 100% 100%, rgba(0, 196, 168, 0.24), rgba(0, 196, 168, 0)),
    radial-gradient(closest-side, rgba(104, 80, 255, 0.18), rgba(104, 80, 255, 0)),
    linear-gradient(160deg, #15162f, #0a0f1f);
}

.pulse .glass, .pulse .glass-list list.boxed-list {
  background-color: rgba(255, 255, 255, 0.42);
  background-image: linear-gradient(to bottom, rgba(255, 255, 255, 0.40), rgba(255, 255, 255, 0.02));
  border: 1px solid rgba(255, 255, 255, 0.75);
  border-radius: 20px;
  box-shadow: inset 0 1px rgba(255, 255, 255, 0.95), 0 12px 32px -10px rgba(52, 40, 130, 0.25),
              0 1px 3px rgba(52, 40, 130, 0.08);
}
.pulse.dark .glass, .pulse.dark .glass-list list.boxed-list {
  background-color: rgba(255, 255, 255, 0.06);
  background-image: linear-gradient(to bottom, rgba(255, 255, 255, 0.08), rgba(255, 255, 255, 0.01));
  border-color: rgba(255, 255, 255, 0.14);
  box-shadow: inset 0 1px rgba(255, 255, 255, 0.10), 0 12px 32px -10px rgba(0, 0, 0, 0.60),
              0 1px 3px rgba(0, 0, 0, 0.25);
}
.pulse .glass-list list.boxed-list > row { border-bottom-color: rgba(52, 40, 130, 0.08); }
.pulse.dark .glass-list list.boxed-list > row { border-bottom-color: rgba(255, 255, 255, 0.07); }
/* the end rows take the list's rounder corners, so their focus ring and hover stay inside it */
.pulse .glass-list list.boxed-list > row:first-child {
  border-top-left-radius: 20px;
  border-top-right-radius: 20px;
}
.pulse .glass-list list.boxed-list > row:last-child {
  border-bottom-left-radius: 20px;
  border-bottom-right-radius: 20px;
}

/* the Apps page's table: rows on the glass, not on a solid sheet */
.pulse columnview.apps-table, .pulse columnview.apps-table > listview,
.pulse columnview.apps-table > header { background-color: transparent; }
.pulse columnview.apps-table > header { border-bottom: 1px solid rgba(52, 40, 130, 0.10); }
.pulse.dark columnview.apps-table > header { border-bottom-color: rgba(255, 255, 255, 0.10); }
.pulse columnview.apps-table > listview > row { padding-top: 2px; padding-bottom: 2px; }
/* the button that folds a card's graph away */
.pulse button.fold, .pulse box.fold { min-width: 26px; min-height: 26px; padding: 0; }

/* the record button: red while recording */
.pulse button.record-btn:checked { color: #ff4f5e; }

/* the number columns sort the biggest first, so their arrow points down for it */
.pulse columnview.apps-table > header > button:not(:first-child) sort-indicator.ascending {
  -gtk-icon-source: -gtk-icontheme("pan-down-symbolic"); }
.pulse columnview.apps-table > header > button:not(:first-child) sort-indicator.descending {
  -gtk-icon-source: -gtk-icontheme("pan-up-symbolic"); }

/* dimmed text stays readable on the glass */
.pulse .dim-label, .pulse .dimmed, .pulse row label.subtitle { opacity: 0.75; }
/* the Specs page's rows: a small dimmed label above a value in full colour */
.pulse row.property label.title { opacity: 0.75; }
.pulse row.property label.subtitle { opacity: 1; }

/* level bars: a rounded see-through trough, and a fill that glows from cool to hot */
.pulse levelbar block { min-height: 8px; border-radius: 99px; }
.pulse flowboxchild levelbar block { min-height: 6px; }
.pulse levelbar block.empty {
  background-color: rgba(52, 40, 130, 0.09);
  box-shadow: inset 0 1px 2px rgba(52, 40, 130, 0.10);
}
.pulse.dark levelbar block.empty {
  background-color: rgba(255, 255, 255, 0.11);
  box-shadow: inset 0 1px 2px rgba(0, 0, 0, 0.30);
}
.pulse levelbar block.low {
  background-color: #4c7dff;
  background-image: linear-gradient(to right, #5b6cff, #33c4f2);
  box-shadow: 0 0 6px rgba(70, 140, 255, 0.45);
}
.pulse levelbar block.high {
  background-color: #f99b2c;
  background-image: linear-gradient(to right, #f7c33b, #fb7c34);
  box-shadow: 0 0 6px rgba(251, 140, 52, 0.45);
}
.pulse levelbar block.full {
  background-color: #f0364f;
  background-image: linear-gradient(to right, #ff6a6a, #e8235a);
  box-shadow: 0 0 6px rgba(240, 54, 90, 0.50);
}
"""


def spec_row(label, value, note=None):
    """A row of the Specs page: a small label above its value, and a note under the value if there is one."""
    row = Adw.ActionRow(title=GLib.markup_escape_text(label), subtitle=_row_text(value, note),
                        subtitle_selectable=True)
    row.add_css_class("property")
    return row


def _row_text(value, note):
    text = GLib.markup_escape_text(value)
    return text + (f"\n<span size='small' alpha='75%'>{GLib.markup_escape_text(note)}</span>" if note else "")


def merge_gdk_monitors(displays):
    """The displays, with what only the window system knows filled in: on Linux the mode in use and
    the screens no EDID told about (some drivers keep them), and the screen's size if still missing.
    Returns new dicts: runs on GTK's thread, with displays from the reading thread."""
    display = Gdk.Display.get_default()
    monitors = display.get_monitors() if display else None
    left = [monitors.get_item(i) for i in range(monitors.get_n_items())] if monitors else []
    out = [dict(d) for d in displays]

    def port(name):  # Wayland names connectors as the kernel does; X11 says "HDMI-1" for "HDMI-A-1"
        return re.sub(r"^HDMI-A-", "HDMI-", name or "")

    def same_size(d, m):
        return d.get("mm") and abs(d["mm"][0] - m.get_width_mm()) <= 10 and abs(d["mm"][1] - m.get_height_mm()) <= 10
    pairs = []
    for test in (lambda d, m: d.get("connector") and port(m.get_connector()) == port(d["connector"]),
                 lambda d, m: d.get("name") and m.get_model() == d["name"], same_size):
        for d in out:
            found = [m for m in left if test(d, m)] if all(d is not p[0] for p in pairs) else []
            if len(found) == 1:
                left.remove(found[0])
                pairs.append((d, found[0]))
    unpaired = [d for d in out if all(d is not p[0] for p in pairs)]
    if len(unpaired) == 1 and len(left) == 1:  # the last one of each: they must be the same screen
        pairs.append((unpaired[0], left.pop()))
    for d, m in pairs:
        geo = m.get_geometry()
        scale = m.get_scale() if hasattr(m, "get_scale") else m.get_scale_factor()
        if not IS_MAC:  # system_profiler already said, and macOS's GDK counts in points
            d["current"] = (round(geo.width * scale), round(geo.height * scale))
            if abs(scale - 1) > 0.01:
                d["looks_like"] = (geo.width, geo.height)
            rate = m.get_refresh_rate()  # mHz on Linux
            if rate:
                d["hz"] = rate / 1000
        if not d.get("mm") and min(m.get_width_mm(), m.get_height_mm()) >= 50:
            d["mm"] = (m.get_width_mm(), m.get_height_mm())
    if not IS_MAC and not displays:  # the kernel described none (some drivers don't): GTK's screens then
        for m in left:
            geo, scale = m.get_geometry(), m.get_scale() if hasattr(m, "get_scale") else m.get_scale_factor()
            out.append({"name": m.get_model(), "maker": m.get_manufacturer(), "connector": m.get_connector(),
                        "current": (round(geo.width * scale), round(geo.height * scale)),
                        "hz": m.get_refresh_rate() / 1000 or None,
                        "mm": (m.get_width_mm(), m.get_height_mm()) if min(m.get_width_mm(), m.get_height_mm()) >= 50
                        else None})
    return out


class SpecsPage(Adw.BreakpointBin):
    """The Specs page: what the computer is made of, read in the background the first time it shows."""

    def __init__(self, toasts):
        super().__init__(width_request=360, height_request=200)  # a breakpoint bin needs its smallest size
        self.toasts = toasts
        self.specs = None  # as shown, with the window system's display details
        self.reading = False
        self.disk_speed = None
        self.scroller = Gtk.ScrolledWindow(vexpand=True)
        self.set_child(self.scroller)
        clamp = Adw.Clamp(maximum_size=1100, tightening_threshold=800, unit=TEXT_UNIT)
        self.root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                            margin_top=18, margin_bottom=18, margin_start=18, margin_end=18)
        clamp.set_child(self.root)
        self.scroller.set_child(clamp)

        hero = Gtk.Box(spacing=6)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        self.title = Gtk.Label(label="This computer", xalign=0, wrap=True)
        self.title.add_css_class("title-2")
        self.subtitle = Gtk.Label(label="Reading its hardware…", xalign=0, wrap=True)
        self.subtitle.add_css_class("dim-label")
        text.append(self.title)
        text.append(self.subtitle)
        hero.append(text)
        self.refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Read again",
                                      valign=Gtk.Align.CENTER)
        self.refresh_btn.add_css_class("flat")
        self.refresh_btn.connect("clicked", lambda *_: self.load(again=True))
        self.copy_btn = Gtk.Button(child=Adw.ButtonContent(icon_name="edit-copy-symbolic", label="Copy"),
                                   tooltip_text="Copy every spec as text", valign=Gtk.Align.CENTER,
                                   sensitive=False)
        self.copy_btn.connect("clicked", self._copy)
        hero.append(self.refresh_btn)
        hero.append(self.copy_btn)
        self.root.append(hero)
        # the sections in two columns side by side, or the second under the first when the page is narrow
        self.columns = Gtk.Box(spacing=18, homogeneous=True)
        self.halves = [Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18) for _ in range(2)]
        for half in self.halves:
            self.columns.append(half)
        self.root.append(self.columns)
        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.new_length(
            Adw.BreakpointConditionLengthType.MAX_WIDTH, 700, TEXT_UNIT))
        narrow.add_setter(self.columns, "orientation", Gtk.Orientation.VERTICAL)
        narrow.add_setter(self.columns, "homogeneous", False)  # or the first half gets the second's height
        self.add_breakpoint(narrow)
        self.storage = None

        # the speed test's row: it moves into each new Storage group
        self.speed_row = Adw.ActionRow(title="Speed test", subtitle_selectable=True)
        self.speed_row.add_css_class("property")
        self.speed_btn = Gtk.Button(label="Test", valign=Gtk.Align.CENTER,
                                    tooltip_text="Writes a 2 GB file, reads it back, then deletes it")
        self.speed_btn.connect("clicked", self._test_speed)
        self.speed_row.add_suffix(self.speed_btn)
        self._show_speed(None, None)

    def load(self, again=False):
        if self.reading or (self.specs and not again):
            return
        self.reading = True
        self.refresh_btn.set_sensitive(False)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            specs = gather_specs(lambda part: GLib.idle_add(self._show, part, False))
        except Exception as e:  # never leave the page reading forever
            print("Pulse specs error:", e, file=sys.stderr)
            specs = {}
        GLib.idle_add(self._show, specs, True)

    def _show(self, specs, done):
        displays = specs.get("displays") or []
        specs = dict(specs, displays=_safe("screens' modes", lambda: merge_gdk_monitors(displays), displays))
        if done:
            self.reading = False
            self.refresh_btn.set_sensitive(True)
        self.specs = specs
        self.title.set_label(spec_title(specs))
        self.subtitle.set_label(spec_subtitle(specs))
        self.copy_btn.set_sensitive(True)
        adjustment = self.scroller.get_vadjustment()
        scroll = adjustment.get_value()
        if self.storage:
            self.storage.remove(self.speed_row)
        for half in self.halves:
            while half.get_first_child():
                half.remove(half.get_first_child())
        sections = spec_sections(specs)
        for i, (title, rows) in enumerate(sections):
            group = Adw.PreferencesGroup(title=title)
            group.add_css_class("glass-list")
            for label, value, note in rows:
                group.add(spec_row(label, value, note))
            if title == "Storage":
                group.add(self.speed_row)
                self.storage = group
            self.halves[0 if i < (len(sections) + 1) // 2 else 1].append(group)
        GLib.idle_add(adjustment.set_value, scroll)  # once the new rows have their sizes
        return False

    def _copy(self, *_):
        self.get_clipboard().set(specs_text(dict(self.specs, disk_speed=self.disk_speed)))
        self.toasts.add_toast(Adw.Toast(title="Specs copied", timeout=2))

    def _test_speed(self, btn):
        btn.set_sensitive(False)
        btn.set_label("Testing…")
        self.speed_row.set_subtitle(_row_text("Testing…", "Writing and reading a 2 GB file"))
        threading.Thread(target=self._speed_worker, daemon=True).start()

    def _speed_worker(self):
        try:
            result, error = disk_speed_test(speed_test_folder()), None
        except Exception as e:  # always give the button back
            result, error = None, getattr(e, "strerror", None) or str(e)
        GLib.idle_add(self._show_speed, result, error)

    def _show_speed(self, result, error):
        if result:
            self.disk_speed = result
            read, write = result
            self.speed_row.set_subtitle(_row_text(f"Read {format_size(read)}/s · Write {format_size(write)}/s",
                                                  "Measured on the disk with your home folder"))
        elif error:
            self.speed_row.set_subtitle(_row_text("Couldn't test", error))
        else:
            self.speed_row.set_subtitle(_row_text("Not measured yet", "Writes and reads a 2 GB file on the disk "
                                                  "with your home folder, then deletes it"))
        self.speed_btn.set_sensitive(True)
        self.speed_btn.set_label("Test again" if self.disk_speed else "Test")
        return False


# ---------------------------------------------------------------- main window
def load_settings():
    """Pulse's saved settings, or {} when it has none yet or the file is damaged."""
    try:
        with open(SETTINGS_FILE) as f:
            settings = json.load(f)
    except (OSError, ValueError):
        return {}
    return settings if isinstance(settings, dict) else {}


def save_setting(key, value):
    settings = load_settings()
    settings[key] = value
    try:
        os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
        with open(SETTINGS_FILE + ".tmp", "w") as f:
            json.dump(settings, f)
        os.replace(SETTINGS_FILE + ".tmp", SETTINGS_FILE)
    except OSError:
        pass  # a home folder Pulse can't write to: the setting just isn't kept


def saved_zoom():
    zoom = load_settings().get("zoom")
    if isinstance(zoom, bool) or not isinstance(zoom, (int, float)) or not math.isfinite(zoom):
        return 1.0
    return min(max(zoom, ZOOM_LEVELS[0]), ZOOM_LEVELS[-1])


class ZoomLayout(Gtk.LayoutManager):
    """Lays out its widget's child scaled by `zoom`, the way a web browser zooms a page: text, icons,
    graphs and spacing alike. The child gets the space divided by the zoom, so it arranges itself
    as it would in a window that much smaller or larger."""

    def __init__(self, zoom):
        super().__init__()
        self.zoom = zoom

    def do_measure(self, widget, orientation, for_size):
        child = widget.get_first_child()
        if child is None or not child.should_layout():
            return 0, 0, -1, -1
        inner = for_size if for_size < 0 else math.floor(for_size / self.zoom)
        least, natural, _, _ = child.measure(orientation, inner)
        return math.ceil(least * self.zoom), math.ceil(natural * self.zoom), -1, -1

    def do_allocate(self, widget, width, height, baseline):
        child = widget.get_first_child()
        if child is None or not child.should_layout():
            return
        zoom = self.zoom
        # rounding must not leave the child a pixel short of its smallest size
        w = max(math.floor(width / zoom + 1e-6), child.measure(Gtk.Orientation.HORIZONTAL, -1)[0])
        h = max(math.floor(height / zoom + 1e-6), child.measure(Gtk.Orientation.VERTICAL, w)[0])
        child.allocate(w, h, -1, None if zoom == 1 else Gsk.Transform.new().scale(zoom, zoom))


class Worker:
    """Readings too slow for the window's second, such as those that run a command: a thread of their
    own takes each as often as it's worth, and the window shows the latest. It only reads; it never
    touches the window."""

    def __init__(self):
        self.latest = {}  # name -> the latest reading, once taken
        self.jobs = []
        self.showing = {"live"}  # the page on screen: some readings are only worth taking for it
        self.settled = threading.Event()  # set once the first readings are in
        self._wake = threading.Event()

    def add(self, name, every, read, page=None, after=0):
        """Take read() every so many seconds, or only while page is on screen; the first time after so many."""
        self.jobs.append({"name": name, "every": every, "read": read, "page": page,
                          "due": time.monotonic() + after, "failed": False})

    def start(self):
        threading.Thread(target=self._run, name="pulse-worker", daemon=True).start()

    def show(self, page):
        """Say which page is on screen, so that its readings start at once."""
        self.showing = {page}
        self._wake.set()

    def _run(self):
        while True:
            for job in self.jobs:
                if job["due"] > time.monotonic() or (job["page"] and job["page"] not in self.showing):
                    continue
                try:
                    self.latest[job["name"]] = job["read"]()
                except Exception as e:  # each comes from a different place, with its own surprises
                    if not job["failed"]:  # once is enough to tell
                        print(f"Pulse: couldn't read the {job['name']}: {e!r}", file=sys.stderr)
                    job["failed"] = True
                    self.latest[job["name"]] = None
                job["due"] = time.monotonic() + job["every"]
            self.settled.set()
            self._wake.wait(0.5)
            self._wake.clear()


class AppTraffic:
    """Each app's network traffic on a Mac, from nettop: {pid: (bytes/s received, sent)}. nettop counts
    since each app opened its connections, so the speeds come from two readings' difference."""

    def __init__(self):
        self.prev = (None, {})

    def read(self):
        now, totals = time.monotonic(), {}
        text = _run("/usr/bin/nettop", "-P", "-L", "1", "-x", "-J", "bytes_in,bytes_out", timeout=10)
        for line in text.splitlines()[1:]:
            fields = line.split(",")  # "Google Chrome H.1234,5678,910,"
            if len(fields) < 3:
                continue
            pid, received, sent = fields[0].rpartition(".")[2], fields[1], fields[2]
            if pid.isdigit() and received.isdigit() and sent.isdigit():
                totals[int(pid)] = (int(received), int(sent))
        then, before = self.prev
        self.prev = (now, totals)
        if then is None:
            return {}
        dt = max(now - then, 1e-3)
        return {pid: (max(r - before[pid][0], 0) / dt, max(s - before[pid][1], 0) / dt)
                for pid, (r, s) in totals.items() if pid in before}


class Sampler:
    """Takes the readings once a second, works out rates from how much each counter grew since the last
    time, and keeps the last hour of the graphed ones."""

    GRAPHED = ("cpu", "mem", "gpu", "net_in", "net_out", "disk_read", "disk_write", "battery")

    def __init__(self):
        self.history = {key: deque([None] * HISTORY, maxlen=HISTORY) for key in self.GRAPHED}
        self.apps_shown = False  # whether the Apps page shows: then each process's disk traffic is read too
        self.prev = self._counters()
        self.space = (-math.inf, [])  # (when read, each volume's space): read every few seconds
        self.net_session = [0.0, 0.0]  # bytes received and sent since Pulse started
        self.worker = worker = Worker()
        worker.add("addresses", 5, read_addresses)
        worker.add("router", 15, read_gateway)
        # only the router is asked, and only while the Live page shows; a silent one takes a second, so it
        # isn't among the first readings, which the window waits for
        worker.add("ping", 5, lambda: ping_ms(worker.latest["router"][0]) if worker.latest.get("router") else None,
                   page="live", after=1)
        worker.add("wifi", 3, read_wifi, page="live")
        worker.add("link speeds", 30, lambda: read_link_speeds(self.prev["net"]))
        worker.add("graphics", 1 if IS_MAC else 2, read_gpus)  # Linux's may look through every app's files
        worker.add("sensors", 5, read_sensors)  # some take tens of ms, as Apple silicon's
        worker.add("battery", 10, read_battery)
        if IS_MAC:
            worker.add("port names", 60, mac_port_names)
            worker.add("app network", 2, AppTraffic().read, page="apps")
        worker.start()

    def _counters(self):
        return {"time": time.monotonic(), "cpu": read_cpu_times(), "net": read_interfaces(),
                "procs": read_processes(io=self.apps_shown), "swap": _safe("swap traffic", read_swap_bytes, (0, 0)),
                "disks": _safe("disk traffic", read_disk_io, {})}

    def read(self):
        """This second's readings, as a dict."""
        cur, prev = self._counters(), self.prev
        self.prev = cur
        dt = max(cur["time"] - prev["time"], 1e-3)
        s = {"time": time.time(), "dt": dt}

        usages = []
        for (pi, pt, *_), (ci, ct, *_) in zip(prev["cpu"], cur["cpu"]):
            total = ct - pt
            usages.append(0.0 if total <= 0 else 100 * (1 - (ci - pi) / total))
        s["cpu"], s["cores"] = usages[0], usages[1:]
        # where the time went: running apps (user), the kernel (system), waiting for disks, or taken by the
        # host of this virtual machine (steal)
        a, b = prev["cpu"][0], cur["cpu"][0]
        span = max(b[1] - a[1], 1)
        s["cpu_user"], s["cpu_system"], s["cpu_iowait"], s["cpu_steal"] = (
            max(b[i] - a[i], 0) * 100 / span for i in (2, 3, 4, 5))
        s["clock"] = read_cpu_clock()
        s["load"] = read_load()
        s["tasks"] = read_task_counts()

        mi = read_meminfo()
        s["mem_total"] = total = mi.get("MemTotal", 1)
        s["mem_used"] = total - mi.get("MemAvailable", 0)
        s["mem"] = 100 * s["mem_used"] / total
        s["swap_total"] = mi.get("SwapTotal", 0)
        s["swap_used"] = s["swap_total"] - mi.get("SwapFree", 0)
        s["mem_parts"] = memory_parts(mi)
        s["mem_free"] = max(total - sum(part[1] for part in s["mem_parts"]), 0)
        s["pressure"] = _safe("memory pressure", read_memory_pressure, None)
        s["swap_in"], s["swap_out"] = (max(c - p, 0) / dt for p, c in zip(prev["swap"], cur["swap"]))

        nets = {}
        for name, (rx, tx, kind) in cur["net"].items():
            old = prev["net"].get(name)
            nets[name] = {"kind": kind, "in": max(rx - old[0], 0) / dt if old else 0.0,
                          "out": max(tx - old[1], 0) / dt if old else 0.0}
        s["counted"] = counted = hardware_ifaces(cur["net"])
        s["nets"] = nets
        s["net_in"] = sum(nets[n]["in"] for n in counted)
        s["net_out"] = sum(nets[n]["out"] for n in counted)
        self.net_session[0] += s["net_in"] * dt
        self.net_session[1] += s["net_out"] * dt
        s["net_session"] = tuple(self.net_session)
        latest = self.worker.latest
        s["addresses"] = latest.get("addresses") or {}
        s["router"] = latest.get("router")
        # ms; None: no answer; False: no ping command; "asking" until the first answer
        s["ping"] = latest["ping"] if "ping" in latest else "asking"
        s["wifi"] = latest.get("wifi")
        s["link_speeds"] = latest.get("link speeds") or {}
        s["port_names"] = latest.get("port names") or {}
        s["gpus"] = latest.get("graphics") or []
        s["gpu"] = max((g["busy"] for g in s["gpus"]), default=None)  # the busiest's, for the graph
        s["sensors"] = latest.get("sensors") or {}
        s["temp"] = s["sensors"].get("cpu")
        s["battery_info"] = latest.get("battery")
        s["battery"] = s["battery_info"] and s["battery_info"]["percent"]

        disks = {}
        for name, (read, written, busy) in cur["disks"].items():
            old = prev["disks"].get(name)
            disks[name] = {"read": max(read - old[0], 0) / dt if old else 0.0,
                           "write": max(written - old[1], 0) / dt if old else 0.0,
                           # ms busy in the last second's 1000: a share, as iostat's %util
                           "busy": min(max(busy - old[2], 0) / (10 * dt), 100) if old and busy is not None else None}
        s["disks"] = disks
        s["disk_read"] = sum(d["read"] for d in disks.values())
        s["disk_write"] = sum(d["write"] for d in disks.values())
        if cur["time"] - self.space[0] >= 5:
            self.space = (cur["time"], _safe("volumes", read_volumes, [])
                          or _safe("disk space", disk_path_volume, []))
        s["volumes"] = self.space[1]
        s["uptime"] = read_uptime()

        # each process: its share of the whole processor since the last reading, and its disk traffic
        ncores = max(len(usages) - 1, 1)
        procs = []
        for pid, (name, ticks, memory, threads, read, written) in cur["procs"].items():
            old = prev["procs"].get(pid)
            same = old is not None and old[0] == name  # not a new process given an old one's pid
            disk = None
            if read is not None and same and old[4] is not None:
                disk = (max(read - old[4], 0) + max(written - old[5], 0)) / dt
            procs.append((pid, name, 100 * (max(ticks - old[1], 0) / CLK) / dt / ncores if same else 0.0,
                          memory, threads, disk))
        s["procs"] = procs
        s["app_net"] = self.worker.latest.get("app network") or {}

        for key in self.GRAPHED:
            self.history[key].append(s[key])
        return s


MAC_FILES_PRIVACY = "x-apple.systempreferences:com.apple.preference.security?Privacy_FilesAndFolders"


def record_folder():
    """Where recordings go: a Pulse folder in Documents."""
    documents = (GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOCUMENTS)
                 or os.path.join(GLib.get_home_dir(), "Documents"))
    return os.path.join(documents, "Pulse")


def _cell(value, digits=0):
    return "" if value is None else f"{value:.{digits}f}"


# what a recording keeps of each second's readings: (column heading, the cell); plain numbers, so a
# spreadsheet can chart them
RECORD_COLUMNS = (
    ("Time", lambda s: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(s["time"]))),
    ("CPU %", lambda s: _cell(s["cpu"], 1)),
    ("Memory %", lambda s: _cell(s["mem"], 1)),
    ("Memory in use (bytes)", lambda s: _cell(s["mem_used"])),
    ("Swap in use (bytes)", lambda s: _cell(s["swap_used"])),
    ("GPU %", lambda s: _cell(s["gpu"], 1)),
    ("Received (bytes/s)", lambda s: _cell(s["net_in"])),
    ("Sent (bytes/s)", lambda s: _cell(s["net_out"])),
    ("Disk read (bytes/s)", lambda s: _cell(s["disk_read"])),
    ("Disk written (bytes/s)", lambda s: _cell(s["disk_write"])),
    ("Load (1 min)", lambda s: _cell(s["load"] and s["load"][0], 2)),
    ("Processor temperature (C)", lambda s: _cell(s["temp"], 1)),
    ("Battery %", lambda s: _cell(s["battery"])),
)


class Recorder:
    """Writes each second's main readings to a CSV file, one row a second. Each row is written out at
    once, so a recording keeps everything up to the moment Pulse quits, however it quits."""

    def __init__(self):
        self.file = None

    def start(self):
        """Open a new file in record_folder(); OSError says why it couldn't."""
        folder = record_folder()
        os.makedirs(folder, exist_ok=True)
        name = time.strftime("Pulse %Y-%m-%d %H.%M.%S")
        for n in itertools.count(1):
            self.path = os.path.join(folder, f"{name}.csv" if n == 1 else f"{name} ({n}).csv")
            try:
                self.file = open(self.path, "x", newline="", encoding="utf-8")  # never over another file
                break
            except FileExistsError:
                continue
        try:
            self.writer = csv.writer(self.file)
            self.writer.writerow([heading for heading, _ in RECORD_COLUMNS])
            self.file.flush()
        except OSError:  # a full disk, say: no recording at all, rather than one that can't be written
            self.stop()
            try:
                os.remove(self.path)
            except OSError:
                pass
            raise
        self.started = time.monotonic()

    def write(self, s):
        self.writer.writerow([cell(s) for _, cell in RECORD_COLUMNS])
        self.file.flush()

    def stop(self):
        """Close the file: (its path, how many seconds it recorded)."""
        try:
            self.file.close()
        except OSError:
            pass
        self.file = None
        return self.path, time.monotonic() - getattr(self, "started", time.monotonic())


def reveal(path):
    """Show a file in Finder, or in the file manager."""
    if IS_MAC:
        subprocess.Popen(["/usr/bin/open", "-R", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return

    def done(launcher, result):
        try:
            launcher.open_containing_folder_finish(result)
        except GLib.Error:  # no file manager answers: open the folder in whatever opens folders
            try:
                Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(os.path.dirname(path)).get_uri(), None)
            except GLib.Error:
                pass  # nothing opens folders here
    Gtk.FileLauncher(file=Gio.File.new_for_path(path)).open_containing_folder(None, None, done)


class LivePage(Adw.BreakpointBin):
    """The Live page: a card for each part of the computer with its reading now and a graph of the last
    minute, 10 minutes or hour, then the battery and the sensors. The cards stand in up to three columns,
    as many as the page has room for."""

    COLUMN = 375  # the narrowest a column gets
    WIDEST = 1500  # the widest the page gets
    GAP, EDGE = 14, 18  # between the cards, and around them

    def __init__(self):
        super().__init__(width_request=360, height_request=200)  # a breakpoint bin needs its smallest size
        clamp = Adw.Clamp(maximum_size=self.WIDEST, tightening_threshold=self.WIDEST, unit=TEXT_UNIT)
        self.root = root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=self.GAP, margin_top=self.EDGE,
                                   margin_bottom=self.EDGE, margin_start=self.EDGE, margin_end=self.EDGE)
        clamp.set_child(root)
        self.scroller = Gtk.ScrolledWindow(child=clamp)
        self.set_child(self.scroller)
        self.history = None
        self.os_name = read_os_name()
        self.cpu_model = read_cpu_model()
        kinds = _safe("kinds of core", read_core_kinds, None)
        self.core_kinds = kinds if kinds and None not in kinds else None  # "P" or "E" for each, if hybrid
        self.smt = _safe("threads per core", read_smt, False)
        self.saw_steal = False

        # --- hero: the computer's name, its system and uptime; and how far back the graphs go
        hero = Gtk.Box(spacing=12)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        host = Gtk.Label(label=socket.gethostname(), xalign=0, ellipsize=Pango.EllipsizeMode.END)
        host.add_css_class("title-2")
        self.info = Gtk.Label(xalign=0, wrap=True)
        self.info.add_css_class("dim-label")
        text.append(host)
        text.append(self.info)
        hero.append(text)
        saved = load_settings().get("range")
        self.range = saved if saved in GRAPH_RANGES else 60
        ranges = Gtk.Box(valign=Gtk.Align.CENTER, tooltip_text="How far back the graphs go")
        ranges.add_css_class("linked")
        first = None
        for seconds, label in GRAPH_RANGES.items():
            button = Gtk.ToggleButton(label=label, active=seconds == self.range)
            button.set_group(first)
            first = first or button
            button.connect("toggled", self._on_range, seconds)
            ranges.append(button)
        hero.append(ranges)
        root.append(hero)

        # --- processor: its use over time, where the time goes, then each core's use now
        self.cpu = ResourceCard("Processor", "computer-symbolic", key="cpu")
        self.cpu_facts = Facts()
        self.cores_flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE,
                                      max_children_per_line=8, min_children_per_line=4,
                                      column_spacing=10, row_spacing=6, homogeneous=True, can_focus=False)
        self.cores_note = Gtk.Label(label="P: performance cores, for heavy work.  E: efficiency cores, "
                                          "for light work on little power.",
                                    xalign=0, wrap=True, visible=bool(self.core_kinds))
        self.cores_note.add_css_class("caption")
        self.cores_note.add_css_class("dim-label")
        for w in (self.cpu_facts, self.cores_flow, self.cores_note):
            self.cpu.details.append(w)
        self.core_bars = []

        # --- memory: what it holds and how short it is, with swap under it
        self.mem = ResourceCard("Memory", "media-flash-symbolic", key="mem")
        self.mem_bar = StackBar()
        self.mem_facts = Facts()
        self.swap = InfoRow(bar=True)
        self.swap.set_tooltip_text("Swap is disk space for memory that apps haven't used lately: out is what's "
                                   "written to it now, and in what's read back. Writing out all the time means "
                                   "memory is short.")
        for w in (self.mem_bar, self.mem_facts, self.swap):
            self.mem.details.append(w)

        # --- graphics: where a GPU tells how busy it is
        self.gpu = ResourceCard("Graphics", "video-display-symbolic", key="gpu")
        self.gpu_facts = Facts()
        self.gpu_rows = RowList()
        for w in (self.gpu_facts, self.gpu_rows):
            self.gpu.details.append(w)
        self.gpu.set_visible(False)

        # --- network: received and sent, then each connection
        self.net = ResourceCard("Network", "network-transmit-receive-symbolic", values=2, key="net",
                                widest=("↓ 1023.9 MB/s", "↑ 1023.9 MB/s"))
        self.net.sub.set_label("Received ↓ and sent ↑")
        self.net_facts = Facts()
        self.net_rows = RowList()
        for w in (self.net_facts, self.net_rows):
            self.net.details.append(w)

        # --- disks: how fast they read and write, each disk, then each volume's space
        self.disk = ResourceCard("Disks", "drive-harddisk-symbolic", values=2, key="disk",
                                 widest=("R 1023.9 MB/s", "W 1023.9 MB/s"))
        self.disk_rows = RowList()
        space = Gtk.Label(label="Space", xalign=0, margin_top=6)
        space.add_css_class("heading")
        self.volumes = RowList(bar=True)
        for w in (self.disk_rows, space, self.volumes):
            self.disk.details.append(w)

        # --- battery: its charge over time, and how it is doing
        self.battery = ResourceCard("Battery", "battery-symbolic", key="battery")
        self.battery_facts = Facts()
        self.battery.details.append(self.battery_facts)
        self.battery.set_visible(False)

        # --- sensors: temperatures, fans and power draw
        self.sensors = ResourceCard("Sensors", "pulse-temperature-symbolic", graph=False, widest=("100 °C",))
        self.sensor_rows = RowList()
        self.sensors.details.append(self.sensor_rows)
        self.sensors.set_visible(False)

        # --- the cards in their columns: each is a box of its own, so Tab goes down one, then the next
        self.cards = (self.cpu, self.mem, self.gpu, self.net, self.disk, self.battery, self.sensors)
        self.columns = [Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=self.GAP) for _ in range(3)]
        self.side_by_side = Gtk.Grid(column_spacing=self.GAP, column_homogeneous=True)
        self.side_by_side.attach(self.columns[0], 0, 0, 1, 1)
        root.append(self.side_by_side)
        for card in self.cards:
            self.columns[0].append(card)
        self.count, self.arranged = 1, None  # how many columns; what the cards were last arranged for
        fits = {}
        for count in (2, 3):  # the last one that fits is taken
            fits[count] = Adw.Breakpoint.new(Adw.BreakpointCondition.new_length(
                Adw.BreakpointConditionLengthType.MIN_WIDTH, self._width_for(count), TEXT_UNIT))
            self.add_breakpoint(fits[count])
        self.connect("notify::current-breakpoint", lambda *_: self._arrange(
            next((count for count in fits if fits[count] == self.get_current_breakpoint()), 1)))

    def _width_for(self, count):
        """The width this many columns need."""
        return count * self.COLUMN + (count - 1) * self.GAP + 2 * self.EDGE

    def _arrange(self, count):
        """Stand the cards in this many columns, in order down each, cut where the tallest column comes out
        shortest. Only another number of columns or another set of cards moves them: a number, a row or an
        opened graph makes a card taller, but never moves one while you look at it."""
        self.count = count
        now = count, [card for card in self.cards if card.get_visible()]
        if now == self.arranged:
            return
        self.arranged = now
        heights = [card.folded_height(text_px(self.COLUMN)) + self.GAP if card.get_visible() else 0
                   for card in self.cards]

        def split(cuts):
            ends = (0, *cuts, len(heights))
            return [slice(*pair) for pair in zip(ends, ends[1:])]

        # of every way to cut the row of cards: the tallest column counts first, then the next
        best = min(map(split, itertools.combinations(range(1, len(heights)), count - 1)),
                   key=lambda parts: sorted((sum(heights[part]) for part in parts), reverse=True))
        for column in self.columns[1:]:
            if column.get_parent():
                self.side_by_side.remove(column)  # a hidden one would still take its share of the width
        for i, column in enumerate(self.columns[:count]):
            if i:
                self.side_by_side.attach(column, i, 0, 1, 1)
            for card in self.cards[best[i]]:
                card.get_parent().remove(card)
                column.append(card)

    def height_at(self, width):
        """How tall the whole page is when it is this wide."""
        count = self.count
        self._arrange(next((n for n in (3, 2) if width >= text_px(self._width_for(n))), 1))
        height = self.root.measure(Gtk.Orientation.VERTICAL, min(math.floor(width), text_px(self.WIDEST)))[1]
        self._arrange(count)
        return height

    def _core_names(self, n, kinds):
        """Each core's bar's label and tooltip: 1, 2…, or P1, P2… and E1, E2… on processors with two kinds of
        core."""
        if not kinds:
            word = "Thread" if self.smt else "Core"
            return [(f"{i + 1}", f"{word} {i + 1}") for i in range(n)]
        seen, names = {"P": 0, "E": 0}, []
        for kind in kinds:
            seen[kind] += 1
            names.append((f"{kind}{seen[kind]}",
                          f"{'Performance' if kind == 'P' else 'Efficiency'} {'thread' if self.smt else 'core'} "
                          f"{seen[kind]}"))
        return names

    def _cpu_facts(self, s, ncores):
        """The Processor card's small readings: where the time goes, the load, and how much is running."""
        facts = [("User", f"{s['cpu_user']:.0f}%", "Time spent running apps"),
                 ("System", f"{s['cpu_system']:.0f}%", "Time spent in the system's kernel, working for apps "
                                                        "and devices")]
        if not IS_MAC:  # macOS doesn't count these
            facts.append(("I/O wait", f"{s['cpu_iowait']:.0f}%",
                          "Time idle while waiting for a disk: high when the disks hold everything up"))
            self.saw_steal = self.saw_steal or s["cpu_steal"] >= 0.5
            if self.saw_steal:
                facts.append(("Steal", f"{s['cpu_steal']:.0f}%",
                              "Time the host of this virtual machine gave to its other work"))
        if s["clock"]:
            average, fastest = s["clock"]
            facts.append(("Clock", format_ghz(average),
                          f"The cores' average speed now; the fastest is at {format_ghz(fastest)}"))
        if s["load"]:
            one, five, fifteen = s["load"]
            facts.append(("Load", f"{one:.2f}",
                          f"Tasks running or waiting for a core, on average: {one:.2f} over the last minute, "
                          f"{five:.2f} over 5 minutes and {fifteen:.2f} over 15. More than {ncores} means some "
                          "had to wait."))
        if s["temp"] is not None:
            facts.append(("Temperature", f"{s['temp']:.0f} °C", "The processor's hottest sensor"))
        procs, threads = s["tasks"] or (None, None)
        if procs:
            facts.append(("Processes", f"{procs:,}"))
        if threads:
            facts.append(("Threads", f"{threads:,}"))
        return facts

    def _show_battery(self, bat):
        self.battery.set_visible(bool(bat))
        if not bat:
            return
        self.battery.values[0].set_label(f"{bat['percent']}%")
        left = bat.get("time_left")
        self.battery.sub.set_label({
            "Charging": "Charging" + (f", full in {format_duration(left)}" if left else ""),
            "Discharging": "On battery" + (f", {format_duration(left)} left" if left else ""),
            "Full": "Fully charged", "Not charging": "Plugged in, not charging"}.get(bat["status"], bat["status"]))
        facts = []
        if bat.get("health"):
            facts.append(("Health", f"{bat['health']:.0f}%", "How much charge it holds now, against when it was new"))
        if bat.get("cycles"):
            facts.append(("Cycles", f"{bat['cycles']:,}", "How many times it has been used up and charged again, "
                                                            "in all"))
        if bat.get("watts"):
            facts.append(("Power", f"{bat['watts']:.1f} W",
                          "Going in" if bat["status"] == "Charging" else "Going out, to run the computer"))
        if bat.get("temp"):
            facts.append(("Temperature", f"{bat['temp']:.0f} °C"))
        self.battery_facts.set(facts)

    def _show_sensors(self, sensors):
        rows = [(f"temp {i}", title, note, f"{temp:.0f} °C")
                for i, (title, temp, note) in enumerate(sensors.get("temps", []))]
        for i, (title, rpm, slowest, fastest) in enumerate(sensors.get("fans", [])):
            span = (f"from {slowest:,.0f} to {fastest:,.0f} RPM" if slowest is not None and fastest
                    else f"up to {fastest:,.0f} RPM" if fastest else "")
            rows.append((f"fan {i}", title, span, "Stopped" if rpm == 0 else f"{rpm:,.0f} RPM"))
        rows += [(f"power {i}", title, note, f"{watts:.1f} W")
                 for i, (title, watts, note) in enumerate(sensors.get("power", []))]
        thermal = sensors.get("thermal")
        self.sensors.set_visible(bool(rows or thermal))
        self.sensor_rows.sync(rows)
        cpu = sensors.get("cpu")
        self.sensors.values[0].set_label(f"{cpu:.0f} °C" if cpu is not None else "")
        if thermal:
            self.sensors.sub.set_label(f"macOS's thermal state: {thermal}" + (
                ", so it slows the processor down to cool it" if thermal in ("Serious", "Critical") else ""))
        else:
            self.sensors.sub.set_label("Temperatures, fans and power")

    @staticmethod
    def _gpu_facts(gpu):
        facts = []
        if gpu.get("memory") is not None and gpu.get("memory_total"):
            facts.append(("Memory", f"{human_bytes(gpu['memory'])} of {human_bytes(gpu['memory_total'])}",
                          "The graphics card's own memory in use"))
        elif gpu.get("memory") is not None:
            facts.append(("Memory", human_bytes(gpu["memory"]),
                          "Memory the GPU is using now. It shares memory with the processor, so this is part "
                          "of the Memory card's"))
        if gpu.get("temp"):
            facts.append(("Temperature", f"{gpu['temp']:.0f} °C"))
        if gpu.get("power"):
            facts.append(("Power", f"{gpu['power']:.0f} W"))
        return facts

    @staticmethod
    def _net_facts(s):
        note = "Since Pulse started, over the network hardware (Wi-Fi and Ethernet)"
        facts = [("Received", human_bytes(s["net_session"][0]), note), ("Sent", human_bytes(s["net_session"][1]), note)]
        ping, router = s["ping"], s["router"]
        if router and ping is not False:
            text = ("…" if ping == "asking" else "No answer" if ping is None
                    else f"{ping:.0f} ms" if ping >= 10 else f"{ping:.1f} ms")
            facts.append(("Router", text, f"How long your router ({router[0]}) takes to answer a ping. Pulse asks "
                                          "only the router, nothing on the internet, every 5 seconds while this "
                                          "page shows."))
        return facts

    @staticmethod
    def _net_rows(s):
        """A row for each connection that has an address: what it is, the address, the Wi-Fi signal or
        Ethernet speed, and its traffic now."""
        wifi, rows = s["wifi"], []
        order = {"wifi": 0, "ethernet": 1, "vpn": 2}
        for name, n in sorted(s["nets"].items(), key=lambda kv: (order.get(kv[1]["kind"], 3), kv[0])):
            addresses = s["addresses"].get(name)
            if not addresses or n["kind"] == "loopback" or (n["kind"] == "virtual" and name not in s["counted"]):
                continue
            title = s["port_names"].get(name) or {"wifi": "Wi-Fi", "ethernet": "Ethernet"}.get(n["kind"]) or (
                next((t for prefix, t in VPN_NAMES if name.startswith(prefix)), "VPN") if n["kind"] == "vpn" else name)
            note = ([name] if title != name else []) + [addresses[0]]
            if wifi and wifi["iface"] == name:
                note.append(f"signal {wifi['signal']:.0f} dBm, {wifi_quality(wifi['signal'])}")
                if wifi["rate"]:
                    note.append(format_mbps(wifi["rate"]))
            elif name in s["link_speeds"]:
                note.append(format_mbps(s["link_speeds"][name]))
            rows.append((name, title, " · ".join(note),
                         f"↓ {human_bytes(n['in'], True)}  ↑ {human_bytes(n['out'], True)}"))
        return rows

    def _on_range(self, button, seconds):
        if button.get_active() and seconds != self.range:
            self.range = seconds
            save_setting("range", seconds)
            self._show_graphs()

    def _show_graphs(self):
        if not self.history:
            return
        n = self.range
        points = 60 if n <= 60 else 120

        def recent(key, peak):
            return squeeze(list(itertools.islice(self.history[key], HISTORY - n, HISTORY)), points, peak)

        self.cpu.show_graph([recent("cpu", False)])
        self.mem.show_graph([recent("mem", False)])
        if self.gpu.get_visible():
            self.gpu.show_graph([recent("gpu", False)])
        if self.battery.get_visible():
            self.battery.show_graph([recent("battery", False)])
        for card, keys in ((self.net, ("net_in", "net_out")), (self.disk, ("disk_read", "disk_write"))):
            series = [recent(key, True) for key in keys]
            top = graph_top(max((v for values in series for v in values if v is not None), default=0))
            card.show_graph(series, top, human_bytes(top, True).replace(".0 ", " "))  # "500 MB/s"

    def show(self, s, history):
        self.history = history
        self.info.set_label(f"{self.os_name}  ·  up {s['uptime']}")

        # Processor
        cores = s["cores"]
        kinds = self.core_kinds if self.core_kinds and len(self.core_kinds) == len(cores) else None
        self.cpu.values[0].set_label(f"{s['cpu']:.0f}%")
        if kinds and not self.smt:
            count = f"{kinds.count('P')} performance and {kinds.count('E')} efficiency cores"
        else:
            count = f"{len(cores)} {'threads' if self.smt else 'cores'}"
        self.cpu.sub.set_label(f"{count} · {self.cpu_model}")
        self.cpu_facts.set(self._cpu_facts(s, len(cores)))
        if len(self.core_bars) != len(cores):
            while self.cores_flow.get_first_child():
                self.cores_flow.remove(self.cores_flow.get_first_child())
            self.core_bars = []
            rows = -(-len(cores) // 10)  # up to 10 to a line, the lines as even as they can be
            self.cores_flow.set_max_children_per_line(max(-(-len(cores) // rows), 4))
            for name, tip in self._core_names(len(cores), kinds):
                b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, tooltip_text=tip)
                label = Gtk.Label(label=name, xalign=0)
                label.add_css_class("core-label")
                label.add_css_class("dim-label")
                bar = Gtk.LevelBar(min_value=0, max_value=1)
                bar.add_offset_value("low", 0.6)
                bar.add_offset_value("high", 0.85)
                bar.add_offset_value("full", 1.0)
                b.append(label)
                b.append(bar)
                self.cores_flow.append(b)
                self.core_bars.append(bar)
        self.cores_note.set_visible(bool(kinds))
        for bar, u in zip(self.core_bars, cores):
            bar.set_value(u / 100)

        # Memory: what it holds, then swap
        self.mem.values[0].set_label(f"{s['mem']:.0f}%")
        self.mem.sub.set_label(f"{human_bytes(s['mem_used'])} of {human_bytes(s['mem_total'])} in use")
        parts = s["mem_parts"]
        self.mem_bar.show([(size / s["mem_total"], PART_COLOURS.get(name, "#8a8fa8")) for name, size, _ in parts])
        facts = [(name, human_bytes(size), note, PART_COLOURS.get(name, "#8a8fa8")) for name, size, note in parts]
        facts.append(("Free", human_bytes(s["mem_free"]), "Memory nothing is using"))
        if s["pressure"]:
            facts.append(("Pressure", *s["pressure"]))
        self.mem_facts.set(facts)
        traffic = f"{human_bytes(s['swap_in'], True)} in, {human_bytes(s['swap_out'], True)} out"
        if s["swap_total"]:
            self.swap.set("Swap", f"{human_bytes(s['swap_used'])} of {human_bytes(s['swap_total'])} in use · "
                                  f"{traffic}",
                          f"{100 * s['swap_used'] / s['swap_total']:.0f}%", s["swap_used"] / s["swap_total"])
        elif IS_MAC:  # macOS makes swap files only when it needs them
            self.swap.set("Swap", "None in use: macOS adds swap when memory runs short", "", 0)
        else:
            self.swap.set("Swap", "Off: no swap configured", "", 0)

        # Graphics: one GPU's details under the graph, or a row for each of several
        gpus = s["gpus"]
        self.gpu.set_visible(bool(gpus))
        if gpus:
            self.gpu.values[0].set_label(f"{s['gpu']:.0f}%")
            if len(gpus) == 1:
                gpu = gpus[0]
                self.gpu.sub.set_label(" · ".join(filter(None, (
                    gpu["name"], gpu.get("cores") and f"{gpu['cores']} cores",
                    gpu.get("own_apps") and "counting your own apps"))))
                self.gpu_facts.set(self._gpu_facts(gpu))
                self.gpu_rows.sync([])
            else:
                self.gpu.sub.set_label(f"{len(gpus)} GPUs; the graph follows the busiest")
                self.gpu_facts.set([])
                self.gpu_rows.sync([(str(i), g["name"], " · ".join(f"{f[0]} {f[1]}" for f in self._gpu_facts(g)),
                                     f"{g['busy']:.0f}%") for i, g in enumerate(gpus)])

        # Network, then what came and went since Pulse started, how fast the router answers, each connection
        self.net.values[0].set_label(f"↓ {human_bytes(s['net_in'], True)}")
        self.net.values[1].set_label(f"↑ {human_bytes(s['net_out'], True)}")
        self.net_facts.set(self._net_facts(s))
        self.net_rows.sync(self._net_rows(s))

        # Disks: what each reads and writes (with how busy it is, where Linux says), then each volume's space
        self.disk.values[0].set_label(f"R {human_bytes(s['disk_read'], True)}")
        self.disk.values[1].set_label(f"W {human_bytes(s['disk_write'], True)}")
        disks = sorted(s["disks"].items())
        self.disk.title.set_label("Disk" if len(disks) == 1 else "Disks")
        # one disk's row would only repeat the card's numbers, unless it can say how busy the disk is
        rows = len(disks) > 1 or any(d["busy"] is not None for _, d in disks)
        self.disk.sub.set_label(f"{disk_label(disks[0][0])[0]} · read (R) and written (W)"
                                if len(disks) == 1 and not rows else "Read (R) and written (W)")
        items = []
        for name, d in disks if rows else []:
            model, note = disk_label(name)
            if d["busy"] is not None:
                note += f" · busy {d['busy']:.0f}%"
            speeds = f"R {human_bytes(d['read'], True)}  ·  W {human_bytes(d['write'], True)}"
            items.append((name, model, note, speeds))
        self.disk_rows.sync(items)
        items = []
        for mount, name, kind, total, used, free in s["volumes"]:
            share = used / (used + free) if used + free else 0
            # on Linux, where a drive named by its label is mounted; a Mac's are where Finder shows them
            where = " · ".join(filter(None, (mount if name != mount and not IS_MAC else "", kind)))
            items.append((mount, name, f"{where + ' · ' if where else ''}{human_bytes(free, base=DISK_UNIT)} free "
                                       f"of {human_bytes(total, base=DISK_UNIT)}", f"{share * 100:.0f}%", share))
        self.volumes.sync(items)

        # Battery and sensors
        self._show_battery(s["battery_info"])
        self._show_sensors(s["sensors"])

        self._arrange(self.count)  # a card may have come or gone
        self._show_graphs()


class AppItem(GObject.Object):
    """A row of the Apps page: an app (its processes together) or one process. Its texts are properties,
    which the cells on screen follow; its numbers, for sorting, are in values."""
    __gtype_name__ = "PulseAppItem"
    name = GObject.Property(type=str, default="")
    cpu = GObject.Property(type=str, default="")
    memory = GObject.Property(type=str, default="")
    threads = GObject.Property(type=str, default="")
    disk = GObject.Property(type=str, default="")
    network = GObject.Property(type=str, default="")
    pids = GObject.Property(type=str, default="")

    def __init__(self, name):
        super().__init__(name=name)
        self.values = {"name": name.lower()}
        self.pid_list = []

    def update(self, values, texts):
        self.values.update(values)
        for prop, text in texts.items():
            if self.get_property(prop) != text:
                self.set_property(prop, text)


# the Apps page's columns: (property, title, numeric)
APP_COLUMNS = (("name", "Name", False), ("cpu", "CPU %", True), ("memory", "Memory", True),
               ("threads", "Threads", True), ("disk", "Disk", True), ("network", "Network", True),
               ("pids", "Processes", True))


class AppsPage(Gtk.Box):
    """Every app, or every process, with its processor and memory use, threads and disk traffic (and its
    network traffic on a Mac): sorted by any column, searched by name, and quit from here."""

    def __init__(self, toasts):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=14, margin_bottom=14,
                         margin_start=14, margin_end=14)
        self.toasts = toasts
        self.items = {}  # key (a name, or a pid) -> AppItem
        self.group = load_settings().get("apps_group", True)  # an app's processes together, or each apart
        self.bindings = {}
        self.ncores = os.cpu_count() or 1

        bar = Gtk.Box(spacing=8)
        self.search = Gtk.SearchEntry(placeholder_text="Search by name", hexpand=True)
        self.search.connect("search-changed", lambda *_: self.filter.changed(Gtk.FilterChange.DIFFERENT))
        bar.append(self.search)
        kinds = Gtk.Box(tooltip_text="One row for each app, or for each of its processes")
        kinds.add_css_class("linked")
        apps = Gtk.ToggleButton(label="Apps", active=self.group)
        procs = Gtk.ToggleButton(label="Processes", active=not self.group, group=apps)
        apps.connect("toggled", self._on_group)
        kinds.append(apps)
        kinds.append(procs)
        bar.append(kinds)
        self.quit_btn = Gtk.Button(label="Quit…", sensitive=False)
        self.quit_btn.add_css_class("destructive-action")
        self.quit_btn.connect("clicked", self._on_quit)
        bar.append(self.quit_btn)
        self.append(bar)
        # the same scale as the Processor card; the tools people compare with count 100% for each core
        note = Gtk.Label(xalign=0, wrap=True, label=(
            f"CPU % is the share of the whole processor. {'Activity Monitor' if IS_MAC else 'top'} counts 100% "
            f"for each core, so it shows up to {self.ncores} times as much. "
            + ("Other users' processes, such as the system's own, aren't listed: macOS lets only root read them."
               if IS_MAC else "Disk traffic shows for your own processes only.")))
        note.add_css_class("caption")
        note.add_css_class("dim-label")
        self.append(note)

        self.store = Gio.ListStore(item_type=AppItem)
        self.filter = Gtk.CustomFilter.new(self._match, None)
        self.sort_model = Gtk.SortListModel(model=Gtk.FilterListModel(model=self.store, filter=self.filter))
        self.selection = Gtk.SingleSelection(model=self.sort_model, autoselect=False, can_unselect=True)
        self.selection.connect("notify::selected-item", lambda *_: self._update_quit())
        self.view = Gtk.ColumnView(model=self.selection, show_row_separators=False)
        self.view.add_css_class("apps-table")
        self.columns = {}
        for prop, title, numeric in APP_COLUMNS:
            factory = Gtk.SignalListItemFactory()
            factory.connect("setup", self._setup_cell, numeric)
            factory.connect("bind", self._bind_cell, prop)
            factory.connect("unbind", self._unbind_cell)
            column = Gtk.ColumnViewColumn(title=title, factory=factory, expand=prop == "name", resizable=True)
            column.set_sorter(Gtk.CustomSorter.new(self._compare, (prop, numeric)))
            self.view.append_column(column)
            self.columns[prop] = column
        self.columns["network"].set_visible(IS_MAC)  # Linux keeps no count of an app's traffic for others to read
        self.columns["pids"].set_title("Processes" if self.group else "PID")
        self.sort_model.set_sorter(self.view.get_sorter())
        self.view.sort_by_column(self.columns["cpu"], Gtk.SortType.ASCENDING)  # numbers: the biggest first
        scroller = Gtk.ScrolledWindow(child=self.view, vexpand=True, overflow=Gtk.Overflow.HIDDEN)
        scroller.add_css_class("glass")
        scroller.add_css_class("apps-frame")
        self.append(scroller)

    # ------------------------------------------------------------ the table
    def _setup_cell(self, _factory, cell, numeric):
        label = Gtk.Label(xalign=1 if numeric else 0, ellipsize=Pango.EllipsizeMode.END)
        if numeric:
            label.add_css_class("numeric")
        cell.set_child(label)

    def _bind_cell(self, _factory, cell, prop):
        self.bindings[cell] = cell.get_item().bind_property(prop, cell.get_child(), "label",
                                                             GObject.BindingFlags.SYNC_CREATE)

    def _unbind_cell(self, _factory, cell):
        binding = self.bindings.pop(cell, None)
        if binding:
            binding.unbind()

    @staticmethod
    def _compare(a, b, how):
        prop, numeric = how
        x, y = a.values.get(prop, -1), b.values.get(prop, -1)
        order = (x > y) - (x < y)
        # a click on a number's column puts the biggest at the top first, as Activity Monitor does
        return -order if numeric else order

    def _match(self, item, _data):
        query = self.search.get_text().strip().lower()
        return not query or query in item.values["name"]

    def _on_group(self, button):
        self.group = button.get_active()
        save_setting("apps_group", self.group)
        self.columns["pids"].set_title("Processes" if self.group else "PID")
        self.store.remove_all()
        self.items = {}
        if self.last:
            self.show(self.last)

    # ------------------------------------------------------------ updates
    last = None

    def show(self, s):
        """Fill the table from a Sampler reading: each row's numbers change in place, so what is selected
        stays selected."""
        self.last = s
        rows = {}
        for pid, name, cpu, memory, threads, disk in s["procs"]:
            row = rows.setdefault(name if self.group else pid, {
                "name": name, "pids": [], "cpu": 0.0, "memory": 0, "threads": 0, "disk": None, "network": None})
            row["pids"].append(pid)
            row["cpu"] += cpu
            row["memory"] += memory
            row["threads"] += threads
            if disk is not None:
                row["disk"] = (row["disk"] or 0) + disk
            if pid in s["app_net"]:
                row["network"] = (row["network"] or 0) + sum(s["app_net"][pid])
        gone = [key for key in self.items if key not in rows]
        if len(gone) > 50:  # cheaper to start over than to find each
            self.store.remove_all()
            self.items = {}
        else:
            for key in gone:
                found, position = self.store.find(self.items.pop(key))
                if found:
                    self.store.remove(position)
        new = []
        for key, row in rows.items():
            item = self.items.get(key)
            if item is None:
                item = self.items[key] = AppItem(row["name"])
                new.append(item)
            item.pid_list = row["pids"]
            item.update({"cpu": row["cpu"], "memory": row["memory"], "threads": row["threads"],
                         "disk": -1 if row["disk"] is None else row["disk"],
                         "network": -1 if row["network"] is None else row["network"],
                         "pids": len(row["pids"]) if self.group else row["pids"][0]}, {
                "cpu": f"{row['cpu']:.1f}", "memory": human_bytes(row["memory"]), "threads": f"{row['threads']:,}",
                "disk": "—" if row["disk"] is None else human_bytes(row["disk"], True),
                "network": "—" if row["network"] is None else human_bytes(row["network"], True),
                "pids": f"{len(row['pids'])}" if self.group else f"{row['pids'][0]}"})
        if new:
            self.store.splice(self.store.get_n_items(), 0, new)
        column = self.view.get_sorter().get_primary_sort_column()
        if column and column.get_sorter():
            column.get_sorter().changed(Gtk.SorterChange.DIFFERENT)  # the numbers moved: sort again
        self._update_quit()

    # ------------------------------------------------------------ quitting
    def _targets(self):
        """The selected row's name and processes, never Pulse's own."""
        item = self.selection.get_selected_item()
        if item is None:
            return None, []
        return item.name, [pid for pid in item.pid_list if pid != os.getpid()]

    def _update_quit(self):
        self.quit_btn.set_sensitive(bool(self._targets()[1]))

    def _on_quit(self, _button):
        name, pids = self._targets()
        if not pids:
            return
        dialog = Adw.AlertDialog(
            heading=f"Quit {name}?",
            body=(f"This quits its {len(pids)} processes. " if len(pids) > 1 else "")
            + "Quit asks it to stop; Force Quit stops it at once, even if it doesn't answer. Either way, "
              "anything it hasn't saved may be lost.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("force", "Force Quit")
        dialog.add_response("quit", "Quit")
        dialog.set_response_appearance("force", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_response_appearance("quit", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("quit")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_quit_response, name, pids)
        dialog.present(self)

    def _on_quit_response(self, _dialog, response, name, pids):
        if response not in ("quit", "force"):
            return
        refused = 0
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL if response == "force" else signal.SIGTERM)
            except ProcessLookupError:  # gone already
                pass
            except PermissionError:
                refused += 1
        if refused:
            self.toasts.add_toast(Adw.Toast(title=f"Couldn't quit {GLib.markup_escape_text(name)}: only its owner "
                                                  "or an admin can"))


class PulseWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Pulse")
        self.zoom = saved_zoom()
        # the glass colours follow the system's light or dark style, also when it changes later,
        # and High Contrast turns the glass off
        style = Adw.StyleManager.get_default()
        style.connect("notify::dark", self._on_style)
        style.connect("notify::high-contrast", self._on_style)
        self._on_style(style)

        toolbar = Adw.ToolbarView()
        self.header = header = Adw.HeaderBar()
        self.pause_btn = Gtk.ToggleButton(icon_name="media-playback-pause-symbolic",
                                          tooltip_text="Pause updates")
        self.pause_btn.connect("toggled", self._on_pause)
        header.pack_start(self.pause_btn)
        # recording goes on whatever the page and even while paused, so the button stays on every page
        self.record_btn = Gtk.ToggleButton(icon_name="media-record-symbolic", action_name="win.record")
        self.record_btn.add_css_class("record-btn")
        header.pack_start(self.record_btn)
        about_btn = Gtk.Button(icon_name="help-about-symbolic", tooltip_text="About")
        about_btn.connect("clicked", self._show_about)
        header.pack_end(about_btn)
        # while zoomed, as in a web browser: how far, and a click goes back to 100%
        self.zoom_btn = Gtk.Button(action_name="win.zoom-reset",
                                   tooltip_text="Reset zoom (⌘0)" if IS_MAC else "Reset zoom (Ctrl+0)")
        self.zoom_btn.add_css_class("numeric")
        header.pack_end(self.zoom_btn)
        # three pages: Live, the monitor; Apps, what runs; and Specs, what the computer is made of
        self.stack = Adw.ViewStack()
        header.set_title_widget(Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE))
        toolbar.add_top_bar(header)

        self.live = LivePage()
        self.stack.add_titled_with_icon(self.live, "live", "Live", "power-profile-performance-symbolic")
        # the zoom scales the pages but not the header bar, as a web browser does
        self.zoom_layout = ZoomLayout(self.zoom)
        self.toasts = toasts = Adw.ToastOverlay(child=Adw.Bin(child=self.stack, layout_manager=self.zoom_layout))
        self.apps = AppsPage(toasts)
        self.stack.add_titled_with_icon(self.apps, "apps", "Apps", "view-app-grid-symbolic")
        self.specs_page = SpecsPage(toasts)
        self.stack.add_titled_with_icon(self.specs_page, "specs", "Specs", "computer-symbolic")
        self.stack.connect("notify::visible-child-name", self._on_page)
        toolbar.set_content(toasts)
        self.set_content(toolbar)
        for name, step in (("zoom-in", 1), ("zoom-out", -1), ("zoom-reset", 0)):
            action = Gio.SimpleAction(name=name)
            action.connect("activate", self._on_zoom, step)
            self.add_action(action)
        self._show_zoom()
        self.recorder = Recorder()
        record = Gio.SimpleAction.new_stateful("record", None, GLib.Variant.new_boolean(False))
        record.connect("change-state", self._on_record)
        self.add_action(record)
        self._show_recording()
        self.connect("close-request", self._on_close)

        self.sampler = Sampler()
        self.paused = False
        self.last_sample = None
        # No update right away: the readings above are only milliseconds old, which would make the
        # first CPU, network and process numbers wrong.
        GLib.timeout_add(300, self._open)

    def _open(self):
        """Show the window, with its first numbers in place: then it can be as big as its cards need, and
        none of them comes in later and moves the others."""
        self.sampler.worker.settled.wait(0.7)  # they're in by now, or else a card comes later after all
        self._tick()
        self.set_default_size(*self._default_size())
        self.present()
        GLib.timeout_add(REFRESH_MS, self._tick)
        return False

    # ------------------------------------------------------------ updates
    def _on_style(self, style, *_):
        # High Contrast gets libadwaita's own plain look: without .pulse none of the glass rules apply
        for cls, on in (("pulse", not style.get_high_contrast()), ("dark", style.get_dark())):
            if on:
                self.add_css_class(cls)
            else:
                self.remove_css_class(cls)

    def _on_page(self, stack, _pspec):
        page = stack.get_visible_child_name()
        if getattr(self, "sampler", None):
            self.sampler.worker.show(page)
            self.sampler.apps_shown = page == "apps"  # each process's disk traffic is read only for it
            if page == "apps" and self.last_sample and not self.paused:
                self.apps.show(self.last_sample)
        specs = page == "specs"
        self.pause_btn.set_visible(not specs)  # pausing is for the live numbers
        if specs:
            self.specs_page.load()

    def _on_pause(self, btn):
        self.paused = btn.get_active()
        btn.set_icon_name("media-playback-start-symbolic" if self.paused
                          else "media-playback-pause-symbolic")
        btn.set_tooltip_text("Resume updates" if self.paused else "Pause updates")

    def _tick(self):
        try:
            sample = self.last_sample = self.sampler.read()
            if self.recorder.file:
                try:
                    self.recorder.write(sample)
                except OSError as e:  # the disk filled up, or was taken away
                    self._stop_recording(e.strerror or str(e))
            if not self.paused:
                self.live.show(sample, self.sampler.history)
                if self.stack.get_visible_child_name() == "apps":
                    self.apps.show(sample)
        except Exception as e:  # never let one bad read kill the timer
            print("Pulse update error:", e)
        return True

    # ------------------------------------------------------------ recording
    def _on_record(self, action, value):
        if not value.get_boolean():
            self._stop_recording()
            return
        where = " › ".join(record_folder().split(os.sep)[-2:])  # Documents › Pulse
        try:
            self.recorder.start()
        except OSError as e:
            toast = Adw.Toast(timeout=0,
                              title=GLib.markup_escape_text(f"Couldn't record to {where}: {e.strerror or e}"))
            if IS_MAC and isinstance(e, PermissionError):  # macOS asks before an app may use Documents
                toast.set_button_label("Open Settings")  # Privacy & Security › Files and Folders
                toast.connect("button-clicked", lambda *_: subprocess.Popen(
                    ["/usr/bin/open", MAC_FILES_PRIVACY], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            self.toasts.add_toast(toast)
            return
        action.set_state(value)
        self._show_recording()
        self.toasts.add_toast(Adw.Toast(timeout=3, title=GLib.markup_escape_text(f"Recording to {where}")))

    def _stop_recording(self, error=None):
        path, seconds = self.recorder.stop()
        self.lookup_action("record").set_state(GLib.Variant.new_boolean(False))
        self._show_recording()
        n = round(seconds)
        length = f"{n} second{'' if n == 1 else 's'}" if seconds < 90 else format_duration(seconds)
        where = " › ".join(os.path.dirname(path).split(os.sep)[-2:])
        toast = Adw.Toast(timeout=0 if error else 6, button_label="Show", title=GLib.markup_escape_text(
            f"Recording stopped: {error}" if error else f"Recorded {length} to {where}"))
        toast.connect("button-clicked", lambda *_: reveal(path))
        self.toasts.add_toast(toast)

    def _on_close(self, _window):
        if self.recorder.file:
            self.recorder.stop()  # everything is written already; this only closes the file
        return False

    def _show_recording(self):
        key = "⌘R" if IS_MAC else "Ctrl+R"
        self.record_btn.set_tooltip_text(f"Stop recording ({key})" if self.recorder.file
                                         else f"Record each second's readings to a file ({key})")

    def _default_size(self):
        """Wide enough for three columns of cards and as tall as they need, so that the whole Live page shows
        without scrolling, up to most of the screen."""
        width, height = round(text_px(1400) * self.zoom), math.inf
        monitor = Gdk.Display.get_default().get_monitors().get_item(0)
        if monitor:
            screen = monitor.get_geometry()
            width, height = min(width, screen.width * 94 // 100), screen.height * 94 // 100
        needed = self.header.measure(Gtk.Orientation.VERTICAL, -1)[1] + self.zoom * (
            self.live.height_at(width / self.zoom) + 122)  # and room to open one more graph
        return width, min(math.ceil(needed), height)

    def _on_zoom(self, _action, _param, step):
        if step > 0:
            zoom = next((z for z in ZOOM_LEVELS if z > self.zoom + 0.001), ZOOM_LEVELS[-1])
        elif step < 0:
            zoom = next((z for z in reversed(ZOOM_LEVELS) if z < self.zoom - 0.001), ZOOM_LEVELS[0])
        else:
            zoom = 1.0
        if zoom != self.zoom:
            self.zoom = zoom
            self._show_zoom()
            save_setting("zoom", zoom)

    def _show_zoom(self):
        self.zoom_layout.zoom = self.zoom
        self.zoom_layout.layout_changed()
        self.zoom_btn.set_label(f"{round(self.zoom * 100)}%")
        self.zoom_btn.set_visible(self.zoom != 1)
        self.lookup_action("zoom-in").set_enabled(self.zoom < ZOOM_LEVELS[-1])
        self.lookup_action("zoom-out").set_enabled(self.zoom > ZOOM_LEVELS[0])
        self.lookup_action("zoom-reset").set_enabled(self.zoom != 1)

    def _show_about(self, *_):
        about = Adw.AboutDialog(
            application_name="Pulse",
            application_icon=APP_ICON,
            version=VERSION,
            comments="A friendly live view of what your computer is doing.",
            license_type=Gtk.License.MIT_X11,
        )
        about.present(self)


def set_dock_icon(path):
    """Show Pulse's icon in the macOS Dock, where Python's own would be (GTK has no call for it)."""
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
    objc.objc_getClass.restype = objc.sel_registerName.restype = ctypes.c_void_p

    def send(target, selector, *args):
        kinds = [ctypes.c_void_p] * (2 + len(args))
        call = ctypes.CFUNCTYPE(ctypes.c_void_p, *kinds)(("objc_msgSend", objc))
        return call(target, objc.sel_registerName(selector), *args)

    name = send(objc.objc_getClass(b"NSString"), b"stringWithUTF8String:", os.fsencode(path))
    image = send(send(objc.objc_getClass(b"NSImage"), b"alloc"), b"initWithContentsOfFile:", name)
    if image:
        send(send(objc.objc_getClass(b"NSApplication"), b"sharedApplication"),
             b"setApplicationIconImage:", image)


class PulseApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)
        self.connect("activate", self._on_activate)

    def _on_activate(self, app):
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        display = Gdk.Display.get_default()
        Gtk.StyleContext.add_provider_for_display(
            display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        Gtk.IconTheme.get_for_display(display).add_search_path(ICON_DIR)
        Gtk.Window.set_default_icon_name(APP_ICON)
        # zoom keys, as in web browsers; on a Mac ⌘ works, and so does Ctrl (GTK's <Primary> is Ctrl there too)
        mods = ("<Meta>", "<Control>") if IS_MAC else ("<Control>",)
        for action, keys in (("win.zoom-in", ("plus", "equal", "KP_Add")),
                             ("win.zoom-out", ("minus", "KP_Subtract")),
                             ("win.zoom-reset", ("0", "KP_0")),
                             ("win.record", ("r",))):
            self.set_accels_for_action(action, [mod + key for mod in mods for key in keys])
        if IS_MAC:
            set_dock_icon(os.path.join(ICON_DIR, "Pulse.icns"))
        win = self.props.active_window
        if not win:
            PulseWindow(self)  # it shows itself, once it has its first numbers
        elif win.get_visible():
            win.present()


if __name__ == "__main__":
    if sys.argv[1:] == ["--specs"]:  # the Specs page as text, in the terminal
        print(specs_text(gather_specs()), end="")
        sys.exit(0)
    sys.exit(PulseApp().run(sys.argv))
