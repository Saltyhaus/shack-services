"""
Mercury's live status for Shack Services (Mercury 1.9.28+): a read-only
connection to Mercury's own status websocket on this machine
(ws://127.0.0.1:10000/websocket), which sends a frame every 500 ms. Nothing is
sent to Mercury but the pong a websocket owes a ping.

What the FT-991A screen shows from it:
  - during a link: how well AG7JC hears the station and how well the station
    says it hears AG7JC (peer_snr), the speed and the ARQ mode;
  - the sound card Mercury is on and the last transmission's peak;
  - warnings in plain words: audio failed, the wrong sound card, TX audio
    clipping or very low, Mercury not reading the radio's frequency.

Channel busy / clear comes from radio_tune.channel_state() (Mercury's journal).
"""
from __future__ import annotations

import base64
import json
import os
import socket
import threading
import time

WS_HOST = os.environ.get("MERCURY_WS_HOST", "127.0.0.1")
WS_PORT = int(os.environ.get("MERCURY_WS_PORT", "10000"))
WS_PATH = os.environ.get("MERCURY_WS_PATH", "/websocket")
AUDIO_CARD = os.environ.get("MERCURY_AUDIO_CARD", "CODEC")   # piece of the ALSA name Mercury should use
STALE_S = 10
CLIP_DBFS = -1.0
LOW_DBFS = -30.0
FREQ_STALE_MS = 120_000
PEER_FRESH_MS = 30_000


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


class Watch:
    """Bookkeeping without I/O: feed() frames, view() what the screen shows."""

    def __init__(self):
        self.status = None
        self.status_at = 0.0
        self.capture = ""
        self.playback = ""
        self.tx_peak = None          # loudest peak of the last transmission
        self.tx_at = 0.0
        self._was_tx = False
        self.error = ""
        self._lock = threading.Lock()

    def feed(self, d, now=None):
        now = time.time() if now is None else now
        if not isinstance(d, dict):
            return
        with self._lock:
            kind = d.get("type")
            if kind == "capture_dev_list":
                self.capture = str(d.get("selected") or "")
            elif kind == "playback_dev_list":
                self.playback = str(d.get("selected") or "")
            elif kind == "status":
                self.status, self.status_at = d, now
                tx = d.get("direction") == "tx"
                peak = _num(d.get("tx_peak_dbfs"))
                if tx and peak is not None and peak > -100:
                    self.tx_peak = peak if (not self._was_tx or self.tx_peak is None) else max(self.tx_peak, peak)
                    self.tx_at = now
                self._was_tx = tx

    def view(self, now=None):
        now = time.time() if now is None else now
        with self._lock:
            st = self.status or {}
            ok = bool(self.status) and now - self.status_at < STALE_S
            out = {"ok": ok, "error": self.error, "warnings": []}
            if not ok:
                out["warnings"].append("Can't see Mercury's live status" + (f" ({self.error})" if self.error else ""))
                return out
            sync = bool(st.get("sync"))
            age = _num(st.get("peer_snr_age_ms"))
            hears = sync and bool(st.get("peer_snr_valid")) and age is not None and age < PEER_FRESH_MS
            snr = _num(st.get("snr"))
            out.update({
                "sync": sync, "tx": st.get("direction") == "tx",
                "home": str(st.get("user_callsign") or ""), "peer": str(st.get("dest_callsign") or "").upper(),
                "us": snr if sync and snr else None,
                "them": _num(st.get("peer_snr")) if hears else None,
                "them_mode": str(st.get("peer_hears_mode") or "") if sync else "",
                "bps": _num(st.get("bitrate")) if sync else None,
                "mode": str(st.get("arq_tx_mode") or "") if sync else "",
                "audio_ok": st.get("audio_ok") is not False,
                "capture": self.capture, "playback": self.playback,
                "tx_peak": self.tx_peak, "tx_gain": _num(st.get("tx_gain_db")),
            })
            w = out["warnings"]
            if st.get("audio_ok") is False:
                w.append("Mercury audio failed: " + (str(st.get("audio_error") or "").strip() or "no reason given"))
            if AUDIO_CARD:
                for what, dev in (("receiving from", self.capture), ("sending to", self.playback)):
                    if dev and AUDIO_CARD.lower() not in dev.lower():
                        w.append(f"Mercury is {what} {dev}, not the {AUDIO_CARD} sound card")
            if self.tx_peak is not None:
                if self.tx_peak >= CLIP_DBFS:
                    w.append(f"TX audio peaked at {self.tx_peak:.1f} dBFS: clipping (lower Mercury's TX gain)")
                elif self.tx_peak < LOW_DBFS:
                    w.append(f"TX audio only {self.tx_peak:.1f} dBFS: very low (raise Mercury's TX gain)")
            fage = _num(st.get("radio_frequency_age_ms"))
            if not sync and (st.get("radio_frequency_hz") is None or (fage is not None and fage > FREQ_STALE_MS)):
                w.append("Mercury isn't reading the radio's frequency (rigctld?)")
            return out

    def lost(self, why=""):
        with self._lock:
            self.error = why


# ------------------------------------------------------------------ the websocket (read-only)

class Closed(Exception):
    pass


def _recv(sock, buf, n):
    while len(buf) < n:
        d = sock.recv(65536)
        if not d:
            raise Closed("closed")
        buf += d
    out = bytes(buf[:n])
    del buf[:n]
    return out


def _pong(sock, payload):
    mask = os.urandom(4)
    sock.sendall(bytes([0x8A, 0x80 | len(payload)]) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


def frames(sock, buf):
    """Each text message; answers pings, ends on close."""
    parts = []
    while True:
        b0, b1 = _recv(sock, buf, 2)
        fin, op, ln = b0 & 0x80, b0 & 0x0F, b1 & 0x7F
        if ln == 126:
            ln = int.from_bytes(_recv(sock, buf, 2), "big")
        elif ln == 127:
            ln = int.from_bytes(_recv(sock, buf, 8), "big")
        mask = _recv(sock, buf, 4) if b1 & 0x80 else None
        data = _recv(sock, buf, ln)
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        if op == 8:
            raise Closed("Mercury closed the connection")
        if op == 9:
            _pong(sock, data[:125])
            continue
        if op == 1:
            parts = [data]
        elif op == 0 and parts:
            parts.append(data)
        else:
            continue
        if fin:
            yield b"".join(parts)
            parts = []


def connect(host=WS_HOST, port=WS_PORT, path=WS_PATH, timeout=STALE_S):
    sock = socket.create_connection((host, port), timeout=timeout)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                  f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        d = sock.recv(4096)
        if not d or len(buf) > 16384:
            sock.close()
            raise Closed("no websocket handshake")
        buf += d
    head, _, rest = bytes(buf).partition(b"\r\n\r\n")
    if b" 101 " not in head.split(b"\r\n", 1)[0]:
        sock.close()
        raise Closed("Mercury refused the websocket (older than 1.9.28?)")
    return sock, bytearray(rest)


def start(watch: Watch):
    """Keep one connection open in the background, reconnecting (2 s, up to 30 s)."""
    def loop():
        wait = 2
        while True:
            t0 = time.time()
            try:
                sock, buf = connect()
                try:
                    watch.lost("")
                    for msg in frames(sock, buf):
                        try:
                            watch.feed(json.loads(msg))
                        except ValueError:
                            pass
                finally:
                    sock.close()
            except (OSError, Closed) as e:
                watch.lost(str(e))
            wait = 2 if time.time() - t0 > 60 else min(30, wait * 2)
            time.sleep(wait)
    threading.Thread(target=loop, name="mercury-status", daemon=True).start()
