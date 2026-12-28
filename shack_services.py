#!/usr/bin/env python3
"""
Shack Services (GTK 4) -- red/amber/green/gray glance at the hamshack's key
systemd services, and which program owns the FT-991A.

Same backend as the Tk window (service_query.py, shack_mode.py); new:
  * native Wayland window (GTK 4 / libadwaita)
  * one password dialog for everything: RESTART and the radio switch both
    ask inside this window (sudo -A through shack_askpass_client.py), and
    ask every time -- no standing "always allow"
  * desktop notifications when a service fails or stops (and when it's back),
    so a buried window still tells you; services shack-mode paused on
    purpose don't alert
  * live log: the log window follows the journal as lines arrive
  * the service list lives in ~/.config/shack-services/services.txt
    (one unit per line, # comments) -- menu > Edit service list
  * closing the window keeps it watching in the background; open Shack
    Services again to bring the window back, menu > Quit to stop it

Rollback: SSM_UI=tk ./service_monitor_launcher.sh starts the old Tk window.
"""

from __future__ import annotations

import json
import os
import queue
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

import console_theme as ct  # noqa: E402
import mercury_status  # noqa: E402
import radio_tune  # noqa: E402
import shack_mode
import shack_lineup_client as lineup_client  # noqa: E402
import service_query as sq  # noqa: E402

APP_ID = "net.ag7jc.ShackServices"
HERE = Path(__file__).resolve().parent
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "shack-services" / "services.txt"
REFRESH_S = 5

# DN-AUTO Monitor writes its state here every couple of seconds (AMP row)
AMP_STATUS = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "dnauto-monitor" / "status.json"
# dnauto-monitor.service (the amp's serial reader, in the background) writes the same fields here,
# whether or not the window is open; the window's own file is the fallback
AMP_SERVICE = Path(os.environ.get("DNAUTO_STATUS", "/run/dnauto/status.json"))


def amp_status_path():
    """The amp status file to read: the background service's if it's fresh, else the window's."""
    best, best_t = AMP_STATUS, -1.0
    for p in (AMP_SERVICE, AMP_STATUS):
        try:
            t = float(json.loads(Path(p).read_text()).get("time") or 0)
        except (OSError, ValueError, AttributeError):
            continue
        if t > best_t:
            best, best_t = p, t
    return best
AMP_DESKTOP_ID = "net.ag7jc.DNAutoMonitor.desktop"


def amp_summary(path=None, now=None):
    """(light colour, one-line text) for the AMP row, from DN-AUTO Monitor's
    status file. Pure apart from reading the file, so it's testable."""
    import time as _t
    now = now or _t.time()
    try:
        d = json.loads(Path(path or amp_status_path()).read_text())
    except (OSError, ValueError):
        return "dim", "DN-AUTO Monitor isn't running -- tap to start it"
    if now - float(d.get("time", 0)) > 10:
        return "dim", "DN-AUTO Monitor isn't running -- tap to start it"
    demo = "  (demo data)" if d.get("demo") else ""
    if not d.get("linked"):
        # the amp only runs when it's used: no data is normally just "off"
        return "dim", "OFF  ·  no data from the amp (switched off)" + demo
    parts = []
    if d.get("amp_band"):
        parts.append(f"{d['amp_band']} m")
    if d.get("temp_f") is not None:
        parts.append(f"{d['temp_f']:.0f} °F")
    if d.get("for_w"):
        parts.append(f"{d['for_w']} W")
    if d.get("swr") is not None:
        parts.append(f"SWR {d['swr']:.1f}")
    alerts = d.get("alerts") or []
    if alerts:
        extra = ""
        if "MISMATCH" in alerts and d.get("rig_band"):
            extra = f" (radio on {d['rig_band']} m)"
        return "red", "⚠ " + ", ".join(alerts) + extra + "  ·  " + "  ·  ".join(parts) + demo
    return "green", "OK  ·  " + "  ·  ".join(parts or ["idle"]) + demo



# HF Contact guests, from mercury-connector's -e events file
HF_EVENTS = Path(os.environ.get("HF_EVENTS_FILE", Path.home() / "hf_spool" / "events.jsonl"))
# what tapping the HF CONTACT row opens: a URL (your HF dashboard) in this
# file, or else the connector's incoming folder
HF_INBOX_URL_FILE = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "shack-services" / "hf-inbox.url"
HF_INBOX_DIR = Path.home() / "hf_spool" / "incoming"


def _ago(seconds):
    if seconds < 90:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    return f"{seconds // 3600} h ago"


def hf_contact_summary(path=HF_EVENTS, now=None, window=86400, busy_max=1200):
    """(light colour, one-line text) for the HF CONTACT row: who's called in
    the last 24 h. Green = a guest is linked right now, amber = messages
    waiting to be read (any in the window), dim = quiet."""
    import time as _t
    now = int(now or _t.time())
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 65536))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return "dim", "no events file -- is the connector running with -e?"
    events = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and isinstance(e.get("t"), int):
            events.append(e)
    # linked right now?
    for e in reversed(events):
        if e.get("event") == "link_down":
            break
        if e.get("event") == "link_up":
            if now - e["t"] < busy_max and e.get("who") == "guest":
                return "green", f"on the air with {e.get('call', 'a guest')} now"
            break
    recent = [e for e in events if e.get("event") in ("echo", "message") and now - e["t"] < window
              and isinstance(e.get("call"), str)]
    if not recent:
        return "dim", "no callers in the last 24 h"
    msgs = [e for e in recent if e["event"] == "message"]
    echoes = [e for e in recent if e["event"] == "echo"]
    parts = []
    if msgs:
        parts.append(f"{len(msgs)} message{'s' if len(msgs) > 1 else ''}")
    if echoes:
        parts.append(f"{len(echoes)} echo test{'s' if len(echoes) > 1 else ''}")
    last = recent[-1]
    what = "message" if last["event"] == "message" else "echo"
    text = f"{' · '.join(parts)} in 24 h  ·  last {last['call']} ({what}, {_ago(now - last['t'])})"
    return ("amber" if msgs else "green"), text

# FT-991A data/voice setups, switched by the radio-profile tool
RADIO_PROFILE = "/usr/local/bin/radio-profile"
PROFILE_HOME = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "radio-profile"
SETUPS = ("data", "voice")
SETUP_RADIOS = {"ft991a": "FT-991A", "kx3": "KX3"}


def profile_state(radio):
    """(saved setups, current setup name or None, since-time or None)."""
    d = PROFILE_HOME / radio
    saved = [n for n in SETUPS if (d / f"{n}.json").exists()]
    try:
        cur = json.loads((d / "current.json").read_text())
        return saved, cur.get("name"), cur.get("time")
    except (OSError, ValueError):
        return saved, None, None


def parse_plan(text):
    """The change lines from `radio-profile ... --dry-run` output."""
    if "nothing to change" in text:
        return []
    lines = text.splitlines()
    try:
        start = next(i for i, l in enumerate(lines) if "change(s) to" in l) + 1
    except StopIteration:
        return None
    out = []
    for l in lines[start:]:
        if l.startswith("(dry run"):
            break
        if l.strip():
            out.append(" ".join(l.split()))
    return out


DEFAULT_SERVICES = [
    "hf-sync.service",
    "kx3-band-bridge.service",
    "kx3-rigctld.service",
    "kx3-sdrconnect-sync.service",
    "mercury-connector.service",
    "mercury.service",
    "pat@ag7jc.service",
    "radio-control-api.service",
    "rigctld.service",
    "sdrconnect-server.service",
]

# Console theme (graphite), the same look as OffGrid Comms and HBlinkX
RED = ct.RED
COLORS = ct.COLORS
CATEGORY_COLOR = {sq.GOOD: "green", sq.BAD: "red", sq.TRANSITIONING: "amber", sq.STOPPED: "dim"}
CATEGORY_LABEL = {sq.GOOD: "RUNNING", sq.BAD: "FAILED", sq.TRANSITIONING: "CHANGING", sq.STOPPED: "STOPPED"}
OWNER_COLOR = {"mercury": "green", "pat": "green", "modem73": "teal", "apps": "amber", "none": "dim", "conflict": "red"}
CSS = ct.CSS


def load_services(path: Path = CONFIG):
    """Unit names from services.txt (one per line, # comments). Writes the
    default list the first time."""
    if not path.exists():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# Services Shack Services watches -- one unit per line.\n"
                            "# Saved changes are picked up within a few seconds.\n"
                            + "\n".join(DEFAULT_SERVICES) + "\n")
        except OSError:
            return list(DEFAULT_SERVICES)
    out = []
    for line in path.read_text().splitlines():
        name = line.split("#", 1)[0].strip()
        if not name:
            continue
        if "." not in name:
            name += ".service"
        if name not in out:
            out.append(name)
    return out


class Light(Gtk.Box):
    def __init__(self):
        super().__init__(valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        self.add_css_class("light")
        self._c = "dim"

    def set_color(self, c):
        if c == self._c:
            return
        for x in COLORS:
            self.remove_css_class(x)
        if c != "dim":
            self.add_css_class(c)
        self._c = c


def tint(widget, color):
    for x in COLORS:
        widget.remove_css_class("c-" + x)
    if color:
        widget.add_css_class("c-" + color)


# ------------------------------------------------------------ console parts

TAG_STATES = ("ghost", "lit-green", "lit-cyan", "lit-amber", "lit-red", "rx", "tx")
COLOR_TAG = {"green": "lit-green", "teal": "lit-cyan", "amber": "lit-amber", "red": "lit-red", "dim": "ghost"}


def freq_text(hz):
    """14105000 -> '14.105.000' (the radio's own way)."""
    s = str(int(hz))
    return f"{s[:-6] or '0'}.{s[-6:-3]}.{s[-3:]}" if len(s) > 6 else f"0.{s.zfill(6)[:3]}.{s.zfill(6)[3:]}"


class Tag(Gtk.Label):
    """A boxed word on a screen: ghost (there but off), plain, lit-*, rx, tx."""

    def __init__(self, text, state="ghost"):
        super().__init__(label=text)
        self.add_css_class("ctag")
        self._state = None
        self.set_state(state)

    def set_state(self, state, text=None):
        if text is not None and text != self.get_label():
            self.set_label(text)
        if state == self._state:
            return
        for x in TAG_STATES:
            self.remove_css_class(x)
        if state in TAG_STATES:
            self.add_css_class(state)
        self._state = state

    def set_color(self, color):              # so a Tag can stand where a Light was
        self.set_state(COLOR_TAG.get(color, "ghost"))


class Meter(Gtk.Box):
    """A row of segments with a caption: PWR and SWR while a tune runs."""

    def __init__(self, caption, n=15, over_from=None):
        super().__init__(spacing=8)
        cap = Gtk.Label(label=caption, xalign=0)
        cap.add_css_class("meter-label")
        self.append(cap)
        self.cap = cap
        bar = Gtk.Box(spacing=3, homogeneous=True, hexpand=True, valign=Gtk.Align.CENTER)
        self.segs = []
        for i in range(n):
            sg = Gtk.Box()
            sg.add_css_class("mseg")
            if over_from is not None and i >= over_from:
                sg.add_css_class("over")
            bar.append(sg)
            self.segs.append(sg)
        self.append(bar)
        self.value = Gtk.Label(label="", xalign=1, width_chars=7)
        self.value.add_css_class("cinfo")
        self.append(self.value)

    def set(self, lit, text=""):
        for i, sg in enumerate(self.segs):
            if i < lit:
                sg.add_css_class("on")
            else:
                sg.remove_css_class("on")
        self.value.set_label(text)


def swr_segments(swr, n=15):
    """SWR 1.0 .. 3.0 across the meter; past 2.0 is the red part."""
    if swr is None:
        return 0
    return max(1, min(n, round((swr - 1.0) / 2.0 * n) + 1))


class RadioScreen(Gtk.Box):
    """One radio as OffGrid and HBlinkX show it: a bezel, a dark-glass
    screen with lamps along the top, the frequency as the big readout,
    and PWR / SWR meters while it tunes."""

    def __init__(self, name):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("rig-bezel")
        scr = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        scr.add_css_class("rig-screen")
        self.append(scr)
        self.tags = Gtk.Box(spacing=6)
        scr.append(self.tags)
        self.tx = self.tag("TX")
        self.name = self.tag(name, "plain")
        self.meters = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, visible=False)
        self.pwr = Meter("PWR")
        self.swr = Meter("SWR", over_from=8)
        self.meters.append(self.pwr)
        self.meters.append(self.swr)
        scr.append(self.meters)
        row = Gtk.Box(spacing=12)
        self.side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, hexpand=True, valign=Gtk.Align.END)
        row.append(self.side)
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.END)
        self.freq = Gtk.Label(label="--.---.---", xalign=1)
        self.freq.add_css_class("readout")
        self.freq.add_css_class("big")
        self.freq.add_css_class("off")
        right.append(self.freq)
        self.mode = Gtk.Label(label="", xalign=1)
        self.mode.add_css_class("cinfo")
        right.append(self.mode)
        row.append(right)
        scr.append(row)

    def tag(self, text, state="ghost"):
        t = Tag(text, state)
        self.tags.append(t)
        return t

    def line(self, cls="cinfo"):
        lab = Gtk.Label(label="", xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
        for c in cls.split():
            lab.add_css_class(c)
        self.side.append(lab)
        return lab

    def set_radio(self, st, err=None):
        """st from radio_tune.read_radio(), or None when rigctld isn't there."""
        if st:
            self.freq.set_label(freq_text(st["hz"]))
            self.freq.remove_css_class("off")
            self.mode.set_label(f"{st['mode']}  ·  PB {st['pb']}" if st.get("pb") else st["mode"])
        else:
            self.freq.set_label("--.---.---")
            self.freq.add_css_class("off")
            self.mode.set_label("NO CAT" if err else "")

    def set_meter(self, watts, swr, max_w=20):
        self.meters.set_visible(True)
        self.pwr.set(max(0, min(15, round(watts / max_w * 15))), f"{watts:.0f} W")
        self.swr.set(swr_segments(swr), f"{swr:.1f}" if swr is not None else "")


def hw(label, cb=None, *classes):
    b = Gtk.Button(label=label)
    b.add_css_class("hw")
    for c in classes:
        b.add_css_class(c)
    if cb:
        b.connect("clicked", lambda _b: cb())
    return b


def caption(text):
    lab = Gtk.Label(label=f"- {text} -", xalign=0)
    lab.add_css_class("cap")
    return lab


def section(text):
    lab = Gtk.Label(label=text, xalign=0, margin_top=4)
    lab.add_css_class("section")
    return lab


class Lcd(Gtk.Box):
    """The LCD in the header: how the services are, local and Z time, and an
    OFF / RX / TX lamp for the station."""

    def __init__(self):
        super().__init__(spacing=10, valign=Gtk.Align.CENTER)
        self.add_css_class("lcd")
        self.state = Gtk.Label(label="CHECKING")
        self.state.add_css_class("state")
        self.state.add_css_class("dim")
        self._state_c = "dim"
        self.append(self.state)
        self.append(self._sep())
        self.clock = Gtk.Label(label="")
        self.clock.add_css_class("clock")
        self.append(self.clock)
        self.append(self._sep())
        self.lamp = Gtk.Label(label="OFF")
        self.lamp.add_css_class("lamp")
        self.append(self.lamp)
        self.tick()

    def _sep(self):
        s = Gtk.Box(valign=Gtk.Align.CENTER)
        s.add_css_class("lsep")
        return s

    def set_state(self, text, color):
        self.state.set_label(text)
        if color != self._state_c:
            self.state.remove_css_class(self._state_c)
            self.state.add_css_class(color)
            self._state_c = color

    def set_lamp(self, what):                   # "off" | "rx" | "tx"
        self.lamp.set_label(what.upper())
        for x in ("rx", "tx"):
            self.lamp.remove_css_class(x)
        if what in ("rx", "tx"):
            self.lamp.add_css_class(what)

    def tick(self):
        import time as _t
        now = _t.time()
        self.clock.set_label(f"{_t.strftime('%H:%M', _t.localtime(now))} L · {_t.strftime('%H:%M', _t.gmtime(now))} Z")
        return True


# --------------------------------------------------------------- notifications

class Notifier:
    """Decides what deserves a desktop notification. Pure logic, so it can be
    tested without GNOME: feed it each poll's states, it returns
    [("send"|"withdraw", id, title, body, urgent)]."""

    def __init__(self):
        self.alerted = {}       # service -> "failed"/"stopped" while an alert is up
        self.prev = {}
        self.first = True
        self.radio_alerted = False

    def update(self, statuses, paused, radio_owner=None):
        out = []
        for name, st in statuses.items():
            if st.error:
                continue
            cat = st.category
            was = self.prev.get(name)
            self.prev[name] = cat
            if name in paused and st.active_state == "inactive":
                if name in self.alerted:          # it was paused on purpose after all
                    out.append(("withdraw", name, "", "", False))
                    del self.alerted[name]
                continue
            if cat == sq.BAD and self.alerted.get(name) != "failed":
                out.append(("send", name, f"{name} FAILED",
                            f"{st.sub_state} -- open Shack Services for its log", True))
                self.alerted[name] = "failed"
            elif (cat == sq.STOPPED and was in (sq.GOOD, sq.TRANSITIONING)
                  and not self.first and name not in self.alerted):
                out.append(("send", name, f"{name} stopped",
                            "It isn't running any more and shack-mode didn't pause it.", False))
                self.alerted[name] = "stopped"
            elif cat == sq.GOOD and name in self.alerted:
                out.append(("withdraw", name, "", "", False))
                out.append(("send", name + ":ok", f"{name} is running again", "", False))
                del self.alerted[name]
        if radio_owner == "conflict" and not self.radio_alerted:
            out.append(("send", "radio", "FT-991A: more than one program can key it",
                        "Mercury, modem73 and WSJT-X/JS8Call -- only one should run.", True))
            self.radio_alerted = True
        elif radio_owner and radio_owner != "conflict" and self.radio_alerted:
            out.append(("withdraw", "radio", "", "", False))
            self.radio_alerted = False
        self.first = False
        return out


# --------------------------------------------------------- in-app password

class AskpassServer:
    """A private Unix socket that shack_askpass_client.py (run by sudo -A)
    connects to; each request shows the app's password dialog."""

    def __init__(self, on_request):
        self.on_request = on_request          # (prompt, reply_fn) on the GTK thread
        d = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir())
        self.dir = Path(tempfile.mkdtemp(prefix="shack-services-", dir=d))
        os.chmod(self.dir, 0o700)
        self.path = str(self.dir / f"askpass-{secrets.token_hex(6)}.sock")
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        os.chmod(self.path, 0o600)
        self.sock.listen(4)
        threading.Thread(target=self._loop, daemon=True).start()

    def env(self):
        return {"SHACK_ASKPASS_SOCK": self.path,
                "SUDO_ASKPASS": str(HERE / "shack_askpass_client.py")}

    def _loop(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
            prompt = json.loads(buf.decode()).get("prompt", "Password:")
        except (OSError, ValueError):
            conn.close()
            return
        done = threading.Event()
        answer = {"ok": False}

        def reply(ok, password=""):
            answer.update(ok=ok, password=password)
            done.set()
        GLib.idle_add(lambda: (self.on_request(prompt, reply), False)[1])
        done.wait()
        try:
            conn.sendall((json.dumps(answer) + "\n").encode())
        except OSError:
            pass
        finally:
            answer.clear()
            conn.close()

    def close(self):
        try:
            self.sock.close()
            os.unlink(self.path)
            self.dir.rmdir()
        except OSError:
            pass


# ------------------------------------------------------------------- window

class ShackWindow:
    def __init__(self, app):
        self.app = app
        self.services = load_services()
        self._config_mtime = self._mtime()
        self.rows = {}
        self.radio = None
        self.switching = False
        self.busy = set()               # services being restarted
        self.notifier = Notifier()
        self._polling = False
        self._auth_label = ""           # what the next password is for
        self._auth_tries = 0
        self.askpass = AskpassServer(self._password_dialog)
        self.merc = mercury_status.Watch()          # Mercury 1.9.28's live status (read-only)
        self.channel = None                         # Mercury's busy detector: busy / clear / None
        mercury_status.start(self.merc)

        provider = Gtk.CssProvider()
        try:
            provider.load_from_string(CSS)
        except AttributeError:
            provider.load_from_data(CSS.encode())
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_USER + 1)   # above ~/.config/gtk-4.0/gtk.css, so the app always looks as it chooses
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        self._build()
        self.refresh()
        GLib.timeout_add_seconds(REFRESH_S, self._tick)
        GLib.timeout_add_seconds(1, self._apply_mercury)

    def _mtime(self):
        try:
            return CONFIG.stat().st_mtime
        except OSError:
            return None

    # ---------------------------------------------------------------- layout

    def _build(self):
        win = Adw.ApplicationWindow(application=self.app, title="Shack Services")
        win.set_default_size(600, 760)
        win.set_size_request(380, 420)
        win.connect("close-request", self._on_close)
        self.win = win

        header = Adw.HeaderBar()
        self.lcd = Lcd()
        self.lcd.set_tooltip_text("Shack Services: how the services are · local and Z time · the station's OFF / RX / TX lamp")
        header.set_title_widget(self.lcd)
        GLib.timeout_add_seconds(1, self.lcd.tick)
        refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh now")
        refresh.connect("clicked", lambda _b: self.refresh())
        header.pack_start(refresh)
        # the lineup: radio -> (amp) -> tuner -> antenna in one press, through shack-status
        self.lineup_btn = Gtk.Button(label="LINEUP", tooltip_text="Change lineup: radio, amp, tuner and antenna")
        self.lineup_btn.add_css_class("hw")
        self.lineup_btn.connect("clicked", lambda _b: self._lineups_open())
        header.pack_start(self.lineup_btn)
        self.lineup_view = None
        menu = Gio.Menu()
        menu.append("Edit service list…", "app.editlist")
        for radio, rname in SETUP_RADIOS.items():
            setup_menu = Gio.Menu()
            for name in SETUPS:
                setup_menu.append(f"Save {rname} setup as {name.upper()}…", f"app.save-{radio}-{name}")
            menu.append_section(None, setup_menu)
        menu.append("Quit (stop watching)", "app.quit")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu))

        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                       margin_start=14, margin_end=14, margin_top=10, margin_bottom=12)

        # FT-991A: who has it (shack-mode), its screen, setups and TUNE
        self.screens, self.setup_btns, self.setup_info, self.setup_busy = {}, {}, {}, set()
        self.tune_btns, self.last_tune, self.tuning = {}, {}, set()
        scr = RadioScreen("FT-991A")
        self.screens["ft991a"] = scr
        self.radio_light = scr.tag("MERCURY")            # who has the radio, lit by colour
        self.link_tag = scr.tag("LINK")
        self.setup_tag = {"ft991a": scr.tag("DATA")}
        self.msg_tag = scr.tag("MSG 0")
        self.hears_tag = scr.tag("STATION HEARS US")      # Mercury 1.9.28: the far station's report of us
        self.busy_tag = scr.tag("CLEAR")                  # Mercury's busy detector (when it's on)
        self.busy_tag.set_visible(False)
        # during a link: how well each end hears the other
        self.hear_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, visible=False)
        self.hear_us = Meter("AG7JC HEARS")
        self.hear_them = Meter("STATION HEARS")
        self.hear_them.add_css_class("them")
        for m in (self.hear_us, self.hear_them):
            m.cap.set_size_request(128, -1)               # both bars start at the same place
        self.hear_box.append(self.hear_us)
        self.hear_box.append(self.hear_them)
        scr.meters.get_parent().insert_child_after(self.hear_box, scr.meters)
        self.radio_lbl = scr.line("cinfo hi owner")
        self.radio_lbl.set_label("CHECKING…")
        self.radio_info = scr.line()
        self.merc_link = scr.line()                       # speed and ARQ mode while linked
        self.merc_audio = scr.line()                      # sound card, last TX peak
        self.merc_warn = scr.line("cinfo")
        self.setup_info["ft991a"] = scr.line()
        self.last_tune["ft991a"] = scr.line()
        page.append(scr)

        use = Gtk.Box(spacing=10)
        use.append(caption("HF USE"))
        btns = Gtk.Box(homogeneous=True, hexpand=True)
        btns.add_css_class("hwswitch")
        self.mode_btns = {}
        for mode in shack_mode.MODES:
            b = hw(shack_mode.MODE_LABEL[mode], lambda m=mode: self._switch_mode(m))
            btns.append(b)
            self.mode_btns[mode] = b
        use.append(btns)
        page.append(use)
        self._setup_row(page, "ft991a")

        # KX3: its screen, data/voice setup and TUNE (it drives the amp)
        scr = RadioScreen("KX3")
        self.screens["kx3"] = scr
        self.setup_tag["kx3"] = scr.tag("VOICE")
        self.amp_tag = scr.tag("AMP")
        self.setup_info["kx3"] = scr.line()
        self.last_tune["kx3"] = scr.line()
        scr.set_margin_top(8)
        page.append(scr)
        self._setup_row(page, "kx3")

        # amplifier, from DN-AUTO Monitor's status file
        page.append(section("STATION"))
        amp_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        amp_list.add_css_class("boxed-list")
        self.amp_row = Adw.ActionRow(title="AMP  (DN-AUTO)", subtitle="checking…", activatable=True)
        self.amp_row.add_css_class("svc")
        self.amp_light = Light()
        self.amp_row.add_prefix(self.amp_light)
        self.amp_row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
        amp_list.append(self.amp_row)
        # HF Contact guests (echo tests and messages)
        self.hf_row = Adw.ActionRow(title="HF CONTACT", subtitle="checking…", activatable=True)
        self.hf_row.add_css_class("svc")
        self.hf_light = Light()
        self.hf_row.add_prefix(self.hf_light)
        self.hf_row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
        amp_list.append(self.hf_row)
        amp_list.connect("row-activated", lambda _l, row: self._open_hf_inbox() if row is self.hf_row
                         else self._open_amp())
        page.append(amp_list)

        # how the services are: a line over the list, and the LCD in the header
        self.banner = section("SERVICES")
        page.append(self.banner)

        # services
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list.add_css_class("boxed-list")
        self.list.connect("row-activated", lambda _l, row: self._open_log(row.service))
        page.append(self.list)
        self._build_rows()

        hint = Gtk.Label(wrap=True, xalign=0.5,
                         label="Tap a service for its live log, ⟳ to restart it. HF USE hands the FT-991A to one "
                               "program; PAT switches back on its own. TUNE sets a frequency and gives the tuner a "
                               "10 W tone. All ask for your password, every time. Closing the window keeps "
                               "watching in the background.")
        hint.add_css_class("dim")
        hint.add_css_class("caption")
        page.append(hint)

        scroll = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroll.set_child(Adw.Clamp(maximum_size=720, child=page))
        tv = Adw.ToolbarView()
        tv.add_top_bar(header)
        self.toasts = Adw.ToastOverlay(child=scroll)
        tv.set_content(self.toasts)
        win.set_content(tv)
        win.present()

    def _build_rows(self):
        child = self.list.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            self.list.remove(child)
            child = nxt
        self.rows = {}
        for name in self.services:
            row = Adw.ActionRow(title=name, subtitle="checking…", activatable=True)
            row.service = name
            row.add_css_class("svc")
            light = Light()
            row.add_prefix(light)
            btn = Gtk.Button(icon_name="view-refresh-symbolic", valign=Gtk.Align.CENTER,
                             tooltip_text=f"Restart {name}")
            btn.add_css_class("flat")
            btn.connect("clicked", lambda _b, n=name: self._confirm_restart(n))
            row.add_suffix(btn)
            row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            self.list.append(row)
            self.rows[name] = {"row": row, "light": light, "btn": btn}

    # ----------------------------------------------------------------- polling

    def _tick(self):
        mt = self._mtime()
        if mt != self._config_mtime:
            self._config_mtime = mt
            new = load_services()
            if new != self.services:
                self.services = new
                self._build_rows()
                self.toast("Service list reloaded")
        self.refresh()
        return True

    def refresh(self):
        if self._polling:
            return
        self._polling = True
        services = list(self.services)

        def work():
            statuses = sq.query_states(services)
            merc = statuses.get("mercury.service")
            try:
                rs = shack_mode.radio_state(mercury_active=bool(merc and merc.category == sq.GOOD))
            except Exception as e:      # never let a /proc hiccup kill the poll
                print(f"[radio] {e}", flush=True)
                rs = None
            cat = {}
            for radio in SETUP_RADIOS:          # the screens' frequency and TX lamps
                if radio in self.tuning or radio in self.setup_busy:
                    continue                    # radio_tune / radio-profile have it
                try:
                    cat[radio] = (radio_tune.read_radio(radio), None)
                except Exception as e:
                    cat[radio] = (None, str(e))
            link = radio_tune.mercury_link()
            try:
                self.lineup_view = lineup_client.lineups(timeout=3)
            except lineup_client.LineupError:
                self.lineup_view = None
            try:
                self.channel = radio_tune.channel_state()
            except Exception:
                self.channel = None
            GLib.idle_add(self._apply, statuses, rs, cat, link)
        threading.Thread(target=work, daemon=True).start()

    def _apply_lineup(self):
        text, tip = lineup_client.label(self.lineup_view)
        self.lineup_btn.set_label(text)
        self.lineup_btn.set_tooltip_text(f"Change lineup -- {tip}" if self.lineup_view else
                                         "Change lineup (shack-status isn't answering)")

    # ---- lineups (shack_lineup.py in hf_sync, through shack-status's local socket)
    def _mono(self, text):
        lbl = Gtk.Label(label=text, xalign=0, wrap=True, selectable=False)
        lbl.add_css_class("monospace")
        return lbl

    def _lineups_open(self):
        def work():
            try:
                v = lineup_client.lineups()
                GLib.idle_add(self._lineups_pick, v)
            except lineup_client.LineupError as e:
                GLib.idle_add(self.alert, "Can't read the lineups", str(e))
        threading.Thread(target=work, daemon=True).start()

    def _lineups_pick(self, v):
        act = (v.get("active") or {}).get("id")
        chains = "\n".join(f"{'●' if lu['id'] == act else ' '} {lu['name']}\n    {lineup_client.chain_text(lu)}"
                           for lu in v["lineups"])
        body = ("The shack sets the tuner and the KX3; the FT-991A is set here (asks your password). "
                "The coax switch and the amp's power come back as a list. Edit lineups in HBlinkX, Station.")
        # a vertical button stack shows the last response on top: add them bottom-up
        self.ask("Change lineup", body, [("no", "Close", None)] +
                 [(f"lu:{lu['id']}", ("● " if lu["id"] == act else "") + lu["name"], None) for lu in reversed(v["lineups"])],
                 lambda rid: rid.startswith("lu:") and self._lineup_plan(rid[3:]), extra=self._mono(chains))
        return False

    def _lineup_plan(self, lid):
        def work():
            try:
                p = lineup_client.plan(lid)
                GLib.idle_add(self._lineup_confirm, p)
            except lineup_client.LineupError as e:
                GLib.idle_add(self.alert, "Can't plan that lineup", str(e))
        threading.Thread(target=work, daemon=True).start()

    def _lineup_confirm(self, p):
        lu, steps = p["lineup"], p["steps"]
        todo = [s for s in steps if s["kind"] != "already"]
        head = f"Change to {lu['name']}?" if todo else f"The station is already {lu['name']}"
        body = lineup_client.chain_text(lu)
        if lu["radio"] == "ft991a" and self.switching:
            self.ask(head, body + "\n\nThe FT-991A is being handed over right now -- try again when it's done.",
                     [("ok", "OK", None)], lambda _r: None, extra=self._mono(lineup_client.steps_text(steps)))
            return False
        self.ask(head, body, [("no", "Cancel", None), ("yes", "Change" if todo else "Use it", "suggested")],
                 lambda rid: rid == "yes" and self._lineup_apply(lu), default="yes",
                 extra=self._mono(lineup_client.steps_text(steps)))
        return False

    def _lineup_apply(self, lu):
        self.lineup_btn.set_sensitive(False)
        self.lineup_btn.set_label("CHANGING…")

        def work():
            try:
                out = lineup_client.apply(lu["id"])
                GLib.idle_add(self._lineup_applied, lu, out)
            except lineup_client.LineupError as e:
                GLib.idle_add(lambda: (self.lineup_btn.set_sensitive(True), self.alert("Lineup not changed", str(e)), False)[-1])
        threading.Thread(target=work, daemon=True).start()

    def _lineup_applied(self, lu, out):
        self.lineup_btn.set_sensitive(True)
        steps = out["steps"]
        left = [s for s in steps if s["kind"] not in ("already", "done", "local")]

        def rest():
            if left:
                self.ask(f"{lu['name']}: left to do", "Do these before you transmit. The coax switch shows on the "
                         "lineup after the next transmit.", [("ok", "OK", None)], lambda _r: None, default="ok",
                         extra=self._mono(lineup_client.steps_text(left)))
            else:
                self.toast(f"{lu['name']}: all set")
            self.refresh()
        if any(s["kind"] == "local" for s in steps) and lu.get("setup"):
            self._after_setup = rest                 # the FT-991A first (it asks your password), then the list
            self._setup_start("ft991a", f"lineup {lu['name']}: setting the FT-991A…")
            self._setup_run("ft991a", lu["setup"])
        else:
            rest()
        return False

    def _open_amp(self):
        info = Gio.DesktopAppInfo.new(AMP_DESKTOP_ID)
        if info is None:
            self.toast("DN-AUTO Monitor's launcher isn't installed")
            return
        try:
            info.launch([], None)
        except GLib.Error as e:
            self.alert("Couldn't start DN-AUTO Monitor", e.message)

    def _open_hf_inbox(self):
        try:
            url = HF_INBOX_URL_FILE.read_text().strip()
        except OSError:
            url = ""
        if not url:
            if not HF_INBOX_DIR.is_dir():
                self.toast("No inbox to open -- put your HF dashboard's address in " + str(HF_INBOX_URL_FILE))
                return
            url = HF_INBOX_DIR.as_uri()
        try:
            Gio.AppInfo.launch_default_for_uri(url, None)
        except GLib.Error as e:
            self.alert("Couldn't open the HF inbox", e.message)

    def _apply_hf(self):
        color, text = hf_contact_summary()
        self.hf_light.set_color(color)
        self.hf_row.set_subtitle(text)

    def _apply_amp(self):
        color, text = amp_summary()
        self.amp_light.set_color(color)
        self.amp_row.set_subtitle(text)
        self.amp_tag.set_state(COLOR_TAG.get(color, "ghost"), "AMP ⚠" if color == "red" else "AMP")
        if color == "red":
            self.amp_row.add_css_class("error")
        else:
            self.amp_row.remove_css_class("error")

    def _setup_row(self, page, radio):
        """- SETUP - DATA | VOICE, then the TUNE key."""
        row = Gtk.Box(spacing=10)
        row.append(caption("SETUP"))
        sbtns = Gtk.Box(homogeneous=True, hexpand=True)
        sbtns.add_css_class("hwswitch")
        self.setup_btns[radio] = {}
        for name in SETUPS:
            b = hw(name.upper(), lambda r=radio, n=name: self._setup_clicked(r, n))
            sbtns.append(b)
            self.setup_btns[radio][name] = b
        row.append(sbtns)
        t = hw("TUNE", lambda r=radio: self._tune_clicked(r))
        t.set_tooltip_text("Set a frequency and send a 10 W tone so the tuner can match")
        t.set_size_request(110, -1)
        row.append(t)
        self.tune_btns[radio] = t
        # the tuner in MANUAL: press its TUNE, then key 10 W within 30 s (through shack-status)
        a = hw("ATU", lambda _b=None: self._atu_tune())
        a.set_tooltip_text("Tuner in MANUAL: press its TUNE, then key a 10 W carrier within 30 s "
                           "(the tuner holds the amp in bypass while it tunes)")
        row.append(a)
        self.atu_btns = getattr(self, "atu_btns", []) + [a]
        page.append(row)

    def _atu_tune(self):
        for b in self.atu_btns:
            b.set_sensitive(False); b.set_label("WAIT…")
        self.toast("Tuner TUNE: key a 10 W carrier now (30 s)")

        def work():
            try:
                r = lineup_client.request("POST", "/tuner/press", {"wait_s": 30}, timeout=70)
                msg = r.get("summary") or "done"
            except lineup_client.LineupError as e:
                msg = str(e)
            GLib.idle_add(done, msg)

        def done(msg):
            for b in self.atu_btns:
                b.set_sensitive(True); b.set_label("ATU")
            self.toast(f"Tuner: {msg}")
            return False
        threading.Thread(target=work, daemon=True).start()

    def _apply_setup(self):
        for radio in SETUP_RADIOS:
            self._apply_setup_one(radio)

    def _apply_setup_one(self, radio):
        if radio in self.setup_busy:
            return
        info = self.setup_info[radio]
        saved, cur, since = profile_state(radio)
        if not os.access(RADIO_PROFILE, os.X_OK):
            info.set_label("RADIO-PROFILE ISN'T INSTALLED")
        elif not saved:
            info.set_label(f"NO SETUPS SAVED YET -- MENU › SAVE {SETUP_RADIOS[radio]} SETUP…")
        else:
            when = since[11:16] if since and len(since) >= 16 else ""
            info.set_label(f"SET FOR {cur.upper()}" + (f" AT {when}" if when else "")
                           if cur else "SETUP UNKNOWN")
        self.setup_tag[radio].set_state("lit-cyan" if cur else "ghost", (cur or "setup").upper())
        for name, b in self.setup_btns[radio].items():
            b.set_sensitive(name in saved and not (radio == "ft991a" and self.switching))
            if name == cur:
                b.add_css_class("current")
            else:
                b.remove_css_class("current")

    def _apply_screens(self, cat, link):
        tx = False
        for radio, (st, err) in cat.items():
            scr = self.screens[radio]
            scr.set_radio(st, err)
            keyed = bool(st and st["tx"])
            scr.tx.set_state("tx" if keyed else "ghost")
            tx = tx or keyed
        tx = tx or bool(self.tuning)
        if link:
            self.link_tag.set_state("lit-green", f"LINKED {link}")
        else:
            self.link_tag.set_state("ghost", "LINK")
        self.lcd.set_lamp("tx" if tx else "rx" if link else "off")
        for radio, lab in self.last_tune.items():
            mem = radio_tune.tune_memories(radio, keep=1)
            if mem and radio not in self.tuning:
                m = mem[0]
                import time as _t
                when = (_t.strftime("%H:%M" if _t.time() - m["t"] < 20 * 3600 else "%a %H:%M",
                                    _t.localtime(m["t"])) if m.get("t") else "")
                got = f"SWR {m['swr']:.1f}" if m.get("swr") is not None else "no power seen"
                via = " · HF DESK" if m.get("by") == "hblinkx" else ""
                mhz = f"{m['hz'] / 1e6:.4f}".rstrip("0").rstrip(".")
                lab.set_label(f"LAST TUNE {mhz} · {got} · {when}{via}".upper())
            elif not mem:
                lab.set_label("")

    def _apply(self, statuses, rs, cat=None, link=None):
        self._polling = False
        self._apply_amp()
        self._apply_hf()
        self._apply_setup()
        self._apply_lineup()
        paused = set()
        if rs is not None:
            self._apply_radio(rs)
            paused = set(shack_mode.paused_units(rs))

        good = bad = other = 0
        for name, w in self.rows.items():
            st = statuses.get(name)
            if st is None:
                continue
            row, light = w["row"], w["light"]
            if name in self.busy:
                continue
            if name in paused and st.active_state == "inactive":
                light.set_color("dim")
                row.set_subtitle(f"PAUSED ({rs.mode} mode) · {sq.format_since(rs.since)}")
                row.remove_css_class("error")
                continue
            if st.error:
                light.set_color("dim")
                row.set_subtitle(f"UNKNOWN · {st.error}")
                continue
            light.set_color(CATEGORY_COLOR[st.category])
            row.set_subtitle(f"{CATEGORY_LABEL[st.category]} ({st.sub_state}) · {sq.format_since(st.since)}")
            if st.category == sq.BAD:
                row.add_css_class("error")
            else:
                row.remove_css_class("error")
            if st.category == sq.GOOD:
                good += 1
            elif st.category == sq.BAD:
                bad += 1
            else:
                other += 1

        total = len(self.rows) - len(paused & set(self.rows))
        if bad:
            word, color = f"{bad} DOWN", "red"
        elif other:
            word, color = f"{other} NOT RUNNING", "amber"
        elif good == total and total:
            word, color = "ALL GO", "green"
        else:
            word, color = "CHECKING", "dim"
        self.lcd.set_state(word, color)
        self.banner.set_label(f"SERVICES  ·  {word}" if color != "dim" else "SERVICES")
        tint(self.banner, None if color == "green" else color)
        if cat is not None:
            self._apply_screens(cat, link)

        for action, nid, title, body, urgent in self.notifier.update(
                {n: s for n, s in statuses.items() if n not in self.busy}, paused,
                rs.owner if rs else None):
            if action == "send":
                n = Gio.Notification.new(title)
                if body:
                    n.set_body(body)
                n.set_priority(Gio.NotificationPriority.URGENT if urgent else Gio.NotificationPriority.NORMAL)
                n.set_default_action("app.show")
                self.app.send_notification(nid, n)
            else:
                self.app.withdraw_notification(nid)
        return False

    def _apply_mercury(self):
        """Every second, from the live status (no I/O here): the HEARS meters and lamp,
        the link line, the audio line, warnings, and the busy detector's lamp."""
        v = self.merc.view()
        ch = self.channel
        self.busy_tag.set_visible(ch is not None)
        if ch is not None:
            self.busy_tag.set_state("lit-amber" if ch == "busy" else "ghost", "BUSY" if ch == "busy" else "CLEAR")
            self.busy_tag.set_tooltip_text("Mercury's busy detector hears someone on its frequency -- TUNE there waits"
                                           if ch == "busy" else "Mercury's busy detector: the channel is clear")
        sync = v.get("ok") and v.get("sync")
        home = v.get("home") or "AG7JC"
        peer = v.get("peer") if sync and v.get("peer") else "STATION"
        self.hear_box.set_visible(bool(sync))

        def lit(snr):                         # -10 .. +20 dB across 15 segments
            return 0 if snr is None else max(0, min(15, round((snr + 10) / 2)))

        def db(snr):
            return "--" if snr is None else f"{snr:+.1f} DB"
        self.hear_us.cap.set_label(f"{home} HEARS")
        self.hear_them.cap.set_label(f"{peer} HEARS")
        if sync:
            self.hear_us.set(lit(v["us"]), db(v["us"]))
            them = v["them"]
            self.hear_them.set(lit(them), db(them) if them is not None else (v["them_mode"] or "--"))
        self.hears_tag.set_state("lit-green" if sync and v["them"] is not None else "ghost", f"{peer} HEARS US")
        bits = []
        if sync:
            if v.get("bps"):
                bits.append(f"{v['bps']} BPS")
            if v.get("mode"):
                bits.append(v["mode"])
        self.merc_link.set_label(" · ".join(bits))
        self.merc_link.set_visible(bool(bits))
        if v.get("ok"):
            def card(d):
                return (d or "?").replace("plughw:", "").replace("CARD=", "").replace(",DEV=0", "")
            a = ["AUDIO FAILED" if not v["audio_ok"] else f"AUDIO {card(v['capture'])}"]
            if v["playback"] and v["playback"] != v["capture"]:
                a.append(f"OUT {card(v['playback'])}")
            if v["tx_peak"] is not None:
                a.append(f"TX PEAK {v['tx_peak']:.1f} DBFS")
            if v["tx_gain"] is not None:
                a.append(f"GAIN {v['tx_gain']:g} DB")
            self.merc_audio.set_label(" · ".join(a))
        else:
            self.merc_audio.set_label("")
        self.merc_audio.set_visible(bool(v.get("ok")))
        # warnings: only while Mercury has the radio, or it says nothing useful
        owner = self.radio.owner if self.radio else None
        warns = v["warnings"] if owner in ("mercury", "pat", None) else []
        self.merc_warn.set_label("\n".join(w.upper() for w in warns))
        self.merc_warn.set_visible(bool(warns))
        tint(self.merc_warn, "amber" if warns else None)
        return True

    def _apply_radio(self, rs):
        self.radio = rs
        if self.switching:
            return
        color = OWNER_COLOR.get(rs.owner, "dim")
        self.radio_light.set_color(color)
        self.radio_light.set_label(shack_mode.MODE_LABEL.get(rs.owner, rs.owner.upper()))
        text = shack_mode.MODE_TEXT.get(rs.owner, rs.owner)
        if rs.owner == "conflict":
            text = f"{text}: {', '.join(rs.owners)}"
        self.radio_lbl.set_label(text.upper())
        tint(self.radio_lbl, color if color != "dim" else None)
        n = len(rs.outbox or [])
        self.msg_tag.set_state("lit-amber" if n else "ghost", f"MSG {n}")
        info = []
        if rs.mode and rs.since:
            info.append(f"since {rs.since:%a %H:%M}")
        if rs.owner == "pat":
            info.append(f"back to MERCURY at {rs.until:%a %H:%M}" if rs.until else "no switch-back set")
            info.append("HF Contact & mail wait")
        if rs.apps:
            info.append("open: " + ", ".join(rs.apps))
        if rs.outbox:
            info.append(f"{len(rs.outbox)} to send")
        self.radio_info.set_label((" · ".join(info) or " ").upper())
        tint(self.radio_info, "amber" if rs.outbox else None)
        for mode, b in self.mode_btns.items():
            b.set_sensitive(True)
            if mode == rs.owner:
                b.add_css_class("current")
            else:
                b.remove_css_class("current")

    # ------------------------------------------------------------- dialogs

    def ask(self, heading, body, responses, on_response, default=None, extra=None):
        """responses: [(id, label, style)]; the first is the cancel/close one."""
        styles = {"suggested": Adw.ResponseAppearance.SUGGESTED,
                  "destructive": Adw.ResponseAppearance.DESTRUCTIVE}
        if hasattr(Adw, "AlertDialog"):
            d = Adw.AlertDialog(heading=heading, body=body)
        else:
            d = Adw.MessageDialog(transient_for=self.win, heading=heading, body=body)
        for rid, label, style in responses:
            d.add_response(rid, label)
            if style:
                d.set_response_appearance(rid, styles[style])
        d.set_close_response(responses[0][0])
        if default:
            d.set_default_response(default)
        if extra is not None:
            d.set_extra_child(extra)
        d.connect("response", lambda _d, rid: on_response(rid))
        self.last_dialog = d                 # for the test harness
        if hasattr(Adw, "AlertDialog"):
            d.present(self.win)
        else:
            d.present()
        return d

    def alert(self, heading, body):
        self.ask(heading, body, [("ok", "OK", None)], lambda _r: None, default="ok")

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=text, timeout=3))

    def _password_dialog(self, prompt, reply):
        """Shown for every sudo password request (restart and radio switch)."""
        self.show()
        self._auth_tries += 1
        pw = Adw.PasswordEntryRow(title="Password")
        pw.set_activates_default(True)          # Enter = Authenticate
        self.last_password_row = pw          # for the test harness
        box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        box.add_css_class("boxed-list")
        box.append(pw)
        what = self._auth_label or "This needs administrator rights."
        retry = "\n\nThat password didn't work -- try again." if self._auth_tries > 1 else ""
        replied = {"done": False}

        def respond(rid):
            if replied["done"]:
                return
            replied["done"] = True
            text = pw.get_text() if rid == "ok" else ""
            pw.set_text("")
            reply(rid == "ok", text)

        self.ask("Authentication required", f"{what}{retry}",
                 [("cancel", "Cancel", None), ("ok", "Authenticate", "suggested")],
                 respond, default="ok", extra=box)
        GLib.idle_add(lambda: (pw.grab_focus(), False)[1])

    # --------------------------------------------------------------- restart

    def _confirm_restart(self, service, on_done=None):
        if service in self.busy:
            return
        self.ask(f"Restart {service}?",
                 "This briefly interrupts it. You'll be asked for your password.",
                 [("no", "Cancel", None), ("yes", "Restart", "destructive")],
                 lambda rid: rid == "yes" and self._restart(service, on_done), default="yes")

    def _restart(self, service, on_done=None):
        self.busy.add(service)
        w = self.rows.get(service)
        if w:
            w["btn"].set_sensitive(False)
            w["row"].set_subtitle("restarting…")
            w["light"].set_color("amber")
        self._auth_label = f"Restart {service}"
        self._auth_tries = 0

        def work():
            r = sq.restart_service(service, askpass_env=self.askpass.env())
            GLib.idle_add(self._restart_done, service, r, on_done)
        threading.Thread(target=work, daemon=True).start()

    def _restart_done(self, service, r, on_done):
        self.busy.discard(service)
        self._auth_label = ""
        w = self.rows.get(service)
        if w:
            w["btn"].set_sensitive(True)
        if r.success:
            self.toast(f"{service} restarted")
        else:
            self.alert("Restart failed", f"{service}:\n\n{r.message}")
        self.refresh()
        if on_done:
            on_done()
        return False

    # ------------------------------------------------------------ radio switch

    def _switch_mode(self, mode):
        if self.switching:
            return
        rs = self.radio
        label = shack_mode.MODE_LABEL[mode]
        if mode == "pat":
            if rs and rs.apps:
                self.alert("Close the apps first",
                           f"{', '.join(rs.apps)} is still open and using the radio.\n\n"
                           f"Close it, then press {label} again.")
                return
            self._ask_pat(rs)
            return
        if rs and rs.owner == mode:
            return
        if rs and mode != "apps" and rs.apps:
            self.alert("Close the apps first",
                       f"{', '.join(rs.apps)} is still open and using the radio.\n\n"
                       f"Close it, then press {label} again.")
            return
        if mode == "mercury" and rs and rs.outbox:
            shown = "\n".join("   " + f for f in rs.outbox[:10])
            more = f"\n   …and {len(rs.outbox) - 10} more" if len(rs.outbox) > 10 else ""
            body = (f"{len(rs.outbox)} message(s) will TRANSMIT as soon as Mercury starts:\n\n"
                    f"{shown}{more}")
            yes = "Start Mercury and send"
        else:
            body = f"Hand the FT-991A to {shack_mode.MODE_TEXT[mode]}?\n\nYou'll be asked for your password."
            yes = f"Switch to {label}"
        self.ask(f"Switch radio to {label}?", body,
                 [("no", "Cancel", None), ("yes", yes, "suggested")],
                 lambda rid: rid == "yes" and self._do_switch(mode), default="yes")

    def _ask_pat(self, rs):
        """PAT: how long Pat answers before Mercury goes back to the
        connector -- a length, or until a time. Pressed again while Pat is
        on, it just changes the end."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        names = [n for n, _ in shack_mode.PAT_CHOICES] + ["Until a time…"]
        pick = Gtk.DropDown.new_from_strings(names)
        pick.set_selected(2)                                   # 4 hours
        box.append(pick)
        at = Gtk.Entry(placeholder_text="21:00  (24-hour, this computer's time)", visible=False)
        box.append(at)
        pick.connect("notify::selected", lambda d, _p: at.set_visible(d.get_selected() == len(names) - 1))
        self._pat_widgets = (pick, at)                         # for the test harness
        again = rs is not None and rs.owner == "pat"
        if again:
            heading = "Change when Pat mode ends?"
            body = ("Pat keeps listening; this only moves the switch back to MERCURY.\n\n"
                    "You'll be asked for your password.")
            yes = "Set"
        else:
            heading = "Let Pat answer on Mercury?"
            body = ("Pat listens for Winlink peer-to-peer connections to this station. "
                    "HF Contact echo tests, guest messages and field-station mail wait until it "
                    "switches back to MERCURY on its own.\n\nYou'll be asked for your password.")
            yes = "Switch to PAT"

        def done(rid):
            if rid != "yes":
                return
            i = pick.get_selected()
            if i < len(shack_mode.PAT_CHOICES):
                when = shack_mode.PAT_CHOICES[i][1]
            else:
                when = at.get_text().strip()
                if not re.fullmatch(r"([01]?[0-9]|2[0-3]):[0-5][0-9]", when):
                    self.alert("Pick a time like 21:00", f"Couldn't read {when!r} as a time of day.")
                    return
            self._do_switch("pat", when)
        self.ask(heading, body, [("no", "Cancel", None), ("yes", yes, "suggested")], done,
                 default="yes", extra=box)

    # ------------------------------------------------------------------ tune

    def _tune_clicked(self, radio):
        if radio in self.setup_busy or (radio == "ft991a" and self.switching):
            return
        s = radio_tune.radio_settings(radio)

        def work():
            try:
                rig = radio_tune.Rig(s["rigctld"])
                f = int(float(rig.cmd("f")))
                rig.s.close()
                GLib.idle_add(self._ask_tune, radio, f, None)
            except Exception as e:
                GLib.idle_add(self._ask_tune, radio, None, str(e))
        threading.Thread(target=work, daemon=True).start()

    def _ask_tune(self, radio, freq, err):
        rname = SETUP_RADIOS[radio]
        if err:
            self.alert(f"Can't reach the {rname}", f"{err}\n\nIs its rigctld running?")
            return False
        who = radio_tune.mercury_link() if radio == "ft991a" else None
        if who:
            self.alert("Mercury is linked", f"Mercury is linked with {who} right now. A tune stops Mercury and "
                       "would cut the link -- wait for it to finish.")
            return False
        s = radio_tune.radio_settings(radio)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        anyway = None
        if radio == "ft991a" and self.channel == "busy":
            warn = Gtk.Label(wrap=True, xalign=0, label="⚠ CHANNEL BUSY: Mercury's busy detector hears someone on "
                             f"{freq / 1e6:.4f} MHz. A tone here would key over them. Another frequency is fine."
                             if freq else "⚠ CHANNEL BUSY: Mercury's busy detector hears someone.")
            warn.add_css_class("caption")
            warn.add_css_class("error")
            box.append(warn)
            anyway = Gtk.CheckButton(label="Tune here anyway (I can hear it's clear)")
            box.append(anyway)
        lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        lb.add_css_class("boxed-list")
        fe = Adw.EntryRow(title="Frequency, MHz")
        fe.set_text(f"{freq / 1e6:.4f}".rstrip("0").rstrip(".") if freq else "")
        lb.append(fe)
        box.append(lb)
        # memory channels: the last frequencies this radio was tuned on, with the SWR it got
        mems = radio_tune.tune_memories(radio)
        if mems:
            box.append(caption("MEMORY"))
            flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=4,
                               column_spacing=6, row_spacing=6, homogeneous=True)
            for i, m in enumerate(mems, 1):
                mhz = f"{m['hz'] / 1e6:.4f}".rstrip("0").rstrip(".")
                swr = f"  ·  {m['swr']:.1f}" if m.get("swr") is not None else ""
                b = hw(f"CH{i:02d} {mhz}{swr}", lambda t=mhz: fe.set_text(t), "small", "mem-ch")
                b.set_tooltip_text(f"{mhz} MHz" + (f", SWR {m['swr']:.1f} last time" if swr else ""))
                flow.append(b)
            box.append(flow)
        secs_names = ["5 seconds", "10 seconds", "20 seconds"]
        secs = Gtk.DropDown.new_from_strings(secs_names)
        secs.set_selected(1)
        box.append(secs)
        standby = None
        watch_ok = True
        if s["amp"]:
            fw = radio_tune.amp_forward()
            watch_ok = fw is not None
            note = Gtk.Label(wrap=True, xalign=0)
            note.add_css_class("caption")
            note.set_label("Amp watchdog ON: DN-AUTO sees the amp; the tune stops at once if it shows "
                           "over 50 W forward." if watch_ok else
                           "⚠ DN-AUTO Monitor isn't running, so the amp can't be watched. "
                           "Only tune if you're sure the amp is in STANDBY.")
            if not watch_ok:
                note.add_css_class("error")
            box.append(note)
            standby = Gtk.CheckButton(label="The amp is in STANDBY (bypassed)")
            box.append(standby)
        self._tune_widgets = (fe, secs, standby)                   # for the test harness
        if radio == "ft991a":
            body = ("QSY, then a 10 W tone into DATA-USB so the tuner can match. Power goes back to what it "
                    "was and the radio stays on the new frequency.\n\nMercury (and the connector or Pat mode "
                    "on it) is stopped for the tune and started again after -- you'll be asked for your "
                    "password.")
        else:
            body = ("QSY, then a 10 W tone (DATA mode) so the tuner can match. Power and mode go back to what "
                    "they were; the radio stays on the new frequency.\n\nThe KX3 drives the amp: put the amp "
                    "in STANDBY first.")

        def done(rid):
            if rid != "yes":
                return
            try:
                hz = radio_tune.parse_freq(fe.get_text())
            except radio_tune.TuneError as e:
                self.alert("Frequency?", str(e))
                return
            if not radio_tune.in_band(hz):
                self.alert("Not an amateur frequency", f"{hz / 1e6:.4f} MHz isn't inside a US amateur band.")
                return
            n = (5, 10, 20)[secs.get_selected()]
            self._tune_run(radio, hz, n, no_watchdog=s["amp"] and not watch_ok,
                           even_if_busy=bool(anyway and anyway.get_active()))

        d = self.ask(f"QSY and tune the {rname}?", body,
                     [("no", "Cancel", None), ("yes", "Tune", "destructive" if s["amp"] else "suggested")],
                     done, default="yes", extra=box)
        if standby is not None:
            d.set_response_enabled("yes", False)
            standby.connect("toggled", lambda c: d.set_response_enabled("yes", c.get_active()))
        return False

    def _tune_run(self, radio, hz, secs, no_watchdog=False, even_if_busy=False):
        rname = SETUP_RADIOS[radio]
        self._setup_start(radio, f"TUNING THE {rname} ON {hz / 1e6:.4f} MHZ…")
        self.tuning.add(radio)
        scr = self.screens[radio]
        scr.set_radio({"hz": hz, "mode": "TUNE", "pb": 0, "tx": False})
        scr.pwr.set(0, "")
        scr.swr.set(0, "")
        scr.meters.set_visible(True)
        t = self.tune_btns[radio]
        t.set_label("TUNING…")
        t.add_css_class("keyed")
        t.set_sensitive(False)
        if radio == "ft991a":
            self.switching = True                          # MERCURY/PAT buttons wait
            for b in self.mode_btns.values():
                b.set_sensitive(False)
        self._auth_label = f"Stop Mercury for a {rname} tune, then start it again"
        self._auth_tries = 0
        cmd = [sys.executable, str(HERE / "radio_tune.py"), radio, str(hz), "--secs", str(secs)]
        if no_watchdog:
            cmd.append("--no-amp-watchdog")
        if even_if_busy:
            cmd.append("--even-if-busy")

        def work():
            lines = []
            try:
                p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                     env=self._rp_env(), stdin=subprocess.DEVNULL)
                for line in p.stdout:
                    line = line.rstrip()
                    lines.append(line)
                    GLib.idle_add(self._tune_line, radio, line)
                code = p.wait(timeout=120)
            except (OSError, subprocess.TimeoutExpired) as e:
                code, lines = -1, lines + [str(e)]
            GLib.idle_add(self._tune_done, radio, code, lines)
        threading.Thread(target=work, daemon=True).start()

    def _tune_line(self, radio, line):
        scr = self.screens[radio]
        got = radio_tune.parse_meter(line)
        if got:
            watts, swr = got
            scr.set_meter(watts, swr)
            keyed = " PTT 1 " in f" {line} " or watts > 0.5
            scr.tx.set_state("tx" if keyed else "ghost")
            self.lcd.set_lamp("tx" if keyed else "off")
        else:
            self.setup_info[radio].set_label(line.strip()[:120].upper())
        return False

    def _tune_done(self, radio, code, lines):
        rname = SETUP_RADIOS[radio]
        self._auth_label = ""
        self.tuning.discard(radio)
        scr = self.screens[radio]
        scr.tx.set_state("ghost")
        t = self.tune_btns[radio]
        t.set_label("TUNE")
        t.remove_css_class("keyed")
        t.set_sensitive(True)
        if radio == "ft991a":
            self.switching = False
        self._setup_done(radio)
        summary = next((l for l in reversed(lines) if l.startswith(("TUNED:", "TUNE:"))), "")
        if code == 0 and summary.startswith("TUNED:"):
            self.toast(f"{rname} tuned: {summary[7:].strip()}")
        else:
            self.alert(f"{rname} tune", "\n".join(lines[-16:]) or "radio-tune gave no output")
        self.refresh()
        return False

    # ------------------------------------------------------- data/voice setup

    def _rp_env(self):
        # shack-mode (run by radio-profile for the handover) asks for the
        # password through this window, same as the MERCURY/APPS buttons
        return dict(os.environ, SUDO_ASKPASS=str(HERE / "shack_askpass_client.py"),
                    SHACK_MODE_ASKPASS="1", SHACK_ASKPASS_SOCK=self.askpass.path)

    def _setup_clicked(self, radio, name):
        if radio in self.setup_busy or (radio == "ft991a" and self.switching):
            return
        self._setup_start(radio, f"reading the {SETUP_RADIOS[radio]} to compare with {name.upper()}…")

        def work():
            try:
                r = subprocess.run([RADIO_PROFILE, radio, name, "--dry-run"], capture_output=True,
                                   text=True, timeout=90, stdin=subprocess.DEVNULL)
                out = (r.stdout or "") + (r.stderr or "")
                plan = parse_plan(out) if r.returncode == 0 else None
            except (OSError, subprocess.TimeoutExpired) as e:
                out, plan = str(e), None
            GLib.idle_add(self._setup_confirm, radio, name, plan, out)
        threading.Thread(target=work, daemon=True).start()

    def _setup_start(self, radio, text):
        self.setup_busy.add(radio)
        for b in self.setup_btns[radio].values():
            b.set_sensitive(False)
        self.setup_info[radio].set_label(text)

    def _setup_done(self, radio):
        self.setup_busy.discard(radio)
        self._apply_setup_one(radio)

    def _setup_confirm(self, radio, name, plan, out):
        label, rname = name.upper(), SETUP_RADIOS[radio]
        if plan is None:
            self._setup_done(radio)
            self.alert(f"Couldn't read the {rname}", out.strip()[-1200:] or "radio-profile failed")
            return False
        hand = ""
        if radio == "ft991a":
            hand = {"voice": "\n\nMercury is taken off the radio first, so queued mail can't go out with voice settings.",
                    "data": "\n\nThen the radio goes back to Mercury."}.get(name, "")
        notes = [l for l in out.splitlines() if l.startswith("⚠")]
        if not plan:
            if radio == "ft991a" and name == "data":
                body = f"The radio already matches {label}.\n\nHand it back to Mercury?"
            else:
                self._setup_done(radio)
                if notes:
                    self.alert(f"{rname} already set for {label}", "\n".join(n.lstrip("⚠ ") for n in notes))
                else:
                    self.toast(f"{rname} already set for {label}")
                return False
        else:
            shown = "\n".join(plan[:14]) + (f"\n…and {len(plan) - 14} more" if len(plan) > 14 else "")
            body = f"{len(plan)} change(s):\n\n{shown}{hand}"
        self.ask(f"Set the {rname} for {label}?", body,
                 [("no", "Cancel", None), ("yes", f"Set {label}", "suggested")],
                 lambda rid: self._setup_run(radio, name) if rid == "yes" else self._setup_done(radio),
                 default="yes")
        return False

    def _setup_run(self, radio, name):
        rname = SETUP_RADIOS[radio]
        self.setup_info[radio].set_label(f"setting the {rname} for {name.upper()}…")
        self._auth_label = f"Set the {rname} for {name.upper()} (radio handover)"
        self._auth_tries = 0

        def work():
            try:
                r = subprocess.run(["script", "-qec", f"{RADIO_PROFILE} {radio} {name} -y", "/dev/null"],
                                   capture_output=True, text=True, timeout=180, env=self._rp_env(),
                                   stdin=subprocess.DEVNULL)
                ok, out = r.returncode == 0, (r.stdout or "") + (r.stderr or "")
            except (OSError, subprocess.TimeoutExpired) as e:
                ok, out = False, str(e)
            GLib.idle_add(self._setup_finished, radio, name, ok, out)
        threading.Thread(target=work, daemon=True).start()

    def _setup_finished(self, radio, name, ok, out):
        self._auth_label = ""
        out = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out).replace("\r", "").strip()
        rname = SETUP_RADIOS[radio]
        self._setup_done(radio)
        notes = [l.lstrip("⚠ ") for l in out.splitlines() if l.startswith("⚠")]
        if ok and notes:
            self.alert(f"{rname} set for {name.upper()} -- one thing to do by hand", "\n".join(notes))
        elif ok:
            self.toast(f"{rname} set for {name.upper()}")
        else:
            self.alert(f"{rname} not fully set for {name.upper()}", out[-1500:])
        then, self._after_setup = getattr(self, "_after_setup", None), None
        if then:
            then()
        self.refresh()
        return False

    def save_setup(self, radio, name):
        rname = SETUP_RADIOS[radio]
        what = ("every menu setting, power, mic gain, processor, VOX, monitor and mode" if radio == "ft991a" else
                "power, mic gain, compression, monitor, ESSB, mode and the KX3 menu settings CAT can reach "
                "(VOX is noted so you're reminded to set it by hand)")
        self.ask(f"Save the {rname}'s current setup as {name.upper()}?",
                 f"Reads {what} from the {rname} as it is right now and stores them as {name.upper()}, "
                 f"replacing the saved one.",
                 [("no", "Cancel", None), ("yes", "Save", "suggested")],
                 lambda rid: rid == "yes" and self._save_setup_run(radio, name), default="yes")

    def _save_setup_run(self, radio, name):
        self._setup_start(radio, f"reading the {SETUP_RADIOS[radio]} to save as {name.upper()}…")

        def work():
            try:
                r = subprocess.run([RADIO_PROFILE, radio, "save", name], capture_output=True, text=True,
                                   timeout=90, stdin=subprocess.DEVNULL)
                ok, out = r.returncode == 0, (r.stdout or "") + (r.stderr or "")
            except (OSError, subprocess.TimeoutExpired) as e:
                ok, out = False, str(e)
            GLib.idle_add(lambda: (self._setup_done(radio),
                                   self.toast(f"{SETUP_RADIOS[radio]} saved as {name.upper()}") if ok
                                   else self.alert("Not saved", out.strip()[-800:]), False)[-1])
        threading.Thread(target=work, daemon=True).start()

    def _do_switch(self, mode, when=None):
        label = shack_mode.MODE_LABEL[mode]
        self.switching = True
        self.radio_lbl.set_label(f"switching to {label}…")
        tint(self.radio_lbl, "amber")
        self.radio_light.set_color("amber")
        for b in self.mode_btns.values():
            b.set_sensitive(False)
        self._auth_label = f"Switch the FT-991A to {label} ({shack_mode.MODE_TEXT[mode]})"
        self._auth_tries = 0

        def work():
            r = shack_mode.switch(mode, extra_env={"SHACK_ASKPASS_SOCK": self.askpass.path}, when=when)
            GLib.idle_add(self._switch_done, mode, r)
        threading.Thread(target=work, daemon=True).start()

    def _switch_done(self, mode, r):
        self.switching = False
        self._auth_label = ""
        label = shack_mode.MODE_LABEL[mode]
        if not r.success:
            self.alert("Radio not switched", r.message[-1500:])
        elif "!!" in r.message:
            self.alert(f"Radio: {label}", r.message[-1500:])   # worked, but shack-mode had something to say
        else:
            self.toast(f"FT-991A → {label}")
        self.refresh()
        return False

    # ------------------------------------------------------------ live log

    def _open_log(self, service):
        LogWindow(self, service)

    # ------------------------------------------------------------ lifecycle

    def show(self):
        self.app.release_bg()
        self.win.set_visible(True)
        self.win.present()

    def _on_close(self, _w):
        if self.app.quitting:
            return False
        self.app.hold_bg()
        self.win.set_visible(False)
        if not getattr(self, "_told_bg", False):
            self._told_bg = True
            n = Gio.Notification.new("Shack Services is still watching")
            n.set_body("You'll get a notification if a service fails. Open Shack Services to see the "
                       "window again, or Quit from its menu.")
            n.set_default_action("app.show")
            self.app.send_notification("bg", n)
        return True


class LogWindow:
    """Live journal for one service: the last 200 lines, then follows."""

    MAX_LINES = 4000

    def __init__(self, main, service):
        self.main = main
        self.service = service
        self.proc = None
        self.q = queue.Queue()
        self.alive = True

        w = Adw.Window(title=f"Log — {service}", default_width=820, default_height=520,
                       transient_for=main.win, application=main.app)
        w.connect("close-request", self._close)
        self.win = w
        header = Adw.HeaderBar(title_widget=Adw.WindowTitle(title=service, subtitle="live journal"))
        self.follow = Gtk.ToggleButton(icon_name="go-bottom-symbolic", active=True,
                                       tooltip_text="Follow new lines")
        header.pack_start(self.follow)
        rb = Gtk.Button(label="Restart", tooltip_text=f"Restart {service}")
        rb.add_css_class("destructive-action")
        rb.connect("clicked", lambda _b: main._confirm_restart(service))
        header.pack_end(rb)
        cb = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy the log")
        cb.connect("clicked", lambda _b: self._copy())
        header.pack_end(cb)

        self.view = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                                 wrap_mode=Gtk.WrapMode.NONE)
        self.view.add_css_class("log")
        for m in ("left", "right", "top", "bottom"):
            getattr(self.view, f"set_{m}_margin")(8)
        self.buf = self.view.get_buffer()
        self.err_tag = self.buf.create_tag("err", foreground=RED)
        self.end = self.buf.create_mark("end", self.buf.get_end_iter(), False)
        sw = Gtk.ScrolledWindow(vexpand=True, child=self.view)
        tv = Adw.ToolbarView()
        tv.add_top_bar(header)
        self.toasts = Adw.ToastOverlay(child=sw)
        tv.set_content(self.toasts)
        w.set_content(tv)
        w.present()
        self._start()
        GLib.timeout_add(250, self._drain)

    def _start(self):
        try:
            self.proc = subprocess.Popen(sq.follow_log_cmd(self.service), stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True, bufsize=1)
        except OSError as e:
            self.q.put(f"(couldn't run journalctl: {e})\n")
            return
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()

    def _read(self, proc):
        for line in proc.stdout:
            self.q.put(line)
        self.q.put(None)

    def _drain(self):
        if not self.alive:
            return False
        lines = []
        ended = False
        try:
            while True:
                item = self.q.get_nowait()
                if item is None:
                    ended = True
                    break
                lines.append(item)
        except queue.Empty:
            pass
        for line in lines:
            low = line.lower()
            if any(k in low for k in ("error", "failed", "failure", "fatal")):
                self.buf.insert_with_tags(self.buf.get_end_iter(), line, self.err_tag)
            else:
                self.buf.insert(self.buf.get_end_iter(), line)
        if self.buf.get_line_count() > self.MAX_LINES:
            cut = self.buf.get_iter_at_line(self.buf.get_line_count() - self.MAX_LINES)
            cut = cut[1] if isinstance(cut, tuple) else cut
            self.buf.delete(self.buf.get_start_iter(), cut)
        if lines and self.follow.get_active():
            self.view.scroll_mark_onscreen(self.end)
        if ended:
            self.buf.insert(self.buf.get_end_iter(), "\n(journalctl stopped -- close and reopen to follow again)\n")
            return False
        return True

    def _copy(self):
        text = self.buf.get_text(self.buf.get_start_iter(), self.buf.get_end_iter(), False)
        Gdk.Display.get_default().get_clipboard().set(text)
        self.toasts.add_toast(Adw.Toast(title="Log copied", timeout=2))

    def _close(self, _w):
        self.alive = False
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        return False


class ShackApp(Adw.Application):
    def __init__(self):
        flags = getattr(Gio.ApplicationFlags, "DEFAULT_FLAGS", Gio.ApplicationFlags.FLAGS_NONE)
        super().__init__(application_id=APP_ID, flags=flags)
        self.window = None
        self.quitting = False
        self._held = False
        for name, cb in (("show", lambda: self.window and self.window.show()),
                         ("editlist", self._edit_list),
                         ("quit", self._quit)):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda _a, _p, cb=cb: cb())
            self.add_action(a)
        for radio in SETUP_RADIOS:
            for name in SETUPS:
                a = Gio.SimpleAction.new(f"save-{radio}-{name}", None)
                a.connect("activate", lambda _a, _p, r=radio, n=name: self.window and self.window.save_setup(r, n))
                self.add_action(a)

    def do_activate(self):
        if self.window:
            self.window.show()
            return
        self.window = ShackWindow(self)

    def hold_bg(self):
        if not self._held:
            self.hold()
            self._held = True

    def release_bg(self):
        if self._held:
            self._held = False
            self.release()

    def _edit_list(self):
        load_services()      # make sure the file exists
        f = Gio.File.new_for_path(str(CONFIG))
        if hasattr(Gtk, "FileLauncher"):
            Gtk.FileLauncher.new(f).launch(self.window.win if self.window else None, None, None, None)
        else:
            subprocess.Popen(["xdg-open", str(CONFIG)])
        if self.window:
            self.window.toast("Edit and save -- the list reloads by itself")

    def _quit(self):
        self.quitting = True
        if self.window:
            self.window.askpass.close()
            self.window.win.destroy()
        self.release_bg()
        self.quit()


def main():
    ct.ensure_font()
    return ShackApp().run([sys.argv[0]])


if __name__ == "__main__":
    sys.exit(main())
