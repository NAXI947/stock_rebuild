"""Unit tests for D1a ProviderSession stale-socket detection, phase diagnostics, and depth isolation."""
import http.server
import json
import socket
import threading
import time
import unittest
from unittest.mock import patch

from modules.strategy_hermes.stage2 import http_json, v22_worker


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    behavior = "ok"

    def do_GET(self):
        if self.behavior == "slow_ttfb":
            time.sleep(0.35)
        body = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.behavior == "slow_read":
            self.wfile.write(body[:5])
            self.wfile.flush()
            time.sleep(0.35)
            self.wfile.write(body[5:])
        else:
            self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


class HttpJsonDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        _Handler.behavior = "ok"
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _url(self, path="/v1/quotes"):
        return f"http://127.0.0.1:{self.port}{path}"

    def test_keepalive_reuses_healthy_socket_and_discards_half_closed_socket(self):
        sess = http_json.ProviderSession(idle_seconds=20)
        try:
            body1 = http_json._request_json("GET", self._url(), None, headers=(), timeout=2,
                                            protocols="=http", session=sess)
            self.assertTrue(body1["ok"])
            self.assertEqual(sess.opened, 1)
            self.assertTrue(sess.last_diagnostics["fresh_connection"])
            self.assertEqual(sess.last_diagnostics["phase"], "ok")

            # Healthy reuse.
            body2 = http_json._request_json("GET", self._url(), None, headers=(), timeout=2,
                                            protocols="=http", session=sess)
            self.assertTrue(body2["ok"])
            self.assertEqual(sess.opened, 1)
            self.assertFalse(sess.last_diagnostics["fresh_connection"])

            # Simulate server closing idle socket -> readable EOF must trigger discard & transparent reconnect.
            sock_pair_a, sock_pair_b = socket.socketpair()
            try:
                sock_pair_b.close()
                with patch.object(sess._connection, "sock", sock_pair_a):
                    body3 = http_json._request_json("GET", self._url(), None, headers=(), timeout=2,
                                                    protocols="=http", session=sess)
                self.assertTrue(body3["ok"])
                self.assertEqual(sess.opened, 2)
                self.assertEqual(sess.stale_discarded, 1)
                self.assertTrue(sess.last_diagnostics["fresh_connection"])
            finally:
                sock_pair_a.close()
        finally:
            sess.close()

    def test_ttfb_and_read_timeout_diagnostics_preserve_kind(self):
        sess = http_json.ProviderSession()
        try:
            _Handler.behavior = "slow_ttfb"
            with self.assertRaises(http_json.ProviderHTTPError) as ctx:
                http_json._request_json("GET", self._url(), None, headers=(), timeout=0.12,
                                        protocols="=http", session=sess)
            self.assertEqual(ctx.exception.kind, "CONNECTION_FAILED")
            diag = ctx.exception.details["diagnostics"]
            self.assertEqual(diag["phase"], "ttfb")
            self.assertEqual(diag["error_class"], "TimeoutError")
            self.assertIsNotNone(diag["connect_ms"])

            _Handler.behavior = "slow_read"
            with self.assertRaises(http_json.ProviderHTTPError) as ctx2:
                http_json._request_json("GET", self._url(), None, headers=(), timeout=0.12,
                                        protocols="=http", session=sess)
            self.assertEqual(ctx2.exception.kind, "CONNECTION_FAILED")
            diag2 = ctx2.exception.details["diagnostics"]
            self.assertEqual(diag2["phase"], "read")
            self.assertIsNotNone(diag2["ttfb_ms"])
        finally:
            sess.close()

    def test_depth_session_isolated_from_quote_session(self):
        self.assertIsNot(v22_worker.TICKFLOW_SESSION, v22_worker.TICKFLOW_DEPTH_SESSION)
        entered = threading.Event()
        release = threading.Event()

        def hold_quote_lock():
            with v22_worker.TICKFLOW_SESSION._lock:
                entered.set()
                release.wait(2.0)

        t = threading.Thread(target=hold_quote_lock, daemon=True)
        t.start()
        try:
            self.assertTrue(entered.wait(1.0))
            t0 = time.monotonic()
            res = http_json._request_json("GET", self._url("/v1/depth/batch"), None, headers=(), timeout=1.0,
                                          protocols="=http", session=v22_worker.TICKFLOW_DEPTH_SESSION)
            elapsed = time.monotonic() - t0
            self.assertTrue(res["ok"])
            self.assertLess(elapsed, 0.25)
        finally:
            release.set()
            t.join(timeout=2.0)
            v22_worker.TICKFLOW_DEPTH_SESSION.close()

    def test_live_quote_and_depth_timeout_defaults_and_bounds(self):
        from datetime import datetime, timezone
        at = datetime(2026, 12, 31, 6, 0, tzinfo=timezone.utc)
        ts_ms = int(at.timestamp() * 1000)
        quote_body = {"data": [{"symbol": "512480.SH", "last_price": "0.735", "timestamp": ts_ms}]}
        depth_body = {"data": {"512480.SH": {
            "symbol": "512480.SH", "timestamp": ts_ms,
            "bid_prices": ["0.734"], "bid_volumes": ["100"],
            "ask_prices": ["0.735"], "ask_volumes": ["100"],
        }}}
        captured = []

        def fake_fetch(req, *, timeout=None, session=None):
            captured.append((req.full_url, timeout, session))
            return quote_body if req.full_url.endswith("/quotes") else depth_body

        with patch.object(v22_worker, "tickflow_config", return_value="test-key"), \
             patch.object(v22_worker, "fetch", side_effect=fake_fetch), \
             patch.dict("os.environ", {}, clear=False):
            v22_worker.os.environ.pop("HERMES_LIVE_QUOTE_TIMEOUT_SECONDS", None)
            v22_worker.os.environ.pop("HERMES_LIVE_DEPTH_TIMEOUT_SECONDS", None)
            v22_worker.fetch_live_etf_quotes("/tmp/tickflow.json", at)
            v22_worker.fetch_live_etf_depth("/tmp/tickflow.json", ["512480.SH"], at)

        self.assertEqual(captured[0][1], 15.0)
        self.assertIs(captured[0][2], v22_worker.TICKFLOW_SESSION)
        self.assertEqual(captured[1][1], 10.0)
        self.assertIs(captured[1][2], v22_worker.TICKFLOW_DEPTH_SESSION)

        captured.clear()
        with patch.object(v22_worker, "tickflow_config", return_value="test-key"), \
             patch.object(v22_worker, "fetch", side_effect=fake_fetch), \
             patch.dict("os.environ", {
                 "HERMES_LIVE_QUOTE_TIMEOUT_SECONDS": "99",
                 "HERMES_LIVE_DEPTH_TIMEOUT_SECONDS": "0.1",
             }, clear=False):
            v22_worker.fetch_live_etf_quotes("/tmp/tickflow.json", at)
            v22_worker.fetch_live_etf_depth("/tmp/tickflow.json", ["512480.SH"], at)

        self.assertEqual(captured[0][1], 30.0)
        self.assertEqual(captured[1][1], 2.0)

        captured.clear()
        with patch.object(v22_worker, "tickflow_config", return_value="test-key"), \
             patch.object(v22_worker, "fetch", side_effect=fake_fetch), \
             patch.dict("os.environ", {
                 "HERMES_LIVE_QUOTE_TIMEOUT_SECONDS": "bad",
                 "HERMES_LIVE_DEPTH_TIMEOUT_SECONDS": "nan",
             }, clear=False):
            v22_worker.fetch_live_etf_quotes("/tmp/tickflow.json", at)
            v22_worker.fetch_live_etf_depth("/tmp/tickflow.json", ["512480.SH"], at)

        self.assertEqual(captured[0][1], 15.0)
        self.assertEqual(captured[1][1], 10.0)


if __name__ == "__main__":
    unittest.main()
