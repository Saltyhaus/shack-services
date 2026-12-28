import json, os, socket, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socketserver
import shack_lineup_client as lc


class Fake(BaseHTTPRequestHandler):
    seen = []
    def log_message(self, *a): pass
    def _o(self, code, obj):
        d = json.dumps(obj).encode(); self.send_response(code); self.send_header("Content-Length", str(len(d)))
        self.end_headers(); self.wfile.write(d)
    def do_GET(self):
        self._o(200, {"lineups": [{"id": "hf-mail", "name": "HF mail", "radio": "ft991a", "setup": "data", "ant": 1}],
                      "check": {"name": "HF mail", "state": "differs", "items": [{"label": "ANT1", "ok": False}, {"label": "DATA", "ok": True}]}})
    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Fake.seen.append((self.path, b))
        if b["id"] == "nope":
            return self._o(404, {"error": "no lineup 'nope'"})
        self._o(200, {"lineup": {"id": b["id"], "name": "HF mail", "radio": "ft991a"},
                      "steps": [{"key": "setup", "kind": "local", "text": "Set the FT-991A DATA"}]})


class U(ThreadingHTTPServer):
    address_family = socket.AF_UNIX
    def server_bind(self):
        socketserver.TCPServer.server_bind(self); self.server_name, self.server_port = "x", 0
    def get_request(self):
        c, _ = self.socket.accept(); return c, ("local", 0)


class T(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s"); srv = U(path, Fake)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                v = lc.lineups(sock=path)
                self.assertEqual(lc.label(v), ("HF MAIL ≠", "check: ANT1"))
                p = lc.plan("hf-mail", sock=path)
                self.assertEqual(Fake.seen[-1], ("/lineup/plan", {"id": "hf-mail", "local": True}))
                self.assertIn("HERE  Set the FT-991A DATA", lc.steps_text(p["steps"]))
                with self.assertRaisesRegex(lc.LineupError, "nope"):
                    lc.apply("nope", sock=path)
            finally:
                srv.shutdown(); srv.server_close()

    def test_no_socket(self):
        with self.assertRaisesRegex(lc.LineupError, "isn't running"):
            lc.lineups(sock="/nonexistent/s")
        self.assertEqual(lc.label(None)[0], "LINEUP")
        self.assertEqual(lc.chain_text({"radio": "kx3", "setup": "voice", "amp": "on", "tuner": "manual", "ant": 2}),
                         "KX3 · VOICE → AMP ON → TUNER · MANUAL → ANT2")


if __name__ == "__main__":
    unittest.main()
