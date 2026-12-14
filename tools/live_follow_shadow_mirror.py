"""One-way mirror from the live QMT queue into the shadow queue root.

Copies heartbeat/hb_*.json, snapshot/latest_snapshot.json and snapshot/close/*.json every second, so
the shadow follower runs the same opening check and capital basis as the live one. Live receipts
(receipts/ and receipts_archive/) are delivered on demand only: a receipt is written into the
shadow receipts/ once its client_order_id is known to the shadow (a pending/ or pending_archive/
file, or a parent row in the shadow ledger), and only if the shadow has not already recorded or
archived that receipt name. Without this gate the shadow would ingest a receipt before emitting
its parent, record it as UNKNOWN_PARENT_RECEIPT and archive it, never applying the fill.

The live queue is never written (the systemd unit mounts it read-only). All writes in the mirror
are atomic: '.tmp.<name>' then os.replace(); live_follow skips dot files.
"""
import argparse
import json
import os
import sqlite3
import time
from pathlib import Path

LIVE = "/srv/hermes-qmt-bridge/prod/live/auto"
MIRROR = "/srv/hermes-qmt-bridge/prod/live/shadow-mirror"
LEDGER = "/var/lib/hermes-live-follow-shadow/live_follow.sqlite"


def atomic(dst, raw, gid, mtime=None):
    tmp = dst.with_name(".tmp." + dst.name)
    with open(tmp, "wb") as fp:
        fp.write(raw)
        fp.flush()
        os.fsync(fp.fileno())
    os.chmod(tmp, 0o640)
    if gid >= 0:
        os.chown(tmp, 0, gid)
    if mtime is not None:
        os.utime(tmp, (mtime, mtime))
    os.replace(tmp, dst)


def copy_if_changed(src, dst, gid):
    try:
        raw = src.read_bytes()
        mtime = src.stat().st_mtime
    except OSError:
        return
    try:
        if dst.read_bytes() == raw:
            return
    except OSError:
        pass
    atomic(dst, raw, gid, mtime)


def mirror_state(src, dst, gid):
    hb_src, hb_dst = src / "heartbeat", dst / "heartbeat"
    names = {n for n in os.listdir(hb_src) if n.startswith("hb_") and n.endswith(".json")} if hb_src.is_dir() else set()
    for name in names:
        copy_if_changed(hb_src / name, hb_dst / name, gid)
    for name in os.listdir(hb_dst):
        if name.startswith("hb_") and name.endswith(".json") and name not in names:
            (hb_dst / name).unlink(missing_ok=True)
    copy_if_changed(src / "snapshot" / "latest_snapshot.json", dst / "snapshot" / "latest_snapshot.json", gid)
    mirror_close(src, dst, gid)


def mirror_close(src, dst, gid):
    """Close snapshots (snapshot/close/<day>.json): the follower's opening check and capital basis."""
    close_src, close_dst = src / "snapshot" / "close", dst / "snapshot" / "close"
    if not close_src.is_dir():
        return
    for name in sorted(os.listdir(close_src)):
        if name.startswith(".") or not name.endswith(".json"):
            continue
        try:
            s, d = (close_src / name).stat(), (close_dst / name).stat()
            if s.st_size == d.st_size and int(s.st_mtime) == int(d.st_mtime):
                continue           # unchanged since the last copy: atomic() keeps the source mtime
        except OSError:
            pass
        copy_if_changed(close_src / name, close_dst / name, gid)


def prepare(dst, gid):
    """Directories the mirror writes. snapshot/close is created group-readable for the shadow follower."""
    for sub in ("heartbeat", "snapshot", "receipts"):
        (dst / sub).mkdir(exist_ok=True)
    close = dst / "snapshot" / "close"
    if not close.is_dir():
        close.mkdir()
        os.chmod(close, 0o750)
        if gid >= 0:
            os.chown(close, 0, gid)


def shadow_known(dst, ledger):
    """Parents the shadow has emitted, and receipt names it has already consumed."""
    parents, seen = set(), set()
    for sub in ("pending", "pending_archive"):
        d = dst / sub
        if d.is_dir():
            parents.update(n[:-5] for n in os.listdir(d) if n.endswith(".json") and not n.startswith("."))
    for sub in ("receipts", "receipts_archive", "quarantine"):
        d = dst / sub
        if d.is_dir():
            seen.update(n for n in os.listdir(d) if n.endswith(".json") and not n.startswith("."))
    try:
        db = sqlite3.connect("file:" + str(ledger) + "?mode=ro", uri=True, timeout=0.5)
        try:
            parents.update(r[0] for r in db.execute("select id from parent"))
            seen.update(r[0] for r in db.execute("select name from receipt"))
        finally:
            db.close()
    except sqlite3.Error:
        return None, None          # ledger busy or mid-rebaseline: deliver nothing this pass
    return parents, seen


def deliver_receipts(src, dst, ledger, gid, log=print):
    parents, seen = shadow_known(dst, ledger)
    if parents is None:
        return []
    out = dst / "receipts"
    delivered = []
    for sub in ("receipts", "receipts_archive"):
        d = src / sub
        if not d.is_dir():
            continue
        for name in sorted(os.listdir(d)):
            if name.startswith(".") or not name.endswith(".json") or name in seen:
                continue
            try:
                raw = (d / name).read_bytes()
                msg = json.loads(raw)
                cid, rev = msg["client_order_id"], int(msg["revision"])
            except (OSError, ValueError, KeyError, TypeError):
                continue           # a live file being replaced, or not a receipt: retry next pass
            if name != f"{cid}__r{rev}.json" or cid not in parents:
                continue
            atomic(out / name, raw, gid)
            seen.add(name)
            delivered.append(name)
            log("RECEIPT_DELIVERED", name, flush=True)
    return delivered


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gid", type=int, default=-1)
    ap.add_argument("--live", default=LIVE)
    ap.add_argument("--mirror", default=MIRROR)
    ap.add_argument("--ledger", default=LEDGER)
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    src, dst, ledger = Path(a.live), Path(a.mirror), Path(a.ledger)
    prepare(dst, a.gid)
    while True:
        for step in (lambda: mirror_state(src, dst, a.gid), lambda: deliver_receipts(src, dst, ledger, a.gid)):
            try:
                step()
            except Exception as exc:   # keep mirroring; the shadow follower fails closed on stale input
                print("MIRROR_ERROR", type(exc).__name__, str(exc)[:160], flush=True)
        if a.once:
            break
        time.sleep(1)


if __name__ == "__main__":
    main()
