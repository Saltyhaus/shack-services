#!/usr/bin/env python3
"""
radio-tune: QSY a shack radio and give its tuner a steady low-power carrier.

  radio_tune.py ft991a 7.1065          # MHz, kHz (7106.5) or Hz all work
  radio_tune.py kx3 14.105 --secs 8
  radio_tune.py ft991a 7.1065 --dry-run
  radio_tune.py ft991a 14.105 --json     # one JSON line at the end (radio-control-api)

What it does, in order:
  1. checks the frequency is inside a US amateur HF/6 m band
  2. KX3 only: needs DN-AUTO Monitor's live status, so it can watch the amp
  3. stops whatever holds the radio's sound card (FT-991A: Mercury, and the
     connector or Pat mode on it), remembering what was running
  4. QSY, tune mode, power to --watts (10 W), read back and refuses to key if
     the radio says more than half again that
  5. starts the tone into the sound card first, keys only once it's playing
  6. while keyed: prints PTT, ALC, power and SWR every second; KX3: unkeys
     at once if the amp reports more than --amp-max-w forward power
  7. always: unkeys, puts power back as it was, restores the mode (KX3) or
     leaves the tune mode (FT-991A data radio), restarts what it stopped --
     even on Ctrl-C, an error or a dropped SSH session

One tune per radio at a time (a lock in /run/lock), and none on the FT-991A
while Mercury is linked with a station -- the tune would cut the link.

Nor on the frequency Mercury listens on while its channel-busy detector
([channel] busy_detect = true in mercury.ini, Mercury 1.9.28) says someone
else is there: the tone would key over them. --even-if-busy when you're at
the radio and can hear it's fine. Tuning on another frequency isn't held up:
the detector only hears Mercury's.

Settings per radio can be changed in ~/.config/shack-services/tune.json, e.g.
  {"kx3": {"device": "plughw:CARD=Device_1,DEV=0", "level": 0.2}}
"""

import argparse
import fcntl
import json
import math
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

RADIOS = {
    "ft991a": {
        "name": "FT-991A",
        "rigctld": "127.0.0.1:4532",
        "device": "plughw:CARD=CODEC,DEV=0",    # same as Mercury's -o
        "mode": "PKTUSB",
        "keep_mode": True,                       # data radio: stays in DATA-USB
        "units": ["mercury-connector", "pat-listen", "mercury"],   # users first, Mercury last
        "listen_port": 8300,                     # Mercury is up when this listens
        "amp": False,
        "level": 0.15,
        "max_watts": 100,
    },
    "kx3": {
        "name": "KX3",
        "rigctld": "127.0.0.1:4534",
        "device": "plughw:CARD=Device,DEV=0",    # Digirig (CM108)
        "mode": "PKTUSB",                        # DATA A: audio in from the Digirig
        "keep_mode": False,                      # back to whatever it was (voice)
        "units": [],
        "listen_port": None,
        "amp": True,                             # drives the LDMOS amp
        "level": 0.15,
        "max_watts": 15,
    },
}
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "shack-services" / "tune.json"
TUNE_LOG = CONFIG.parent / "tune-log.jsonl"         # every finished tune, newest last
HF_EVENTS = Path(os.environ.get("HF_EVENTS_FILE", Path.home() / "hf_spool" / "events.jsonl"))
LOCK_DIR = Path(os.environ.get("RADIO_TUNE_LOCK_DIR", "/run/lock"))
MERCURY_INI = Path(os.environ.get("MERCURY_INI") or Path.home() / "mercury" / "mercury.ini")
MERCURY_UNIT = os.environ.get("MERCURY_UNIT", "mercury")
SAME_CHANNEL_HZ = 3000          # a tune this close to Mercury's frequency is on its channel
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

# US amateur allocations, kHz (60 m: the channel span)
BANDS = [(1800, 2000), (3500, 4000), (5330.5, 5406.5), (7000, 7300), (10100, 10150), (14000, 14350),
         (18068, 18168), (21000, 21450), (24890, 24990), (28000, 29700), (50000, 54000)]


class TuneError(Exception):
    pass


def radio_settings(radio, config=None):
    if radio not in RADIOS:
        raise TuneError(f"unknown radio {radio!r} (use {', '.join(RADIOS)})")
    s = dict(RADIOS[radio])
    try:
        s.update(json.loads(Path(config or CONFIG).read_text()).get(radio, {}))
    except (OSError, ValueError):
        pass
    return s


def parse_freq(text):
    """'7.1065' (MHz), '7106.5' (kHz) or '7106500' (Hz) -> Hz."""
    try:
        v = float(str(text).strip().lower().replace("mhz", "").replace("khz", "").replace(",", ""))
    except ValueError:
        raise TuneError(f"can't read {text!r} as a frequency") from None
    hz = v * 1e6 if v < 100 else v * 1e3 if v < 100000 else v
    return int(round(hz))


def in_band(hz):
    khz = hz / 1000
    return any(lo <= khz <= hi for lo, hi in BANDS)


def amp_forward(path=None, now=None, max_age=10):
    """Amp forward watts from DN-AUTO Monitor, or None if it isn't live."""
    try:
        d = json.loads(Path(path or amp_status_path()).read_text())
    except (OSError, ValueError):
        return None
    if (now or time.time()) - float(d.get("time", 0)) > max_age or not d.get("linked"):
        return None
    try:
        return float(d.get("for_w") or 0)
    except (TypeError, ValueError):
        return 0.0


def mercury_link(path=None, now=None, busy_max=1200):
    """The station Mercury is linked with right now (from mercury-connector's
    events file), or None. A link_up with no link_down after it, younger
    than busy_max, counts -- an old one means the connector died mid-link."""
    try:
        with open(path or HF_EVENTS, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 65536))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    now = now or time.time()
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        if e.get("event") == "link_down":
            return None
        if e.get("event") == "link_up":
            t = e.get("t")
            if isinstance(t, (int, float)) and now - t < busy_max:
                return e.get("call") or "a station"
            return None
    return None


def busy_detect_on(ini=None):
    """[channel] busy_detect in mercury.ini (off unless it says true)."""
    import configparser
    cp = configparser.ConfigParser(inline_comment_prefixes=(";", "#"), strict=False)
    try:
        cp.read(ini or MERCURY_INI)
        return cp.getboolean("channel", "busy_detect", fallback=False)
    except (configparser.Error, ValueError, OSError):
        return False


def parse_busy(lines):
    """'busy' / 'clear' from Mercury's journal lines (oldest first): the last
    "channel BUSY (" / "channel CLEAR (" since Mercury last started."""
    state = None
    for line in lines:
        if "Initialized (url=" in line or "Publisher started" in line:
            state = "clear"
        if "channel BUSY (" in line:
            state = "busy"
        elif "channel CLEAR (" in line:
            state = "clear"
    return state


def channel_state(ini=None, run=subprocess.run):
    """Mercury's busy detector: 'busy', 'clear', or None when it's off or its
    journal can't be read (then nothing is held up here)."""
    if not busy_detect_on(ini):
        return None
    try:
        r = run(["journalctl", "-u", MERCURY_UNIT, "--since", "-12h", "--no-pager", "-o", "cat",
                 "-g", r"channel (BUSY|CLEAR) \(|Initialized \(url=|Publisher started"],
                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_busy(r.stdout.splitlines()[-50:])


class TuneLock:
    """One tune per radio, whoever asks (Shack Services, a terminal, HF Desk)."""

    def __init__(self, radio, lock_dir=None):
        self.path = Path(lock_dir or LOCK_DIR) / f"radio-tune-{radio}.lock"
        self.fd = None

    def __enter__(self):
        try:
            self.fd = os.open(self.path, os.O_RDONLY | os.O_CREAT, 0o644)
        except OSError:
            self.fd = None                       # can't make the lock file: carry on without it
            return self
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.fd)
            self.fd = None
            raise TuneError("another tune is already running on this radio") from None
        return self

    def __exit__(self, *_):
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)


def say(*args, **kw):
    """print, but never fail: after an SSH drop the clean-up must still finish."""
    try:
        print(*args, **kw, flush=True)
    except (OSError, ValueError):
        pass


class Rig:
    def __init__(self, addr, timeout=5):
        host, port = addr.rsplit(":", 1)
        try:
            self.s = socket.create_connection((host, int(port)), timeout=timeout)
        except OSError as e:
            raise TuneError(f"can't reach rigctld at {addr}: {e}") from None
        self.f = self.s.makefile("r")

    def cmd(self, line):
        self.s.sendall((line + "\n").encode())
        if line[0].isupper():                     # set commands answer RPRT n
            r = self.f.readline().strip()
            if r != "RPRT 0":
                raise TuneError(f"rigctld refused '{line}': {r}")
            return None
        if line.startswith("m"):                 # mode + passband
            return self.f.readline().strip(), self.f.readline().strip()
        r = self.f.readline().strip()
        if r.startswith("RPRT -"):
            raise TuneError(f"rigctld: '{line}' -> {r}")
        return r

    def try_cmd(self, line, default="?"):
        try:
            return self.cmd(line)
        except Exception:
            return default

    def watts_to_level(self, watts, hz, mode, max_watts):
        """Hamlib's own conversion for this radio; plain fraction of max
        power if the backend can't do it."""
        try:
            return float(self.cmd(f"\\mW2power {int(watts * 1000)} {hz} {mode}"))
        except (TuneError, ValueError):
            return watts / max_watts

    def level_to_watts(self, level, hz, mode, max_watts):
        try:
            return int(self.cmd(f"\\power2mW {level} {hz} {mode}")) / 1000
        except (TuneError, ValueError):
            return level * max_watts


def read_radio(radio, config=None, timeout=1.5):
    """{"hz", "mode", "pb", "tx"} from the radio's rigctld -- what Shack
    Services shows on its screens. Raises TuneError if rigctld isn't there."""
    rig = Rig(radio_settings(radio, config)["rigctld"], timeout=timeout)
    try:
        hz = int(float(rig.cmd("f")))
        mode, pb = rig.cmd("m")
        tx = rig.try_cmd("t", "0") not in ("0", "", "?")
    except (OSError, ValueError) as e:
        raise TuneError(f"rigctld: {e}") from None
    finally:
        try:
            rig.s.close()
        except OSError:
            pass
    try:
        pb = int(pb)
    except ValueError:
        pb = 0
    return {"hz": hz, "mode": mode, "pb": pb, "tx": tx}


def parse_meter(line):
    """(watts, swr) from a keyed progress line, or None."""
    p = line.split()
    if "PTT" not in p or "SWR" not in p:
        return None
    try:
        w = float(p[p.index("W") - 1]) if "W" in p else 0.0
    except (ValueError, IndexError):
        w = 0.0
    try:
        swr = float(p[p.index("SWR") + 1])
    except (ValueError, IndexError):
        swr = None
    return w, swr


def record(radio, hz, result, path=None):
    """Append a finished tune to tune-log.jsonl (Shack Services' memory
    channels and last-tune line). Never fails the tune."""
    path = Path(path or TUNE_LOG)
    loaded = [w for w in result.get("watts", []) if w > 0.5]
    swrs = [x for x, w in zip(result.get("swr", []), result.get("watts", [])) if w > 0.5]
    entry = {"t": int(time.time()), "radio": radio, "hz": hz, "ok": bool(result.get("ok")),
             "swr": swrs[-1] if swrs else None, "watts": loaded[-1] if loaded else None,
             "by": os.environ.get("RADIO_TUNE_BY", "shack")}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        with open(path, "a") as f:
            f.write(json.dumps(entry) + "\n")
        if new and os.geteuid() == 0:            # run by radio-control-api: give it to the owner
            st = path.parent.stat()
            os.chown(path, st.st_uid, st.st_gid)
    except OSError:
        pass
    return entry


def tune_memories(radio, path=None, keep=8):
    """Recent tuned frequencies for one radio, newest first, one per kHz:
    [{"hz", "swr", "watts", "t"}]."""
    try:
        lines = Path(path or TUNE_LOG).read_text().splitlines()[-400:]
    except OSError:
        return []
    out, seen = [], set()
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict) or e.get("radio") != radio or not isinstance(e.get("hz"), int):
            continue
        k = round(e["hz"] / 1000)
        if k in seen:
            continue
        seen.add(k)
        out.append({"hz": e["hz"], "swr": e.get("swr"), "watts": e.get("watts"), "t": e.get("t"),
                    "ok": e.get("ok"), "by": e.get("by")})
        if len(out) >= keep:
            break
    return out


def active_units(units):
    return [u for u in units if subprocess.run(["systemctl", "is-active", "--quiet", u]).returncode == 0]


def sudo(*cmd):
    pre = ["sudo", "-A"] if os.environ.get("SUDO_ASKPASS") else ["sudo"]
    r = subprocess.run([*pre, *cmd], capture_output=True, text=True)
    if r.returncode:
        raise TuneError(f"{' '.join(cmd)}: {(r.stderr or r.stdout).strip() or 'failed'}")


def listening(port, tables=("/proc/net/tcp", "/proc/net/tcp6")):
    for t in tables:
        try:
            rows = Path(t).read_text().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            p = row.split()
            if len(p) > 3 and p[3] == "0A":
                try:
                    if int(p[1].rsplit(":", 1)[1], 16) == port:
                        return True
                except (IndexError, ValueError):
                    pass
    return False


def make_tone(path, secs, hz, level):
    rate = 48000
    amp = int(32767 * max(0.0, min(level, 1.0)))
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * hz * i / rate)))
                               for i in range(int(rate * secs))))


def tune(radio, hz, secs=10, watts=10, level=None, tone_hz=1500, dry_run=False,
         amp_watchdog=True, amp_max_w=50, config=None, even_if_linked=False, events=None,
         even_if_busy=False):
    s = radio_settings(radio, config or CONFIG)
    if "mercury" in s["units"] and not even_if_linked:
        who = mercury_link(events)
        if who:
            raise TuneError(f"Mercury is linked with {who} right now -- a tune would cut the link. "
                            "Wait for it to finish.")
    if "mercury" in s["units"] and not even_if_busy and channel_state() == "busy":
        try:
            now_hz = read_radio(radio, config or CONFIG)["hz"]
        except Exception:
            now_hz = None                       # can't tell where Mercury is: assume here
        if now_hz is None or abs(now_hz - hz) < SAME_CHANNEL_HZ:
            raise TuneError("The channel is busy -- Mercury's busy detector hears someone on "
                            f"{(now_hz or hz) / 1e6:.4f} MHz, and the tone would key over them. "
                            "Wait for a gap (or --even-if-busy if you can hear it's fine).")
    if dry_run:
        return _tune(radio, hz, secs, watts, level, tone_hz, dry_run, amp_watchdog, amp_max_w, config)
    with TuneLock(radio):
        return _tune(radio, hz, secs, watts, level, tone_hz, dry_run, amp_watchdog, amp_max_w, config)


def _tune(radio, hz, secs=10, watts=10, level=None, tone_hz=1500, dry_run=False,
          amp_watchdog=True, amp_max_w=50, config=None):
    s = radio_settings(radio, config or CONFIG)
    name = s["name"]
    if not in_band(hz):
        raise TuneError(f"{hz / 1e6:.4f} MHz isn't inside a US amateur band -- not transmitting there")
    if not 1 <= secs <= 30:
        raise TuneError("tune time must be 1-30 seconds")
    if not 1 <= watts <= min(20, s["max_watts"]):
        raise TuneError(f"tune power must be 1-{min(20, s['max_watts'])} W")
    level = s["level"] if level is None else level

    watch = s["amp"] and amp_watchdog
    if watch and amp_forward() is None:
        raise TuneError("DN-AUTO Monitor isn't running (or can't see the amp), so the amp can't be "
                        "watched. Start it, or tune without the watchdog (--no-amp-watchdog) once "
                        "you're sure the amp is in STANDBY.")

    rig = Rig(s["rigctld"])
    old_freq = int(float(rig.cmd("f")))
    old_mode, old_pb = rig.cmd("m")
    old_level = rig.cmd("l RFPOWER")
    was = active_units(s["units"])
    say(f"{name} now: {old_freq / 1e6:.4f} MHz {old_mode}, power level {old_level}"
        + (f"; stopping for the tune: {', '.join(was)}" if was else ""))
    if rig.cmd("t") not in ("0", ""):
        raise TuneError(f"the {name} is transmitting right now -- not touching it")
    if dry_run:
        say(f"would: {hz / 1e6:.4f} MHz {s['mode']}, {watts} W, {secs:.0f} s tone into {s['device']}"
            + (", amp watchdog on" if watch else ""))
        return {"ok": True, "dry_run": True}

    if was:
        sudo("-v")                                 # password first, before anything changes

    def bail(sig, _f):
        raise KeyboardInterrupt(f"signal {sig}")
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, bail)

    tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    tmp.close()
    make_tone(tmp.name, secs + 0.5, tone_hz, level)
    play, result = None, {"ok": False, "swr": [], "watts": [], "stopped_by": None}
    try:
        if was:
            say(f"stopping {', '.join(was)} (it holds the sound card)")
            sudo("systemctl", "stop", *was)
            time.sleep(1)
        rig.cmd(f"F {hz}")
        rig.cmd(f"M {s['mode']} 3000")
        want = rig.watts_to_level(watts, hz, s["mode"], s["max_watts"])
        rig.cmd(f"L RFPOWER {want:.3f}")
        got = rig.level_to_watts(float(rig.cmd("l RFPOWER")), hz, s["mode"], s["max_watts"])
        if got > watts * 1.5:
            raise TuneError(f"asked for {watts} W but the {name} reports {got:.0f} W -- not keying")
        if watch:
            fw = amp_forward()
            if fw is None or fw > amp_max_w:
                raise TuneError("amp status went away or shows output before keying -- not keying")

        play = subprocess.Popen(["aplay", "-q", "-D", s["device"], tmp.name],
                                stderr=subprocess.PIPE, text=True)
        time.sleep(0.4)
        if play.poll() is not None:
            raise TuneError(f"couldn't play into {s['device']}: {play.stderr.read().strip()} "
                            "(another program using the sound card?)")
        say(f"{hz / 1e6:.4f} MHz {s['mode']}, {got:.0f} W -- keying for {secs:.0f} s")
        rig.cmd("T 1")
        end = time.monotonic() + secs
        nxt = 0
        while time.monotonic() < end and play.poll() is None:
            if watch:
                fw = amp_forward(max_age=5)
                if fw is None or fw > amp_max_w:
                    result["stopped_by"] = ("amp status stopped updating" if fw is None
                                            else f"amp shows {fw:.0f} W forward -- is it in OPERATE?")
                    say(f"!! {result['stopped_by']} -- unkeying")
                    break
            if time.monotonic() >= nxt:
                nxt = time.monotonic() + 1
                swr, po = rig.try_cmd("l SWR"), rig.try_cmd("l RFPOWER_METER_WATTS")
                say(f"  PTT {rig.try_cmd('t')}  ALC {rig.try_cmd('l ALC')}  {po} W  SWR {swr}")
                for k, v in (("swr", swr), ("watts", po)):
                    try:
                        result[k].append(float(v))
                    except ValueError:
                        pass
            time.sleep(0.25)
        result["ok"] = result["stopped_by"] is None
    finally:
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, signal.SIG_IGN)     # finish the clean-up whatever happens
        if play and play.poll() is None:
            play.kill()
        steps = ["T 0", f"L RFPOWER {old_level}"]
        if not s["keep_mode"]:
            steps.append(f"M {old_mode} {old_pb}")
        for step in steps:
            for _ in range(3):
                try:
                    rig.cmd(step)
                    break
                except Exception as e:
                    say(f"retrying '{step}': {e}", file=sys.stderr)
                    time.sleep(0.5)
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
        say(f"unkeyed (PTT {rig.try_cmd('t')}), power level {rig.try_cmd('l RFPOWER')}, "
            f"{int(float(rig.try_cmd('f', '0'))) / 1e6:.4f} MHz {rig.try_cmd('m', ('?',))[0]}")
        if was:
            for u in reversed(was):               # Mercury first, then what uses it
                try:
                    sudo("systemctl", "start", u)
                except TuneError as e:
                    say(f"could not start {u}: {e} -- start it by hand: sudo systemctl start {u}",
                        file=sys.stderr)
                if u == "mercury" and s.get("listen_port"):
                    t0 = time.monotonic()           # Pat/connector need Mercury listening first
                    while time.monotonic() - t0 < 20 and not listening(s["listen_port"]):
                        time.sleep(0.5)
            time.sleep(1)
            say(f"running again: {', '.join(active_units(s['units'])) or 'nothing'}")
    record(radio, hz, result)
    loaded = [w for w in result["watts"] if w > 0.5]
    swrs = [x for x, w in zip(result["swr"], result["watts"]) if w > 0.5] or result["swr"]
    if loaded:
        result["summary"] = f"SWR {swrs[-1]:.1f} at {loaded[-1]:.0f} W (first {swrs[0]:.1f})"
    else:
        result["summary"] = "no power out seen -- check the tone level and the radio's DATA input"
    say(("TUNED: " if result["ok"] and loaded else "TUNE: ") + result["summary"])
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(description="QSY and tune: a low-power tone for the ATU.")
    ap.add_argument("radio", choices=list(RADIOS))
    ap.add_argument("freq", help="MHz (7.1065), kHz (7106.5) or Hz")
    ap.add_argument("--secs", type=float, default=10)
    ap.add_argument("--watts", type=int, default=10)
    ap.add_argument("--level", type=float, help="tone level 0-1 (default from the radio's settings)")
    ap.add_argument("--hz", type=float, default=1500, help="tone pitch")
    ap.add_argument("--no-amp-watchdog", action="store_true",
                    help="KX3: tune even if DN-AUTO Monitor can't watch the amp")
    ap.add_argument("--amp-max-w", type=float, default=50)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--even-if-linked", action="store_true",
                    help="FT-991A: tune even though Mercury is linked (cuts the link)")
    ap.add_argument("--even-if-busy", action="store_true",
                    help="FT-991A: tune on Mercury's frequency even though its busy detector hears someone")
    ap.add_argument("--json", action="store_true",
                    help="end with one JSON line (ok, summary, swr, watts, error) for programs")
    a = ap.parse_args(argv)

    def out(d):
        if a.json:
            say("JSON " + json.dumps(d))
    try:
        r = tune(a.radio, parse_freq(a.freq), secs=a.secs, watts=a.watts, level=a.level, tone_hz=a.hz,
                 dry_run=a.dry_run, amp_watchdog=not a.no_amp_watchdog, amp_max_w=a.amp_max_w,
                 config=CONFIG, even_if_linked=a.even_if_linked, even_if_busy=a.even_if_busy)
    except TuneError as e:
        say(f"radio-tune: {e}", file=sys.stderr)
        out({"ok": False, "error": str(e)})
        return 2
    except KeyboardInterrupt:
        out({"ok": False, "error": "interrupted"})
        return 130
    out({"ok": bool(r.get("ok")), "dry_run": bool(r.get("dry_run")), "summary": r.get("summary", ""),
         "stopped_by": r.get("stopped_by"), "swr": (r.get("swr") or [None])[-1],
         "watts": (r.get("watts") or [None])[-1]})
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
