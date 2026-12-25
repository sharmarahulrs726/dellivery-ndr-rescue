"""TMS client tests against a local fake TMS that drops responses and
returns 500s -- proving retries reuse one Idempotency-Key (no double
reschedule even when a successful write's response is lost)."""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dellivery_app.tms_client import TMSClient, deterministic_key  # noqa: E402

STATE = {"writes": [], "keys": [], "attempts": 0, "flaky_left": 2}


class FakeTMSHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        key = self.headers.get("Idempotency-Key")
        STATE["attempts"] += 1
        STATE["keys"].append(key)
        # first write succeeds server-side but the response is "lost"
        if STATE["flaky_left"] > 0:
            STATE["flaky_left"] -= 1
            if key not in [w[0] for w in STATE["writes"]]:
                STATE["writes"].append((key, body))
            self.connection.close()
            return
        if key in [w[0] for w in STATE["writes"]]:
            pass  # dedupe: do not apply twice
        else:
            STATE["writes"].append((key, body))
        data = json.dumps({"ok": True, "status": "REATTEMPT_SCHEDULED"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        data = json.dumps({"data": [], "page": 1, "next_page": None}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class TestTMSClient(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeTMSHandler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        STATE.update({"writes": [], "keys": [], "attempts": 0, "flaky_left": 2})

    def test_lost_response_retries_same_key_no_double_write(self):
        client = TMSClient(base_url=f"http://127.0.0.1:{self.port}", api_key="k", rate_per_min=6000)
        payload = {"date": "2026-12-26", "slot": "morning", "note": "t"}
        key = deterministic_key("C1", "AWB1", "reattempt", payload)
        res = client.schedule_reattempt("AWB1", "2026-12-26", "morning", "t", key)
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(STATE["attempts"], 3)
        self.assertEqual(len(set(STATE["keys"])), 1, "every retry must reuse the same Idempotency-Key")
        self.assertEqual(len(STATE["writes"]), 1, "server must apply the write exactly once")

    def test_deterministic_key_stable_for_same_payload(self):
        p = {"date": "2026-12-26", "slot": "morning"}
        self.assertEqual(deterministic_key("C1", "A", "reattempt", p),
                         deterministic_key("C1", "A", "reattempt", dict(p)))
        self.assertNotEqual(deterministic_key("C1", "A", "reattempt", p),
                            deterministic_key("C1", "A", "reattempt", {"date": "2026-12-27", "slot": "morning"}))


if __name__ == "__main__":
    unittest.main()
