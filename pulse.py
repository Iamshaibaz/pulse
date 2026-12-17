#!/usr/bin/env python3
"""Pulse - a lightweight live system monitor for Linux and macOS (GTK4 + libadwaita).

On Linux it reads everything straight from /proc and /sys; on macOS it asks the kernel through
ctypes. Either way it needs no extra packages.
"""
import os
import sys
import math
import time
import ctypes
import shutil
import socket
import struct
import platform
import subprocess

import gi

try:
    import cairo  # pycairo: PyGObject can't call the graph's draw function without it anyway
except ImportError:
    cairo = None

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw, GLib, Gdk  # noqa: E402

APP_ID = "io.github.pulse.Monitor"
REFRESH_MS = 1000
HISTORY = 60  # seconds of CPU history in the graph
IS_MAC = sys.platform == "darwin"
ICON_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "icons")
# pulse.py also works copied on its own; then it uses the desktop's generic monitor icon
APP_ICON = APP_ID if os.path.exists(os.path.join(ICON_DIR, APP_ID + ".svg")) else "utilities-system-monitor"


# ---------------------------------------------------------------- data readers
def read_cpu_times():
    """Return list of (idle, total) for overall CPU then each core."""
    out = []
    with open("/proc/stat") as f:
        for line in f:
            if not line.startswith("cpu"):
                break
            parts = line.split()
            vals = list(map(int, parts[1:]))
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            out.append((idle, sum(vals)))
    return out


def read_meminfo():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            key, val = line.split(":", 1)
            info[key] = int(val.split()[0]) * 1024
    return info


def read_net_bytes():
    rx = tx = 0
    with open("/proc/net/dev") as f:
        for line in f.readlines()[2:]:
            name, data = line.split(":", 1)
            if name.strip() == "lo":
                continue
            fields = data.split()
            rx += int(fields[0])
            tx += int(fields[8])
    return rx, tx


def read_cpu_temp():
    """Best-effort CPU temperature in °C, or None."""
    base = "/sys/class/hwmon"
    preferred = ("k10temp", "coretemp", "zenpower", "cpu_thermal", "acpitz")
    found = {}
    try:
        for hw in os.listdir(base):
            path = os.path.join(base, hw)
            try:
                with open(os.path.join(path, "name")) as f:
                    name = f.read().strip()
            except OSError:
                continue
            temps = []
            for fn in os.listdir(path):
                if fn.startswith("temp") and fn.endswith("_input"):
                    try:
                        with open(os.path.join(path, fn)) as f:
                            temps.append(int(f.read().strip()) / 1000)
                    except (OSError, ValueError):
                        pass
            if temps:
                found[name] = max(temps)
    except OSError:
        return None
    for name in preferred:
        if name in found:
            return found[name]
    return None


def read_battery():
    base = "/sys/class/power_supply"
    try:
        for dev in os.listdir(base):
            p = os.path.join(base, dev)
            try:
                with open(os.path.join(p, "type")) as f:
                    if f.read().strip() != "Battery":
                        continue
                with open(os.path.join(p, "capacity")) as f:
                    cap = int(f.read().strip())
                with open(os.path.join(p, "status")) as f:
                    status = f.read().strip()
                return cap, status
            except (OSError, ValueError):
                continue
    except OSError:
        pass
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


DISK_PATH, DISK_TITLE = "/", "Disk (/)"
DISK_UNIT = 1024  # bytes per KB on the Disk card


PAGE = os.sysconf("SC_PAGE_SIZE")
CLK = os.sysconf("SC_CLK_TCK")


def read_processes():
    """Return dict pid -> (name, cpu_ticks, rss_bytes)."""
    procs = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/stat") as f:
                data = f.read()
            # name is in parentheses and may contain spaces
            lpar, rpar = data.index("("), data.rindex(")")
            name = data[lpar + 1:rpar]
            rest = data[rpar + 2:].split()
            ticks = int(rest[11]) + int(rest[12])  # utime + stime
            rss = int(rest[21]) * PAGE
            procs[int(pid)] = (name, ticks, rss)
        except (OSError, ValueError, IndexError):
            continue
    return procs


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


def mac_sysctl(name, buf):
    """Fill the ctypes object buf with the sysctl value called name, and return it."""
    size = ctypes.c_size_t(ctypes.sizeof(buf))
    if _libc.sysctlbyname(name.encode(), ctypes.byref(buf), ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), f"sysctl {name} failed")
    return buf


def mac_read_cpu_times():
    """Return list of (idle, total) for overall CPU then each core."""
    ncpu, count = ctypes.c_uint(), ctypes.c_uint()
    ticks = ctypes.POINTER(ctypes.c_uint)()
    if _libc.host_processor_info(_HOST, PROCESSOR_CPU_LOAD_INFO, ctypes.byref(ncpu),
                                 ctypes.byref(ticks), ctypes.byref(count)):
        raise OSError("host_processor_info failed")
    try:
        cores = []
        for i in range(ncpu.value):
            user, system, idle, nice = ticks[i * CPU_STATE_MAX:(i + 1) * CPU_STATE_MAX]
            cores.append((idle, user + system + idle + nice))
    finally:
        # the kernel maps a new array into our memory on every call: hand it back
        _libc.vm_deallocate(_TASK, ctypes.cast(ticks, ctypes.c_void_p).value,
                            count.value * ctypes.sizeof(ctypes.c_int))
    return [(sum(c[0] for c in cores), sum(c[1] for c in cores))] + cores


def mac_read_meminfo():
    """Memory and swap in bytes, under the /proc/meminfo names that _update uses."""
    vm = VMStatistics64()
    count = ctypes.c_uint(ctypes.sizeof(vm) // ctypes.sizeof(ctypes.c_int))  # HOST_VM_INFO64_COUNT
    if _libc.host_statistics64(_HOST, HOST_VM_INFO64, ctypes.byref(vm), ctypes.byref(count)):
        raise OSError("host_statistics64 failed")
    total = mac_sysctl("hw.memsize", ctypes.c_uint64()).value
    # Activity Monitor's "Memory Used": app memory (anonymous minus purgeable) + wired + compressed
    used = (vm.internal_page_count - vm.purgeable_count + vm.wire_count
            + vm.compressor_page_count) * _VM_PAGE
    swap = mac_sysctl("vm.swapusage", XswUsage())
    return {"MemTotal": total, "MemAvailable": max(total - used, 0),
            "SwapTotal": swap.xsu_total, "SwapFree": swap.xsu_avail}


def mac_read_net_bytes():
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
    rx = tx = off = 0
    seen = set()
    while off < size.value:
        msglen, _version, kind = struct.unpack_from("HBB", buf, off)
        if msglen == 0:
            break
        if kind == RTM_IFINFO2:
            ifm = IfMsgHdr2.from_buffer(buf, off)
            if not ifm.ifm_flags & IFF_LOOPBACK:
                seen.add(ifm.ifm_index)
                rx += _net_total(ifm.ifm_index, 0, ifm.ifm_data.ifi_ibytes)
                tx += _net_total(ifm.ifm_index, 1, ifm.ifm_data.ifi_obytes)
        off += msglen
    for key in [k for k in _net_counters if k[0] not in seen]:  # interfaces that went away
        del _net_counters[key]
    return rx, tx


# (interface index, 0 = received / 1 = sent) -> [last counter from the kernel, running total]
_net_counters = {}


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


def mac_read_cpu_temp():
    """Apple Silicon has no public temperature API, so there is no reading."""
    return None


_battery_cache = [None, None]  # [when read, result]: pmset is a whole program, so ask every 30 s


def mac_read_battery():
    now = time.monotonic()
    if _battery_cache[0] is None or now - _battery_cache[0] >= 30:
        _battery_cache[:] = [now, mac_pmset_battery()]
    return _battery_cache[1]


def mac_pmset_battery():
    """(percent, status) from pmset, or None without a battery."""
    try:
        out = subprocess.run(["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    # e.g. " -InternalBattery-0 (id=1234)	85%; discharging; 4:12 remaining present: true"
    for line in out.splitlines():
        if "InternalBattery" not in line or "%;" not in line:
            continue
        pct, state = line.split("%;", 1)
        try:
            cap = int(pct.split()[-1])
        except (ValueError, IndexError):
            continue
        state = state.lower()
        for key, status in (("discharging", "Discharging"), ("not charging", "Not charging"),
                            ("charged", "Full"), ("charg", "Charging"), ("ac attached", "Not charging")):
            if key in state:
                return cap, status
        return cap, "Unknown"
    return None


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


def mac_read_processes():
    """Return dict pid -> (name, cpu_ticks, rss_bytes)."""
    n = _libc.proc_listallpids(None, 0)
    pids = (ctypes.c_int * (n + 100))()  # room for processes started meanwhile
    n = _libc.proc_listallpids(pids, ctypes.sizeof(pids))
    info, size = ProcTaskInfo(), ctypes.sizeof(ProcTaskInfo)
    name = ctypes.create_string_buffer(64)
    procs = {}
    for pid in pids[:max(n, 0)]:
        # other users' processes (root's daemons, for one) refuse this without admin rights: skip them
        if _libc.proc_pidinfo(pid, PROC_PIDTASKINFO, 0, ctypes.byref(info), size) != size:
            continue
        if _libc.proc_name(pid, name, ctypes.sizeof(name)) <= 0:
            continue
        # CPU times come in the hardware timebase's ticks: to nanoseconds, then to Linux-style clock ticks
        ns = (info.pti_total_user + info.pti_total_system) * 1_000_000_000 // _TB_HZ
        procs[pid] = (name.value.decode(errors="replace"), ns * CLK // 1_000_000_000,
                      info.pti_resident_size)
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
    _HOST = _libc.mach_host_self()  # asked once: each call takes another reference on the port
    _TASK = ctypes.c_uint.in_dll(_libc, "mach_task_self_").value
    _VM_PAGE = ctypes.c_size_t.in_dll(_libc, "vm_kernel_page_size").value  # 16 KB on Apple Silicon
    # ticks per second of process CPU times: 24 MHz on Apple Silicon, 1 GHz (ns) on Intel. Not
    # mach_timebase_info, which says 1/1 under Rosetta although the times stay in 24 MHz ticks.
    _TB_HZ = mac_sysctl("hw.tbfrequency", ctypes.c_uint64()).value

    read_cpu_times = mac_read_cpu_times
    read_meminfo = mac_read_meminfo
    read_net_bytes = mac_read_net_bytes
    read_cpu_temp = mac_read_cpu_temp
    read_battery = mac_read_battery
    read_uptime = mac_read_uptime
    read_os_name = mac_read_os_name
    read_cpu_model = mac_read_cpu_model
    read_processes = mac_read_processes
    if os.path.isdir(MAC_DATA_VOLUME):  # "/" is the small read-only system volume
        DISK_PATH, DISK_TITLE = MAC_DATA_VOLUME, "Disk"
    DISK_UNIT = 1000  # as Finder and System Settings count disks (memory stays in 1024s, as Activity Monitor)


def human_bytes(n, per_sec=False, base=1024):
    units = ["B", "KB", "MB", "GB", "TB"]
    n = float(n)
    for u in units:
        if n < base or u == units[-1]:
            s = f"{n:.0f} {u}" if u in ("B", "KB") else f"{n:.1f} {u}"
            return s + ("/s" if per_sec else "")
        n /= base


# ---------------------------------------------------------------- widgets
class CpuGraph(Gtk.DrawingArea):
    def __init__(self):
        super().__init__()
        self.values = [0.0] * HISTORY
        self.set_content_height(110)
        self.set_hexpand(True)
        self.set_draw_func(self._draw)

    def push(self, v):
        self.values = self.values[1:] + [v]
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
        step = max(w - pad, 1) / (HISTORY - 1)
        pts = [(i * step, h - (v / 100) * (h - 2 * pad) - pad) for i, v in enumerate(self.values)]
        # filled area: violet fading to clear, under a smooth curve
        self._curve(cr, pts)
        cr.line_to(pts[-1][0], h)
        cr.line_to(0, h)
        cr.close_path()
        fill = cairo.LinearGradient(0, 0, 0, h)
        fill.add_color_stop_rgba(0, 0.49, 0.36, 1.0, 0.42)
        fill.add_color_stop_rgba(1, 0.24, 0.70, 1.0, 0.0)
        cr.set_source(fill)
        cr.fill()
        # line: cyan for old values through violet to pink for the newest
        self._curve(cr, pts)
        line = cairo.LinearGradient(0, 0, w, 0)
        line.add_color_stop_rgb(0, 0.13, 0.72, 0.95)
        line.add_color_stop_rgb(0.55, 0.47, 0.35, 1.0)
        line.add_color_stop_rgb(1, 0.93, 0.29, 0.60)
        cr.set_source(line)
        cr.set_line_width(2.5)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.stroke()
        # newest value: a dot with a soft halo
        x, y = pts[-1]
        cr.arc(x, y, 5, 0, math.tau)
        cr.set_source_rgba(0.93, 0.29, 0.60, 0.25)
        cr.fill()
        cr.arc(x, y, 2.5, 0, math.tau)
        cr.set_source_rgb(0.93, 0.29, 0.60)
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


def stat_card(title, icon):
    """A rounded card with a title, a big value, a progress bar and a subtitle."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    box.add_css_class("card")
    box.add_css_class("glass")
    box.add_css_class("stat-card")
    head = Gtk.Box(spacing=8)
    img = Gtk.Image.new_from_icon_name(icon)
    img.add_css_class("dim-label")
    lbl = Gtk.Label(label=title, xalign=0)
    lbl.add_css_class("heading")
    lbl.add_css_class("dim-label")
    head.append(img)
    head.append(lbl)
    value = Gtk.Label(label="—", xalign=0)
    value.add_css_class("title-1")
    bar = Gtk.LevelBar(min_value=0, max_value=1)
    bar.add_offset_value("low", 0.6)
    bar.add_offset_value("high", 0.85)
    bar.add_offset_value("full", 1.0)
    sub = Gtk.Label(label="", xalign=0)
    sub.add_css_class("caption")
    sub.add_css_class("dim-label")
    for w in (head, value, bar, sub):
        box.append(w)
    return box, value, bar, sub


CSS = b"""
.stat-card { padding: 18px; }
.big-section { padding: 18px; }
.core-label { font-size: 0.8em; }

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

/* dimmed text stays readable on the glass */
.pulse .dim-label, .pulse .dimmed, .pulse row label.subtitle { opacity: 0.75; }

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


# ---------------------------------------------------------------- main window
class PulseWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Pulse")
        self.set_default_size(820, 720)
        # the glass colours follow the system's light or dark style, also when it changes later,
        # and High Contrast turns the glass off
        style = Adw.StyleManager.get_default()
        style.connect("notify::dark", self._on_style)
        style.connect("notify::high-contrast", self._on_style)
        self._on_style(style)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.pause_btn = Gtk.ToggleButton(icon_name="media-playback-pause-symbolic",
                                          tooltip_text="Pause updates")
        self.pause_btn.connect("toggled", self._on_pause)
        header.pack_start(self.pause_btn)
        about_btn = Gtk.Button(icon_name="help-about-symbolic", tooltip_text="About")
        about_btn.connect("clicked", self._show_about)
        header.pack_end(about_btn)
        toolbar.add_top_bar(header)

        scroller = Gtk.ScrolledWindow(vexpand=True)
        clamp = Adw.Clamp(maximum_size=900)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                       margin_top=18, margin_bottom=18, margin_start=18, margin_end=18)
        clamp.set_child(root)
        scroller.set_child(clamp)
        toolbar.set_content(scroller)
        self.set_content(toolbar)

        # --- hero line: hostname / os / uptime
        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        host = Gtk.Label(label=socket.gethostname(), xalign=0)
        host.add_css_class("title-2")
        self.info = Gtk.Label(xalign=0)
        self.info.add_css_class("dim-label")
        hero.append(host)
        hero.append(self.info)
        root.append(hero)
        self.os_name = read_os_name()

        # --- stat cards grid
        grid = Gtk.Grid(column_spacing=14, row_spacing=14, column_homogeneous=True)
        (c1, self.cpu_val, self.cpu_bar, self.cpu_sub) = stat_card("Processor", "computer-symbolic")
        (c2, self.mem_val, self.mem_bar, self.mem_sub) = stat_card("Memory", "media-flash-symbolic")
        (c3, self.disk_val, self.disk_bar, self.disk_sub) = stat_card(DISK_TITLE, "drive-harddisk-symbolic")
        (c4, self.swap_val, self.swap_bar, self.swap_sub) = stat_card("Swap", "view-refresh-symbolic")
        grid.attach(c1, 0, 0, 1, 1)
        grid.attach(c2, 1, 0, 1, 1)
        grid.attach(c3, 0, 1, 1, 1)
        grid.attach(c4, 1, 1, 1, 1)
        root.append(grid)

        # --- CPU history graph + per-core bars
        graph_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        graph_box.add_css_class("card")
        graph_box.add_css_class("glass")
        graph_box.add_css_class("big-section")
        gtitle = Gtk.Label(label="CPU usage — last 60 seconds", xalign=0)
        gtitle.add_css_class("heading")
        graph_box.append(gtitle)
        self.graph = CpuGraph()
        graph_box.append(self.graph)
        self.cores_flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE,
                                      max_children_per_line=8, min_children_per_line=4,
                                      column_spacing=10, row_spacing=6, homogeneous=True)
        graph_box.append(self.cores_flow)
        root.append(graph_box)

        # --- small facts row: network / temperature / battery
        facts = Adw.PreferencesGroup(title="Right now")
        facts.add_css_class("glass-list")
        self.net_row = Adw.ActionRow(title="Network", subtitle="—")
        self.net_row.add_prefix(Gtk.Image.new_from_icon_name("network-transmit-receive-symbolic"))
        self.temp_row = Adw.ActionRow(title="CPU temperature", subtitle="—")
        self.temp_row.add_prefix(Gtk.Image.new_from_icon_name("weather-clear-symbolic"))
        facts.add(self.net_row)
        facts.add(self.temp_row)
        self.batt_row = None
        if read_battery():
            self.batt_row = Adw.ActionRow(title="Battery", subtitle="—")
            self.batt_row.add_prefix(Gtk.Image.new_from_icon_name("battery-symbolic"))
            facts.add(self.batt_row)
        root.append(facts)

        # --- top processes
        self.proc_group = Adw.PreferencesGroup(title="Busiest apps",
                                               description="Sorted by processor use")
        self.proc_group.add_css_class("glass-list")
        self.proc_rows = []
        for _ in range(8):
            row = Adw.ActionRow(title="—")
            val = Gtk.Label()
            val.add_css_class("numeric")
            row.add_suffix(val)
            self.proc_group.add(row)
            self.proc_rows.append((row, val))
        root.append(self.proc_group)

        # --- state
        self.prev_cpu = read_cpu_times()
        self.prev_net = read_net_bytes()
        self.prev_procs = read_processes()
        self.prev_time = time.monotonic()
        self.core_bars = []
        for i in range(len(self.prev_cpu) - 1):
            b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            l = Gtk.Label(label=f"Core {i + 1}", xalign=0)
            l.add_css_class("core-label")
            l.add_css_class("dim-label")
            bar = Gtk.LevelBar(min_value=0, max_value=1)
            bar.add_offset_value("low", 0.6)
            bar.add_offset_value("high", 0.85)
            bar.add_offset_value("full", 1.0)
            b.append(l)
            b.append(bar)
            self.cores_flow.append(b)
            self.core_bars.append(bar)
        self.cpu_model = read_cpu_model()
        self.ncores = len(self.core_bars)

        self.paused = False
        # No update right away: the readings above are only milliseconds old, which would make the
        # first CPU, network and process numbers wrong. The timer's first update comes a full interval later.
        GLib.timeout_add(REFRESH_MS, self._tick)

    # ------------------------------------------------------------ updates
    def _on_style(self, style, *_):
        # High Contrast gets libadwaita's own plain look: without .pulse none of the glass rules apply
        for cls, on in (("pulse", not style.get_high_contrast()), ("dark", style.get_dark())):
            if on:
                self.add_css_class(cls)
            else:
                self.remove_css_class(cls)

    def _on_pause(self, btn):
        self.paused = btn.get_active()
        btn.set_icon_name("media-playback-start-symbolic" if self.paused
                          else "media-playback-pause-symbolic")
        btn.set_tooltip_text("Resume updates" if self.paused else "Pause updates")

    def _tick(self):
        try:
            if self.paused:
                now = time.monotonic()
                self.prev_cpu = read_cpu_times()
                self.prev_net = read_net_bytes()
                self.prev_procs = read_processes()
                self.prev_time = now
            else:
                self._update()
        except Exception as e:  # never let one bad read kill the timer
            print("Pulse update error:", e)
        return True

    def _update(self):
        now = time.monotonic()
        dt = max(now - self.prev_time, 1e-3)

        # CPU
        cur = read_cpu_times()
        usages = []
        for (pi, pt), (ci, ct) in zip(self.prev_cpu, cur):
            total = ct - pt
            usages.append(0.0 if total <= 0 else 100 * (1 - (ci - pi) / total))
        self.prev_cpu = cur
        overall = usages[0]
        self.cpu_val.set_label(f"{overall:.0f}%")
        self.cpu_bar.set_value(overall / 100)
        self.cpu_sub.set_label(f"{self.ncores} threads · {self.cpu_model}")
        self.cpu_sub.set_ellipsize(3)  # Pango.EllipsizeMode.END
        self.graph.push(overall)
        for bar, u in zip(self.core_bars, usages[1:]):
            bar.set_value(u / 100)

        # Memory
        mi = read_meminfo()
        total = mi.get("MemTotal", 1)
        used = total - mi.get("MemAvailable", 0)
        self.mem_val.set_label(f"{used / total * 100:.0f}%")
        self.mem_bar.set_value(used / total)
        self.mem_sub.set_label(f"{human_bytes(used)} of {human_bytes(total)} in use")

        stot = mi.get("SwapTotal", 0)
        sused = stot - mi.get("SwapFree", 0)
        if stot:
            self.swap_val.set_label(f"{sused / stot * 100:.0f}%")
            self.swap_bar.set_value(sused / stot)
            self.swap_sub.set_label(f"{human_bytes(sused)} of {human_bytes(stot)}")
        else:
            self.swap_val.set_label("Off")
            self.swap_bar.set_value(0)
            self.swap_sub.set_label("No swap configured")

        # Disk
        du = shutil.disk_usage(DISK_PATH)
        self.disk_val.set_label(f"{du.used / du.total * 100:.0f}%")
        self.disk_bar.set_value(du.used / du.total)
        self.disk_sub.set_label(
            f"{human_bytes(du.free, base=DISK_UNIT)} free of {human_bytes(du.total, base=DISK_UNIT)}")

        # Network
        rx, tx = read_net_bytes()
        prx, ptx = self.prev_net
        self.prev_net = (rx, tx)
        self.net_row.set_subtitle(
            f"↓ {human_bytes(max(rx - prx, 0) / dt, True)}    ↑ {human_bytes(max(tx - ptx, 0) / dt, True)}")

        # Temperature
        t = read_cpu_temp()
        if t is None:
            self.temp_row.set_subtitle("Not available on this machine")
        else:
            mood = "cool" if t < 60 else "warm" if t < 80 else "hot!"
            self.temp_row.set_subtitle(f"{t:.0f} °C — {mood}")

        # Battery
        if self.batt_row:
            b = read_battery()
            if b:
                self.batt_row.set_subtitle(f"{b[0]}% · {b[1]}")

        # Hero
        self.info.set_label(f"{self.os_name}  ·  up {read_uptime()}")

        # Processes (CPU% since last tick, grouped by app name)
        procs = read_processes()
        by_name = {}
        for pid, (name, ticks, rss) in procs.items():
            prev = self.prev_procs.get(pid)
            delta = ticks - prev[1] if prev and prev[0] == name else 0
            cpu = 100 * (delta / CLK) / dt / max(self.ncores, 1)
            c, m = by_name.get(name, (0.0, 0))
            by_name[name] = (c + cpu, m + rss)
        self.prev_procs = procs
        top = sorted(by_name.items(), key=lambda kv: (kv[1][0], kv[1][1]), reverse=True)
        for (row, lbl), item in zip(self.proc_rows, top + [None] * len(self.proc_rows)):
            if item is None:
                row.set_title("—")
                row.set_subtitle("")
                lbl.set_label("")
                continue
            name, (cpu, rss) = item
            row.set_title(GLib.markup_escape_text(name))
            row.set_subtitle(f"{human_bytes(rss)} memory")
            lbl.set_label(f"{cpu:.1f}%")

        self.prev_time = now

    def _show_about(self, *_):
        about = Adw.AboutDialog(
            application_name="Pulse",
            application_icon=APP_ICON,
            version="1.0",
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
        if IS_MAC:
            set_dock_icon(os.path.join(ICON_DIR, "Pulse.icns"))
        win = self.props.active_window or PulseWindow(self)
        win.present()


if __name__ == "__main__":
    sys.exit(PulseApp().run(sys.argv))
