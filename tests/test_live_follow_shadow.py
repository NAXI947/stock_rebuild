"""Shadow live_follow mirror: one-way copy of live heartbeat, snapshots and on-demand receipts."""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tools import live_follow_shadow_mirror as mirror


def _write(path, doc, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


class MirrorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.src, self.dst, self.ledger = root / "auto", root / "shadow-mirror", root / "shadow.sqlite"
        self.dst.mkdir()
        mirror.prepare(self.dst, -1)
        db = sqlite3.connect(self.ledger)
        db.executescript("create table parent(id text primary key); create table receipt(name text primary key);")
        db.commit()
        db.close()

    def test_copies_heartbeat_latest_and_close_snapshots(self):
        _write(self.src / "heartbeat" / "hb_pc1.json", {"seq": 1})
        _write(self.src / "snapshot" / "latest_snapshot.json", {"total_asset": "100"})
        _write(self.src / "snapshot" / "close" / "2026-12-11.json", {"total_asset": "90"}, mtime=1_800_000_000)
        _write(self.src / "snapshot" / "close" / ".tmp.2026-12-14.json", {"total_asset": "1"})
        (self.dst / "heartbeat" / "hb_gone.json").write_text("{}", encoding="utf-8")

        mirror.mirror_state(self.src, self.dst, -1)

        self.assertEqual(json.loads((self.dst / "heartbeat" / "hb_pc1.json").read_text())["seq"], 1)
        self.assertFalse((self.dst / "heartbeat" / "hb_gone.json").exists())
        self.assertEqual(json.loads((self.dst / "snapshot" / "latest_snapshot.json").read_text())["total_asset"], "100")
        close = self.dst / "snapshot" / "close"
        self.assertEqual(sorted(os.listdir(close)), ["2026-12-11.json"])
        self.assertEqual(json.loads((close / "2026-12-11.json").read_text())["total_asset"], "90")
        self.assertEqual(int((close / "2026-12-11.json").stat().st_mtime), 1_800_000_000)

    def test_close_snapshot_is_recopied_only_when_it_changes(self):
        src = self.src / "snapshot" / "close" / "2026-12-14.json"
        _write(src, {"total_asset": "90"}, mtime=1_800_000_000)
        mirror.mirror_state(self.src, self.dst, -1)
        dst = self.dst / "snapshot" / "close" / "2026-12-14.json"

        dst.write_text(json.dumps({"total_asset": "XX"}), encoding="utf-8")   # same size, same mtime: left alone
        os.utime(dst, (1_800_000_000, 1_800_000_000))
        mirror.mirror_state(self.src, self.dst, -1)
        self.assertEqual(json.loads(dst.read_text())["total_asset"], "XX")

        _write(src, {"total_asset": "95"}, mtime=1_800_000_500)             # re-uploaded close snapshot
        mirror.mirror_state(self.src, self.dst, -1)
        self.assertEqual(json.loads(dst.read_text())["total_asset"], "95")

    def test_live_without_close_directory_is_tolerated(self):
        _write(self.src / "snapshot" / "latest_snapshot.json", {"total_asset": "100"})
        mirror.mirror_state(self.src, self.dst, -1)
        self.assertEqual(os.listdir(self.dst / "snapshot" / "close"), [])

    def test_receipts_are_delivered_only_for_parents_the_shadow_emitted(self):
        db = sqlite3.connect(self.ledger)
        db.execute("insert into parent values('known')")
        db.execute("insert into receipt values('known__r1.json')")
        db.commit()
        db.close()
        for cid, rev in (("known", 1), ("known", 2), ("other", 1)):
            _write(self.src / "receipts_archive" / f"{cid}__r{rev}.json", {"client_order_id": cid, "revision": rev})

        delivered = mirror.deliver_receipts(self.src, self.dst, self.ledger, -1, log=lambda *a, **k: None)

        self.assertEqual(delivered, ["known__r2.json"])
        self.assertEqual(os.listdir(self.dst / "receipts"), ["known__r2.json"])


if __name__ == "__main__":
    unittest.main()