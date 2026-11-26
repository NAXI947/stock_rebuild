"""Verify independent admission through real HTTP listeners."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from threading import Barrier, Event, Thread
import unittest
from unittest.mock import Mock, patch
from wsgiref.simple_server import make_server

from modules.strategy_hermes import native_mcp
from modules.strategy_hermes.market_stream import make_workspace_server


def request(port, path, *, body=None):
    connection = HTTPConnection("127.0.0.1", port, timeout=6)
    try:
        headers = {"Authorization": "Bearer " + "x" * 48, "Content-Type": "application/json"}
        connection.request("GET" if body is None else "POST", path, body=body, headers=headers)
        with connection.getresponse() as response:
            return response.status, response.read()
    finally:
        connection.close()


class HTTPIsolation(unittest.TestCase):
    def test_workspace_keeps_health_available_when_all_bulk_slots_are_active(self):
        active = Barrier(5)
        release = Event()
        def app(env, respond):
            if env["PATH_INFO"] == "/api/view":
                active.wait(4)
                release.wait(5)
            respond("200 OK", [("Content-Length", "2")])
            return [b"ok"]

        with make_workspace_server("127.0.0.1", 0, app) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            try:
                with ThreadPoolExecutor(max_workers=4) as clients:
                    blocked = [clients.submit(request, server.server_port, "/api/view") for _ in range(4)]
                    try:
                        active.wait(4)
                        self.assertEqual(request(server.server_port, "/api/view")[0], 503)
                        self.assertEqual(request(server.server_port, "/health"), (200, b"ok"))
                    finally:
                        release.set()
                    self.assertTrue(all(job.result() == (200, b"ok") for job in blocked))
            finally:
                server.shutdown()
                thread.join()

    def test_maintenance_slots_saturate_without_delaying_research_or_control(self):
        active = Barrier(3)
        release = Event()
        maintenance, research = Mock(), Mock()
        def status(_):
            active.wait(4)
            release.wait(5)
            return {"state": "SUCCEEDED"}
        maintenance.status.side_effect = status
        research.status.return_value = {"state": "READY"}
        addresses = []
        def ephemeral(host, port, *args, **kwargs):
            server = make_server("127.0.0.1", 0, *args, **kwargs)
            addresses.append(server.server_port)
            return server
        def tool(name):
            body = dict(jsonrpc="2.0", id=1, method="tools/call",
                        params={"name": name, "arguments": {"run_id": "run"}})
            return request(addresses[0], "/mcp", body=json.dumps(body))
        with patch.object(native_mcp, "make_server", side_effect=ephemeral):
            with native_mcp.listener(research, "x" * 48, maintenance=maintenance):
                with ThreadPoolExecutor(max_workers=2) as clients:
                    jobs = [clients.submit(tool, "stock_etf_maintenance_status") for _ in range(2)]
                    try:
                        active.wait(4)
                        status_code, raw = tool("stock_etf_maintenance_status")
                        self.assertEqual((status_code, json.loads(raw)["error"]), (503, "NATIVE_TOOL_BUSY"))
                        self.assertEqual(tool("stock_hermes_status")[0], 200)
                        self.assertEqual(request(addresses[0], "/mcp", body=json.dumps(
                            {"jsonrpc": "2.0", "method": "ping", "id": 2}))[0], 200)
                    finally:
                        release.set()
                    self.assertTrue(all(job.result()[0] == 200 for job in jobs))
