"""Re-baseline the shadow live_follow from the live ledger (run by a timer at 08:50 on weekdays).

Stops the shadow follower and its mirror, takes a consistent copy of the live ledger with the
SQLite online backup API (the live file is opened read-only; never a plain cp), archives the
previous shadow ledger and mirror queue state, swaps the new ledger in atomically and restarts
both services. Afterwards it checks that the new schema tables (skipped_cycle, ...) are present
and that the follower started without errors. The live queue and live ledger are never written.
"""
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

LIVE_LEDGER = "/var/lib/hermes-signal-bridge/live_follow.sqlite"
STATE = "/var/lib/hermes-live-follow-shadow"
MIRROR = "/srv/hermes-qmt-bridge/prod/live/shadow-mirror"
FOLLOWER, MIRROR_UNIT = "hermes-live-follow-shadow.service", "hermes-live-follow-shadow-mirror.service"
QUEUES = ("pending", "pending_archive", "control", "control_archive", "receipts", "receipts_archive",
          "quarantine", "status")
TABLES = {"meta", "live_cycle", "parent", "receipt", "event", "skipped_cycle"}


def sh(*cmd):
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()


def owner(name):
    import pwd
    p = pwd.getpwnam(name)
    return p.pw_uid, p.pw_gid


def backup(src_path, dst_path):
    src = sqlite3.connect("file:" + src_path + "?mode=ro", uri=True, timeout=10)
    dst = sqlite3.connect(dst_path)
    try:
        src.backup(dst)
        ok = dst.execute("pragma integrity_check").fetchone()[0]
        if ok != "ok":
            raise RuntimeError("integrity_check: " + ok)
        counts = {t: dst.execute(f"select count(*) from {t}").fetchone()[0] for t in ("parent", "receipt", "live_cycle")}
    finally:
        dst.close()
        src.close()
    return counts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live-ledger", default=LIVE_LEDGER)
    ap.add_argument("--state", default=STATE)
    ap.add_argument("--mirror", default=MIRROR)
    ap.add_argument("--no-services", action="store_true", help="drill: do not stop/start systemd units")
    a = ap.parse_args()
    uid, gid = owner("hermes_shadow")
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    state, mirror = Path(a.state), Path(a.mirror)
    report = dict(at=stamp)
    if not a.no_services:
        sh("systemctl", "stop", FOLLOWER, MIRROR_UNIT)
    try:
        tmp = state / f".rebaseline-{stamp}.sqlite"
        report["copied"] = backup(a.live_ledger, str(tmp))
        os.chown(tmp, uid, gid)
        os.chmod(tmp, 0o640)
        days = state / "days"
        days.mkdir(exist_ok=True)
        os.chown(days, uid, gid)
        ledger = state / "live_follow.sqlite"
        if ledger.exists():
            os.replace(ledger, days / f"live_follow-{stamp}.sqlite")
        os.replace(tmp, ledger)
        old = mirror / "_days" / stamp
        old.mkdir(parents=True)
        for q in QUEUES:
            if (mirror / q).exists():
                shutil.move(str(mirror / q), str(old / q))
        for p in (mirror / "_days", old):
            os.chown(p, uid, gid)
        (mirror / "receipts").mkdir(mode=0o750)
        os.chown(mirror / "receipts", uid, gid)
        report["archived"] = str(old)
    finally:
        if not a.no_services:
            sh("systemctl", "start", MIRROR_UNIT, FOLLOWER)
    if not a.no_services:
        since = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        time.sleep(6)
        report["active"] = sh("systemctl", "is-active", MIRROR_UNIT, FOLLOWER).split()
        report["restarts"] = sh("systemctl", "show", FOLLOWER, "-p", "NRestarts", "--value")
        journal = subprocess.run(["journalctl", "-u", FOLLOWER, "-u", MIRROR_UNIT, "--since", since, "--no-pager", "-q"],
                                 capture_output=True, text=True).stdout
        report["errors"] = [l for l in journal.splitlines() if "ERROR" in l or "Traceback" in l][:5]
    db = sqlite3.connect("file:" + str(state / "live_follow.sqlite") + "?mode=ro", uri=True)
    report["tables_missing"] = sorted(TABLES - {r[0] for r in db.execute("select name from sqlite_master where type='table'")})
    db.close()
    if a.no_services:                       # the follower creates new tables when it opens the ledger
        report["note"] = "drill: table check runs after the follower opens the ledger"
    ok = ((a.no_services or not report["tables_missing"]) and not report.get("errors")
          and report.get("active", ["active", "active"]) == ["active", "active"] and report.get("restarts", "0") == "0")
    report["ok"] = ok
    print("SHADOW_REBASELINE", json.dumps(report, ensure_ascii=False), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
