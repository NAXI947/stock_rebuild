"""SQLite handles are opened, arbitrated and closed by one off-loop thread."""
import asyncio
from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import get_ident
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from modules.strategy_hermes.stage2 import octop_bridge as bridge


class BridgeIOTests(IsolatedAsyncioTestCase):
    async def test_setup_and_route_connections_stay_off_the_event_loop(self):
        with TemporaryDirectory(dir=os.environ.get("STAGE1_TEST_ROOT")) as directory:
            target = Path(directory) / "octop.db"
            with closing(sqlite3.connect(target)) as db:
                db.executescript("""
                    CREATE TABLE agents(agent_id,enabled,config_json);
                    INSERT INTO agents VALUES('my-stock',1,'{"skills_disabled":["a-share-hotspot-scout"]}');
                    CREATE TABLE sessions(channel_metadata,channel_id,agent_id,user_id,channel_type,channel_chat_type);
                    CREATE TABLE channels(channel_id,agent_id,user_id,config_json,kind,enabled);
                """)
            threads = []
            class Connection(sqlite3.Connection):
                def close(self):
                    threads.append(("close", get_ident()))
                    super().close()

            def connect():
                threads.append(("open", get_ident()))
                return sqlite3.connect(f"file:{target.as_posix()}?mode=ro", uri=True, factory=Connection)

            with patch.object(bridge, "_open_db", connect), patch.dict(
                os.environ, STOCK_V4_QQ_ROUTE_SHA256=sha256(b"unused").hexdigest()
            ):
                analyzed, sent = await asyncio.gather(
                    bridge.analyze({"sectors":[{"sector_id":"example"}]}, 2),
                    bridge.send_qq({"text":"example"}, 2),
                )
            self.assertEqual(analyzed["error_type"], "OCTOP_SKILL_DISABLED")
            self.assertEqual(sent, {"status":"REJECTED","message_posts":0})
            self.assertEqual(sorted(t for op,t in threads if op=="open"), sorted(t for op,t in threads if op=="close"))
            self.assertEqual(len(threads), 4)
            self.assertTrue(all(t != get_ident() for _,t in threads))
