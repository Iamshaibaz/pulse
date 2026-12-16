#!/usr/bin/env python3
"""Pulse - a lightweight live system monitor for Linux (GTK4 + libadwaita).

Reads everything straight from /proc and /sys, so it needs no extra packages.
"""
import os
import time
import shutil
import socket

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw, GLib, Gdk  # noqa: E402

APP_ID = "io.github.pulse.Monitor"
REFRESH_MS = 1000
HISTORY = 60  # seconds of CPU history in the graph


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
        secs = int(float(f.read().split()[0]))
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


def human_bytes(n, per_sec=False):
    units = ["B", "KB", "MB", "GB", "TB"]
    n = float(n)
    for u in units:
        if n < 1024 or u == units[-1]:
            s = f"{n:.0f} {u}" if u in ("B", "KB") else f"{n:.1f} {u}"
            return s + ("/s" if per_sec else "")
        n /= 1024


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
        # grid lines
        cr.set_source_rgba(color.red, color.green, color.blue, 0.08)
        for i in range(1, 4):
            y = h * i / 4
            cr.move_to(0, y)
            cr.line_to(w, y)
        cr.set_line_width(1)
        cr.stroke()

        step = w / (HISTORY - 1)
        pts = [(i * step, h - (v / 100) * (h - 4) - 2) for i, v in enumerate(self.values)]
        accent = (0.21, 0.52, 0.89)
        # filled area
        cr.move_to(0, h)
        for x, y in pts:
            cr.line_to(x, y)
        cr.line_to(w, h)
        cr.close_path()
        cr.set_source_rgba(*accent, 0.18)
        cr.fill()
        # line
        cr.move_to(*pts[0])
        for x, y in pts[1:]:
            cr.line_to(x, y)
        cr.set_source_rgba(*accent, 1)
        cr.set_line_width(2)
        cr.stroke()


def stat_card(title, icon):
    """A rounded card with a title, a big value, a progress bar and a subtitle."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    box.add_css_class("card")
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
.stat-card { padding: 16px; }
.big-section { padding: 16px; }
levelbar.continuous block.low  { background-color: #3584e4; }
levelbar.continuous block.high { background-color: #e5a50a; }
levelbar.continuous block.full { background-color: #e01b24; }
.core-label { font-size: 0.8em; }
"""


# ---------------------------------------------------------------- main window
class PulseWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Pulse")
        self.set_default_size(820, 720)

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
        (c3, self.disk_val, self.disk_bar, self.disk_sub) = stat_card("Disk (/)", "drive-harddisk-symbolic")
        (c4, self.swap_val, self.swap_bar, self.swap_sub) = stat_card("Swap", "view-refresh-symbolic")
        grid.attach(c1, 0, 0, 1, 1)
        grid.attach(c2, 1, 0, 1, 1)
        grid.attach(c3, 0, 1, 1, 1)
        grid.attach(c4, 1, 1, 1, 1)
        root.append(grid)

        # --- CPU history graph + per-core bars
        graph_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        graph_box.add_css_class("card")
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
        du = shutil.disk_usage("/")
        self.disk_val.set_label(f"{du.used / du.total * 100:.0f}%")
        self.disk_bar.set_value(du.used / du.total)
        self.disk_sub.set_label(f"{human_bytes(du.free)} free of {human_bytes(du.total)}")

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
            application_icon="utilities-system-monitor",
            version="1.0",
            comments="A friendly live view of what your computer is doing.",
            license_type=Gtk.License.MIT_X11,
        )
        about.present(self)


class PulseApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)
        self.connect("activate", self._on_activate)

    def _on_activate(self, app):
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        win = self.props.active_window or PulseWindow(self)
        win.present()


if __name__ == "__main__":
    import sys
    sys.exit(PulseApp().run(sys.argv))
