"""Lineups from shack-status (hf_sync's shack_status.py) over its local socket.

The socket (/run/shack-status/local.sock) sits in a directory only the station user can open, so
there's no secret here. Shack Services asks with local=True: the shack sets the tuner, the KX3
and a remote coax switch, and leaves the FT-991A's handover to this window (it asks your password).
"""
import http.client
import json
import os
import socket

SOCK = os.environ.get("SHACK_STATUS_SOCK", "/run/shack-status/local.sock")


class LineupError(Exception):
    pass


class _Conn(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def request(method, path, body=None, sock=SOCK, timeout=10):
    try:
        c = _Conn(sock, timeout)
        data = json.dumps(body).encode() if body is not None else None
        c.request(method, path, body=data, headers={"Content-Type": "application/json"} if data else {})
        r = c.getresponse()
        out = json.loads(r.read() or b"{}")
        c.close()
    except FileNotFoundError:
        raise LineupError("shack-status isn't running (no local socket) -- update hf_sync and start shack-status")
    except PermissionError:
        raise LineupError("can't open shack-status's socket -- run Shack Services as the station user")
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise LineupError(f"shack-status didn't answer: {e}")
    if r.status != 200:
        raise LineupError(out.get("error") or f"shack-status said {r.status}")
    return out


def lineups(**kw):
    return request("GET", "/lineups", **kw)


def plan(lid, **kw):
    return request("POST", "/lineup/plan", {"id": lid, "local": True}, timeout=100, **kw)


def apply(lid, **kw):
    return request("POST", "/lineup/apply", {"id": lid, "local": True}, timeout=240, **kw)


MARK = {"already": "✓", "done": "✓", "auto": "SHACK", "local": "HERE", "manual": "YOU", "check": "CHECK",
        "shack": "SHACK SERVICES", "blocked": "CAN'T NOW", "failed": "FAILED"}


def chain_text(lu):
    parts = [("KX3" if lu.get("radio") == "kx3" else "FT-991A") + (f" · {lu['setup'].upper()}" if lu.get("setup") else "")]
    if lu.get("radio") == "kx3":
        parts.append("AMP" + (f" {lu['amp'].upper()}" if lu.get("amp") else ""))
    parts.append("TUNER" + (f" · {lu['tuner'].upper()}" if lu.get("tuner") else ""))
    if lu.get("ant"):
        parts.append(f"ANT{lu['ant']}")
    return " → ".join(parts)


def steps_text(steps):
    lines = []
    for s in steps:
        line = f"{MARK.get(s['kind'], s['kind'].upper())}  {s['text']}"
        if s.get("why"):
            line += f"\n      {s['why']}"
        for n in s.get("notes") or []:
            line += f"\n      ⚠ {n}"
        lines.append(line)
    return "\n".join(lines)


def label(view):
    """The header button: the active lineup and whether the station matches it."""
    c = (view or {}).get("check")
    if not c:
        return "LINEUP", "no lineup chosen yet"
    mark = {"matches": "✓", "differs": "≠"}.get(c.get("state"), "?")
    off = [i["label"] for i in c.get("items") or [] if i.get("ok") is not True]
    return f"{c['name'].upper()} {mark}", ("matches the station" if c.get("state") == "matches"
                                           else "check: " + ", ".join(off))
