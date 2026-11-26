"""Two spawned callers share one credential and exercise the real Redis and HTTP transports."""
from concurrent.futures import ProcessPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from multiprocessing import get_context
import os
from threading import Lock, Thread
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from uuid import uuid4

from modules.strategy_hermes.stage2.http_json import ProviderHTTPError
from modules.strategy_hermes.stage2.settings import Settings
from modules.strategy_hermes.stage2.tushare_transport import post_json


def request(settings, url, token, api, timeout=5):
    return post_json(url, {"token": token, "api_name": api}, config={
        "rate_limits": {"requests_per_minute": 300, "max_in_flight": 1}},
        store=SimpleNamespace(settings=settings), timeout=timeout, protocols="=http")


@unittest.skipUnless(os.environ.get("STAGE2_TEST_ENV_FILE"), "requires isolated Redis")
class TushareConcurrency(unittest.TestCase):
    def test_shared_slots_rate_and_cooldown(self):
        settings = Settings.read(os.environ["STAGE2_TEST_ENV_FILE"])
        token = uuid4().hex
        calls = []
        active = maximum = 0
        guard = Lock()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                nonlocal active, maximum
                api = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["api_name"]
                with guard:
                    calls.append(monotonic())
                    active += 1
                    maximum = max(active, maximum)
                try:
                    sleep(.25 if api == "daily" else .01)
                    self.send_response(429 if api == "throttle" else 200)
                    self.send_header("Retry-After", "3")
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")
                finally:
                    with guard:
                        active -= 1

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            runner = Thread(target=server.serve_forever)
            runner.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/"
                with ProcessPoolExecutor(max_workers=2, mp_context=get_context("spawn")) as pool:
                    futures = [pool.submit(request, settings, url, token, api)
                               for api in ("daily", "fund_daily", "stock_basic", "daily")]
                    self.assertEqual([f.result() for f in futures], [{}]*4)
                self.assertEqual(maximum, 1)
                self.assertGreaterEqual(min(b-a for a, b in zip(calls, calls[1:])), .18)
                with self.assertRaises(ProviderHTTPError) as rejected:
                    request(settings, url, token, "throttle")
                self.assertEqual(rejected.exception.details, {"http_status": 429, "retry_after_seconds": 3})
                with self.assertRaises(ProviderHTTPError) as limited:
                    request(settings, url, token, "another", timeout=1)
                self.assertEqual(limited.exception.kind, "LOCAL_RATE_LIMIT")
                self.assertEqual(len(calls), 5)
            finally:
                server.shutdown()
                runner.join()
