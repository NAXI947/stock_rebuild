"""Exercise the shared stream through the same HTTP and WebSocket listener."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
import json
import os
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect
from redis.exceptions import ConnectionError as RedisConnectionError

from modules.strategy_hermes.market_stream import BASE, make_workspace_server
from modules.strategy_hermes.simulator import moment
from modules.strategy_hermes.stage2 import market_snapshots
from modules.strategy_hermes.stage2.build_sources import publish_snapshot
from modules.strategy_hermes.stage2.inputs import cache_client
from modules.strategy_hermes.stage2.market_notices import stream_key
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.redis_executor import RedisExecutor
from modules.strategy_hermes.stage2.settings import Settings
from modules.strategy_hermes.workspace_web import application

ENV = os.environ.get("STAGE2_TEST_ENV_FILE")
TOKEN = "q" * 40
AT = "2026-11-13T09:35:00+08:00"
CODE = "512480.SH"


@unittest.skipUnless(ENV, "set STAGE2_TEST_ENV_FILE to verify PostgreSQL and Redis")
class MarketStreamTest(unittest.TestCase):
    def setUp(self):
        settings = Settings.read(ENV)
        self.assertEqual(settings.env, "test")
        self.ns = settings.redis_prefix + "ws-test:" + uuid4().hex
        self.ledger = PostgresLedger(replace(settings, namespace=self.ns), "FROZEN")
        self.ledger.migrate()
        self.cache = cache_client(settings)
        self.addCleanup(self.cleanup_data)
        self.server = make_workspace_server("127.0.0.1", 0, application(self.ledger, TOKEN))
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05})
        self.thread.start()
        self.addCleanup(self.close_server)
        self.address = f"127.0.0.1:{self.server.server_port}"

    def cleanup_data(self):
        with self.ledger._connect() as connection:
            connection.execute("DELETE FROM snapshot_state WHERE ns=%s", (self.ns,))
            connection.execute("DELETE FROM outbox WHERE ns=%s", (self.ns,))
        keys = list(self.cache.scan_iter(self.ns + ":*"))
        if keys:
            self.cache.delete(*keys)
        self.cache.close()

    def close_server(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def request(self, path, *, method="GET", auth=True):
        headers = {"Authorization": "Bearer " + TOKEN} if auth else {}
        request = Request("http://" + self.address + path, method=method, headers=headers)
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def connect(self, origin=None):
        return connect("ws://" + self.address + BASE + "/ws",
                       origin=origin or "http://" + self.address, proxy=None, open_timeout=3, close_timeout=1)

    def ticket(self):
        status, payload = self.request(BASE + "/ws-ticket", method="POST")
        self.assertEqual((status, payload["expires_in"]), (200, 30))
        return payload["ticket"]

    def publish(self, revision, *, at=AT):
        snapshot = dict(schema_version="hotspot_market_snapshot_v1", snapshot_id=revision, observed_at=at,
                        trade_date=at[:10], source="frozen:test", quotes={CODE: dict(observed_at=at, price_cny="0.81")},
                        quality={"etf_quote_count": 1})
        key = self.ns + ":source:market"
        _, queued, _ = publish_snapshot(self.ledger, snapshot, key=key)
        if queued:
            self.assertEqual(market_snapshots.dispatch_market(self.ledger, self.cache), "SENT")

    def test_tracking_broadcast_releases_slots_and_rechecks_every_caller(self):
        path = "/api/v2/workspace/restriction-impacts"
        tracking = self.server.tracking
        original_finish = tracking.finish
        for failure in (False, True):
            release, drained, other_drained = Event(), Event(), Event()

            def finish(key, *args):
                original_finish(key, *args)
                (drained if key[-1] == "q=same" else other_drained).set()

            def read(ledger, calendar, qs):
                if qs != "q=same":
                    return {"query": qs}
                if not release.wait(4):
                    raise AssertionError("test blocked")
                if failure:
                    raise ValueError()
                return {"same": True}
            with patch("modules.strategy_hermes.restriction_impacts.read", side_effect=read) as fn, \
                    patch.object(tracking, "finish", side_effect=finish), ThreadPoolExecutor(max_workers=4) as pool:
                try:
                    group = [pool.submit(self.request,path+"?q=same") for _ in range(4)]
                    deadline = monotonic()+3
                    while monotonic()<deadline:
                        with tracking.lock:
                            if tracking.followers==3 and not tracking.detached:
                                break
                        sleep(.005)
                    else:
                        self.fail("followers retained request threads")
                    self.assertEqual(self.request(path+"?q=same",auth=False)[0],401)
                    self.assertEqual(self.request(path+"?q=same")[0],503)
                    self.assertEqual(self.request(path+"?q=different"),(200,{"query":"q=different"}))
                    self.assertTrue(other_drained.wait(2))
                    self.assertEqual(self.request("/health")[0],200)
                    self.assertEqual(fn.call_count,2)
                    available = []
                    try:
                        for _ in range(3):
                            self.assertTrue(self.server.read_slots.acquire(False))
                            available.append(1)
                    finally:
                        for _ in available:
                            self.server.read_slots.release()
                finally:
                    release.set()
                results = [f.result(timeout=5) for f in group]
                # A client can consume Content-Length before the server's finally
                # block closes the detached sockets and returns the read slot.
                self.assertTrue(drained.wait(2), "broadcast did not finish cleanup")
                self.assertEqual(results,[results[0]]*4)
                self.assertEqual(results[0][0],400 if failure else 200)
                self.assertEqual(fn.call_count,2)
            self.assertFalse(tracking.groups)
            self.assertEqual(tracking.followers,0)
        with patch("modules.strategy_hermes.restriction_impacts.read",return_value={"next":1}):
            self.assertEqual(self.request(path+"?q=same"),(200,{"next":1}))

    def test_auth_origin_ticket_reuse_and_snapshot_contract(self):
        self.publish("original")
        self.assertEqual(self.request(BASE + "/snapshot", auth=False)[0], 401)
        self.assertEqual(self.request(BASE + "/ws-ticket", method="POST", auth=False)[0], 401)
        self.assertEqual(self.request(BASE + "/snapshot?codes=bogus")[0], 422)
        status, payload = self.request(BASE + "/snapshot?codes=512480.SH,830799.BJ")
        self.assertEqual((status, payload["schema_version"], payload["revision"]), (200, "market_read_v1", "original"))
        self.assertEqual(payload["quotes"][CODE]["observed_at"], AT)
        self.assertEqual(self.request(BASE + "/ws")[0], 426)
        with self.assertRaises(InvalidStatus) as rejected:
            self.connect(origin="http://unrelated.invalid")
        self.assertEqual(rejected.exception.response.status_code, 403)
        ticket = self.ticket()
        with self.connect() as first:
            first.send(json.dumps({"ticket": ticket, "topics": ["market"]}))
            snapshot = json.loads(first.recv(timeout=5))
            self.assertEqual(snapshot["data"]["observed_at"], AT)
            self.assertEqual(self.request("/health")[0], 200)
            with self.connect() as second:
                second.send(json.dumps({"ticket": ticket}))
                with self.assertRaises(ConnectionClosed) as closed:
                    second.recv(timeout=5)
                self.assertEqual(closed.exception.rcvd.code, 1008)

    def test_notices_are_deduplicated_resumable_and_reset_from_database(self):
        self.publish("original")
        with self.connect() as ws:
            ws.send(json.dumps({"ticket": self.ticket(), "topics": ["market"]}))
            first = json.loads(ws.recv(timeout=5))
            self.assertEqual(first["type"], "snapshot")
            self.publish("revised")
            self.publish("revised")
            self.publish("old", at="2026-11-12T15:00:00+08:00")
            updated = json.loads(ws.recv(timeout=5))
            self.assertEqual((updated["type"], updated["data"]["topic"], updated["data"]["revision"]),
                             ("update", "market", "revised"))
        self.assertEqual(self.cache.xlen(stream_key(self.ns)), 2)
        with self.connect() as ws:
            ws.send(json.dumps({"ticket": self.ticket(), "after_cursor": first["cursor"]}))
            initial, replay = (json.loads(ws.recv(timeout=5)) for _ in range(2))
            self.assertEqual((initial["cursor"], initial["reset"]), (first["cursor"], False))
            self.assertEqual(replay, updated)
        self.cache.delete(stream_key(self.ns))
        with self.connect() as ws:
            ws.send(json.dumps({"ticket": self.ticket(), "after_cursor": updated["cursor"]}))
            reset = json.loads(ws.recv(timeout=5))
        self.assertTrue(reset["reset"])
        self.assertEqual((reset["cursor"], reset["data"]["revision"], reset["data"]["revision_seq"]),
                         ("0-0", "revised", 1))

    def test_capacity_keeps_http_available_and_expired_ticket_is_rejected(self):
        expired = self.ticket()
        self.cache.zadd(self.server.get_app().market_stream.tickets, {expired: 0}, xx=True)
        with self.connect() as ws:
            ws.send(json.dumps({"ticket": expired}))
            with self.assertRaises(ConnectionClosed) as closed:
                ws.recv(timeout=5)
            self.assertEqual(closed.exception.rcvd.code, 1008)
        with ExitStack() as sockets:
            for _ in range(4):
                connection = sockets.enter_context(self.connect())
                connection.send(json.dumps({"ticket": self.ticket()}))
                self.assertEqual(json.loads(connection.recv(timeout=5))["type"], "snapshot")
            with self.assertRaises(InvalidStatus) as full:
                self.connect()
            self.assertEqual(full.exception.response.status_code, 503)
            self.assertEqual(self.request("/health")[0], 200)

    def test_screen_reader_routes_authenticated_requests_to_its_own_process(self):
        from modules.strategy_hermes.left_right_info import read_info
        path = "/api/v2/workspace/left-right-info"
        query = "family=RIGHT&structure_mode=STARTUP&page_size=1"
        all_query = "family=RIGHT&structure_mode=ALL&page_size=1"
        reader = self.server.screen_reader
        self.assertEqual(self.request(path + "?" + query, auth=False)[0], 401)
        self.assertIsNone(reader.pool)
        expected = read_info(self.ledger, query)
        self.assertEqual(self.request(path + "?" + query), (200, expected))
        self.assertNotEqual(reader.pool.submit(os.getpid).result(5), os.getpid())
        self.assertEqual(self.request(path + "?" + all_query), (200, read_info(self.ledger, all_query)))
        with reader.slot:
            self.assertEqual(self.request(path + "?" + query), (503, {"error": "SCREEN_BUSY"}))
            self.assertEqual(self.request(path + "?" + all_query), (200, read_info(self.ledger, all_query)))
            self.assertEqual(self.request("/health")[0], 200)
        # Watermark-validated cache hit on repeated STARTUP pagination/search, invalidated on DB write.
        self.assertEqual(self.request(path + "?" + query + "&q=000001"), (200, read_info(self.ledger, query + "&q=000001")))
        with self.ledger._connect() as conn, conn.transaction():
            conn.execute("""INSERT INTO supplier_market_batches(batch_id,provider,endpoint,scope,collected_at,row_count,body)
                VALUES(%s,'tushare','stock_basic','{}',now(),0,'{}')""", ("wm-" + uuid4().hex,))
        self.assertEqual(self.request(path + "?" + query), (200, read_info(self.ledger, query)))

    def test_live_etf_snapshot_rolls_back_with_outbox_and_retries_delivery(self):
        self.publish("round")
        at = "2026-11-13T09:35:05+08:00"
        rows = {CODE: dict(observed_at=at, price_cny="0.82")}
        original_encode = market_snapshots.encode

        def fail_outbox(body):
            if body.get("dataset") == market_snapshots.LIVE_ETFS:
                raise ValueError("write failed before outbox insert")
            return original_encode(body)

        with patch.object(market_snapshots, "encode", side_effect=fail_outbox):
            with self.assertRaisesRegex(ValueError, "outbox insert"):
                market_snapshots.publish_live_etfs(self.ledger, rows, moment(at))
        with self.ledger._connect() as conn:
            self.assertIsNone(market_snapshots.read_snapshot(conn, self.ns, market_snapshots.LIVE_ETFS))

        path = "/api/v2/workspace/sector-etf-info?kind=etfs&q=" + CODE
        with self.connect() as ws:
            ws.send(json.dumps({"ticket": self.ticket(), "topics": ["market"]}))
            initial = json.loads(ws.recv(timeout=5))
            failed_cache = Mock()
            failed_cache.eval.side_effect = RedisConnectionError("unavailable")
            market_snapshots.publish_live_etfs(self.ledger, rows, moment(at))
            with self.ledger._connect() as conn:
                self.assertEqual(conn.execute(
                    "SELECT state,attempts FROM outbox WHERE ns=%s AND payload->>'dataset'='etf-live'",
                    (self.ns,),
                ).fetchone(), ("PENDING", 0))
            self.assertEqual(market_snapshots.dispatch_market(self.ledger, failed_cache), "PENDING")
            with self.ledger._connect() as conn:
                saved = conn.execute(
                    "SELECT state,attempts FROM outbox WHERE ns=%s AND payload->>'dataset'='etf-live'",
                    (self.ns,),
                ).fetchone()
                self.assertEqual(saved, ("PENDING", 1))
                conn.execute("UPDATE outbox SET next_attempt=clock_timestamp() WHERE ns=%s", (self.ns,))
            self.assertEqual(self.request(path)[1]["items"][0]["observed_at"], at)
            self.assertEqual(market_snapshots.dispatch_market(self.ledger, self.cache), "SENT")
            update = json.loads(ws.recv(timeout=5))
            self.assertEqual((update["type"], update["data"]["dataset"], update["data"]["observed_at"]),
                             ("update", "etf-live", at))

        self.publish("late-round")
        market_snapshots.publish_live_etfs(self.ledger, rows, moment(at))
        market_snapshots.publish_live_etfs(
            self.ledger, {CODE: dict(observed_at=AT, price_cny="0.79")}, moment(at)
        )
        self.assertEqual(self.cache.xlen(stream_key(self.ns)), 3)
        with self.connect() as ws:
            ws.send(json.dumps({"ticket": self.ticket(), "after_cursor": initial["cursor"]}))
            self.assertEqual(json.loads(ws.recv(timeout=5))["data"]["observed_at"], at)
        item = self.request(path)[1]["items"][0]
        self.assertEqual((item["price_cny"], item["source"], item["observed_at"]), ("0.82", "tickflow", at))

    def test_child_drains_committed_backlog_to_one_latest_websocket_update(self):
        first = "2026-11-13T09:35:05+08:00"
        latest = "2026-11-13T09:35:10+08:00"
        with self.connect() as ws:
            ws.send(json.dumps({"ticket": self.ticket(), "topics": ["market"]}))
            self.assertEqual(json.loads(ws.recv(timeout=5))["type"], "snapshot")
            for at, price in ((first, "0.82"), (latest, "0.83")):
                market_snapshots.publish_live_etfs(self.ledger, {CODE: dict(observed_at=at, price_cny=price)}, moment(at))
            self.assertEqual(self.cache.xlen(stream_key(self.ns)), 0)
            with RedisExecutor(self.ledger):
                update = json.loads(ws.recv(timeout=8))
                self.assertEqual((update["type"], update["data"]["observed_at"]), ("update", latest))
                deadline = monotonic() + 6
                while True:
                    with self.ledger._connect() as conn:
                        sent, = conn.execute("SELECT count(*) FROM outbox WHERE ns=%s AND state='SENT'",
                                             (self.ns,)).fetchone()
                    if sent == 2 or monotonic() >= deadline:
                        break
                    sleep(0.1)
            self.assertEqual(sent, 2)
            self.assertEqual(self.cache.xlen(stream_key(self.ns)), 1)
