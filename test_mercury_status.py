import unittest

import mercury_status as ms

BASE = {"type": "status", "sync": False, "direction": "rx", "snr": 0.0, "user_callsign": "AG7JC",
        "dest_callsign": "", "audio_ok": True, "audio_error": "", "tx_gain_db": -5.0, "tx_peak_dbfs": -7.5,
        "radio_frequency_hz": 14105000, "radio_frequency_age_ms": 2000, "peer_snr": -99.9,
        "peer_snr_valid": False, "peer_snr_age_ms": None, "bitrate": 31, "arq_tx_mode": "MFSK500"}


def st(**kw):
    return dict(BASE, **kw)


class Watch(unittest.TestCase):
    def test_idle_is_quiet(self):
        w = ms.Watch()
        w.feed({"type": "capture_dev_list", "selected": "plughw:CARD=CODEC,DEV=0"}, 0)
        w.feed(st(), 0)
        v = w.view(1)
        self.assertTrue(v["ok"])
        self.assertFalse(v["sync"])
        self.assertEqual(v["warnings"], [])
        self.assertIsNone(v["us"])

    def test_link_both_ways(self):
        w = ms.Watch()
        w.feed(st(sync=True, dest_callsign="ag7jc-4", snr=7.4, peer_snr=3.1, peer_snr_valid=True,
                  peer_snr_age_ms=1500, bitrate=1650, arq_tx_mode="DATAC1"), 0)
        v = w.view(1)
        self.assertEqual((v["peer"], v["us"], v["them"], v["bps"], v["mode"]), ("AG7JC-4", 7.4, 3.1, 1650, "DATAC1"))
        w.feed(st(sync=True, dest_callsign="AG7JC-4", snr=7.4, peer_snr=3.1, peer_snr_valid=True,
                  peer_snr_age_ms=60000, peer_hears_mode="DATAC3"), 2)
        v = w.view(2)
        self.assertIsNone(v["them"])                         # an old report isn't "hears us now"
        self.assertEqual(v["them_mode"], "DATAC3")

    def test_warnings(self):
        w = ms.Watch()
        w.feed({"type": "capture_dev_list", "selected": "plughw:0,0"}, 0)
        w.feed(st(direction="tx", tx_peak_dbfs=-5.0), 0)
        w.feed(st(direction="tx", tx_peak_dbfs=-0.3), 0.5)  # loudest of this transmission
        w.feed(st(audio_ok=False, audio_error="device busy", radio_frequency_age_ms=600000), 1)
        text = " | ".join(w.view(1)["warnings"])
        for part in ("audio failed: device busy", "plughw:0,0", "clipping", "frequency"):
            self.assertIn(part, text)
        w.feed(st(direction="tx", tx_peak_dbfs=-45.0), 2)    # a new, quiet transmission
        self.assertIn("very low", " ".join(w.view(2)["warnings"]))

    def test_stale(self):
        w = ms.Watch()
        self.assertFalse(w.view(0)["ok"])
        w.feed(st(), 0)
        w.lost("connection refused")
        v = w.view(60)
        self.assertFalse(v["ok"])
        self.assertIn("connection refused", v["warnings"][0])


if __name__ == "__main__":
    unittest.main()
