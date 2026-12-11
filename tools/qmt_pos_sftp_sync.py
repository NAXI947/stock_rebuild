# -*- coding: utf-8 -*-
"""Local-only Windows uploader: QMT FormulaOutput log -> SFTP latest_snapshot.json.

Reads the latest CRC32-verified complete-OK frame emitted by
qmt_position_readonly_model.py into XtClient_FormulaOutput_YYYYMMDD.log,
converts it to the standard qmt_bridge_v2 snapshot payload, and atomically
uploads it to the target server over SFTP with automatic exponential-backoff
reconnection and optional live status output for sync_panel.py.

After 15:00:30 the first complete frame of the day is also uploaded once to
snapshot/close/<YYYY-MM-DD>.json; the executor uses it as the next day's capital basis
and opening-check reference. ``--close-only`` uploads that close snapshot and exits
(used by the console when live sync is switched off at the close).

Zero trading calls, zero hardcoded keys (keys stay in the local config).
"""
import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
import posixpath
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from tools.qmt_pos_log_reader import (
    DEFAULT_ALLOWED_ETFS,
    default_log_path,
    is_complete_ok,
    read_log_frames,
    split_positions,
)

SHANGHAI = timezone(timedelta(hours=8))
CLOSE_AFTER = (15, 0, 30)


def close_eligible(doc, now=None):
    """True when the snapshot was taken today at/after 15:00:30 Shanghai time."""
    now = now or datetime.now(SHANGHAI)
    try:
        at = datetime.fromisoformat(doc["snapshot_at"])
    except (KeyError, TypeError, ValueError):
        return False
    return at.date() == now.date() and (at.hour, at.minute, at.second) >= CLOSE_AFTER and \
        (doc.get("statuses") or {}).get("ACCOUNT") == "OK" and (doc.get("statuses") or {}).get("POSITION") == "OK"


def close_remote_path(remote_path, day):
    return posixpath.join(posixpath.dirname(remote_path), "close", f"{day}.json")


def maybe_upload_close(doc, raw, *, status_file, upload):
    """Upload the close snapshot once per day. Returns the remote path or None."""
    if not close_eligible(doc):
        return None
    day = doc["snapshot_at"][:10]
    marker = os.path.join(os.path.dirname(os.path.abspath(status_file or ".")), f"close_{day}.done")
    if os.path.exists(marker):
        return None
    path = upload(raw, day)
    with open(marker, "w", encoding="utf-8") as fp:
        fp.write(datetime.now(SHANGHAI).isoformat())
    return path
BACKOFF_STEPS = (2.0, 5.0, 15.0, 30.0)


def _pad_deal_times(deals):
    out = []
    for item in deals:
        if isinstance(item, dict):
            digits = "".join(ch for ch in str(item.get("time") or "") if ch.isdigit())
            if len(digits) == 5:
                item = dict(item, time="0" + digits)
        out.append(item)
    return out


def build_bridge_snapshot(frame, *, environment, bridge_mode, account_alias):
    now_iso = datetime.now(SHANGHAI).isoformat(timespec="seconds")
    snap_at = frame.get("at") or now_iso
    return dict(
        schema_version="qmt_bridge_v2",
        environment=environment,
        bridge_mode=bridge_mode,
        account_alias=account_alias,
        account_tail=frame.get("account_tail") or "",
        sequence=int(frame.get("seq") or 0),
        snapshot_at=snap_at,
        reported_at=now_iso,
        statuses=frame.get("statuses") or {},
        cash_available=frame.get("cash_available"),
        cash_frozen=frame.get("cash_frozen") or "0",
        total_asset=frame.get("total_asset"),
        positions=frame.get("positions") or [],
        orders_count=int(frame.get("orders_count") or 0),
        deals_count=int(frame.get("deals_count") or 0),
        deals=_pad_deal_times(frame.get("deals") or []),
    )


def upload_sftp(payload_bytes, *, host, port, user, key_path, remote_path, known_hosts=None):
    import paramiko

    client = paramiko.SSHClient()
    known = os.path.expanduser(known_hosts or "~/.ssh/known_hosts")
    if os.path.isfile(known):
        client.load_host_keys(known)
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    pkey = paramiko.Ed25519Key.from_private_key_file(os.path.expanduser(key_path))
    client.connect(hostname=host, port=port, username=user, pkey=pkey, timeout=10)
    try:
        sftp = client.open_sftp()
        try:
            remote_dir = posixpath.dirname(remote_path)
            remote_name = posixpath.basename(remote_path)
            tmp_path = posixpath.join(remote_dir, f".tmp.{remote_name}.{os.getpid()}")
            with sftp.open(tmp_path, "wb") as fp:
                fp.write(payload_bytes)
                fp.flush()
            sftp.posix_rename(tmp_path, remote_path)
        finally:
            sftp.close()
    finally:
        client.close()


def write_status_atomic(status_path, status_doc):
    if not status_path:
        return
    parent = os.path.dirname(os.path.abspath(status_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{status_path}.tmp.{os.getpid()}"
    raw = json.dumps(status_doc, ensure_ascii=False, indent=2).encode("utf-8")
    with open(tmp, "wb") as fp:
        fp.write(raw)
        fp.flush()
    os.replace(tmp, status_path)


def build_status_doc(*, state, last_ok_at=None, last_error=None, consecutive_failures=0,
                     doc=None, allowed_etfs=()):
    now_iso = datetime.now(SHANGHAI).isoformat(timespec="seconds")
    payload = dict(
        updated_at=now_iso,
        state=state,
        last_ok_at=last_ok_at,
        last_error=last_error,
        consecutive_failures=int(consecutive_failures),
        pid=os.getpid(),
    )
    if doc:
        strat, non_strat, non_mv, base = split_positions(doc, set(allowed_etfs))
        payload.update(
            environment=doc.get("environment"),
            bridge_mode=doc.get("bridge_mode"),
            account_alias=doc.get("account_alias"),
            account_tail=doc.get("account_tail"),
            sequence=doc.get("sequence"),
            snapshot_at=doc.get("snapshot_at"),
            reported_at=doc.get("reported_at"),
            cash_available=doc.get("cash_available"),
            cash_frozen=doc.get("cash_frozen"),
            total_asset=doc.get("total_asset"),
            strategy_asset_base=base,
            non_strategy_market_value=non_mv,
            strategy_positions=strat,
            non_strategy_positions=non_strat,
            deals_count=doc.get("deals_count", 0),
        )
    return payload


def _load_cfg(path):
    if not path:
        return {}
    with open(path, "rb") as fp:
        return json.loads(fp.read().decode("utf-8"))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=None, help="Local JSON config path (never in Git)")
    ap.add_argument("--log", default=None, help="FormulaOutput log path (default today)")
    ap.add_argument("--environment", default=None)
    ap.add_argument("--bridge-mode", default=None)
    ap.add_argument("--account-alias", default=None)
    ap.add_argument("--allowed-etfs", default=None)
    ap.add_argument("--sftp-host", default=None)
    ap.add_argument("--sftp-port", type=int, default=None)
    ap.add_argument("--sftp-user", default=None)
    ap.add_argument("--sftp-key", default=None)
    ap.add_argument("--known-hosts", default=None)
    ap.add_argument("--remote-path", default=None)
    ap.add_argument("--local-out", default=None)
    ap.add_argument("--status-file", default=None)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--close-only", action="store_true", help="upload today's close snapshot once and exit")
    ap.add_argument("--interval", type=float, default=None)
    args = ap.parse_args()

    cfg = _load_cfg(args.config)
    log_override = args.log or cfg.get("log")
    environment = args.environment or cfg.get("environment") or "test"
    bridge_mode = args.bridge_mode or cfg.get("bridge_mode") or "dry_run"
    account_alias = args.account_alias or cfg.get("account_alias") or "stage-auto"
    raw_allowed = args.allowed_etfs or cfg.get("allowed_etfs") or DEFAULT_ALLOWED_ETFS
    if isinstance(raw_allowed, list):
        allowed_etfs = {str(s).strip().upper() for s in raw_allowed if str(s).strip()}
    else:
        allowed_etfs = {s.strip().upper() for s in str(raw_allowed).split(",") if s.strip()}
    sftp_host = args.sftp_host or cfg.get("sftp_host")
    sftp_port = int(args.sftp_port or cfg.get("sftp_port") or 22)
    sftp_user = args.sftp_user or cfg.get("sftp_user")
    sftp_key = args.sftp_key or cfg.get("sftp_key")
    known_hosts = args.known_hosts or cfg.get("known_hosts")
    remote_path = args.remote_path or cfg.get("remote_path")
    local_out = args.local_out or cfg.get("local_out")
    status_file = args.status_file or cfg.get("status_file")
    interval = float(args.interval or cfg.get("interval") or 5.0)

    def upload_close(raw_bytes, day):
        target = close_remote_path(remote_path, day)
        upload_sftp(raw_bytes, host=sftp_host, port=sftp_port, user=sftp_user, key_path=sftp_key,
                    remote_path=target, known_hosts=known_hosts)
        print(f"CLOSE_SNAPSHOT_OK {target}", flush=True)
        return target

    if args.close_only:
        frames = [f for f in read_log_frames(log_override or default_log_path(cfg.get("qmt_log_dir"))) if is_complete_ok(f)]
        if not frames:
            print("CLOSE_SNAPSHOT_NO_FRAME", flush=True)
            sys.exit(1)
        doc = build_bridge_snapshot(frames[-1], environment=environment, bridge_mode=bridge_mode,
                                    account_alias=account_alias)
        raw = json.dumps(doc, ensure_ascii=False, sort_keys=True).encode("utf-8")
        done = maybe_upload_close(doc, raw, status_file=status_file, upload=upload_close)
        print("CLOSE_SNAPSHOT_" + ("UPLOADED" if done else "NOT_ELIGIBLE_OR_DONE"), flush=True)
        sys.exit(0)

    last_key = None
    last_push = 0.0
    last_ok_at = None
    last_doc = None
    failures = 0

    while True:
        log_path = log_override or default_log_path(cfg.get("qmt_log_dir"))
        try:
            frames = [f for f in read_log_frames(log_path) if is_complete_ok(f)]
            if not frames:
                write_status_atomic(
                    status_file,
                    build_status_doc(
                        state="WAITING_QMT",
                        last_ok_at=last_ok_at,
                        last_error="No complete OK frame in QMT FormulaOutput log",
                        consecutive_failures=failures,
                        doc=last_doc,
                        allowed_etfs=allowed_etfs,
                    ),
                )
                print(f"NO_COMPLETE_FRAME in {log_path}", flush=True)
                if args.once:
                    sys.exit(1)
            else:
                latest = frames[-1]
                key = (latest.get("seq"), latest.get("at"))
                if args.once or key != last_key or (time.monotonic() - last_push >= 15.0):
                    doc = build_bridge_snapshot(
                        latest,
                        environment=environment,
                        bridge_mode=bridge_mode,
                        account_alias=account_alias,
                    )
                    raw = json.dumps(doc, ensure_ascii=False, sort_keys=True).encode("utf-8")
                    if local_out:
                        with open(local_out, "wb") as fp:
                            fp.write(raw)
                    if sftp_host:
                        if not (sftp_user and sftp_key and remote_path):
                            raise ValueError("sftp_user, sftp_key, and remote_path are required")
                        upload_sftp(
                            raw,
                            host=sftp_host,
                            port=sftp_port,
                            user=sftp_user,
                            key_path=sftp_key,
                            remote_path=remote_path,
                            known_hosts=known_hosts,
                        )
                    if sftp_host:
                        maybe_upload_close(doc, raw, status_file=status_file, upload=upload_close)
                    failures = 0
                    last_ok_at = datetime.now(SHANGHAI).isoformat(timespec="seconds")
                    last_doc = doc
                    last_key = key
                    last_push = time.monotonic()
                    write_status_atomic(
                        status_file,
                        build_status_doc(
                            state="ONLINE",
                            last_ok_at=last_ok_at,
                            last_error=None,
                            consecutive_failures=0,
                            doc=doc,
                            allowed_etfs=allowed_etfs,
                        ),
                    )
                    print(
                        f"SYNC_OK seq={doc['sequence']} at={doc['snapshot_at']} "
                        f"total_asset={doc['total_asset']} positions={len(doc['positions'])} "
                        f"deals={len(doc['deals'])}",
                        flush=True,
                    )
                else:
                    write_status_atomic(
                        status_file,
                        build_status_doc(
                            state="ONLINE",
                            last_ok_at=last_ok_at,
                            last_error=None,
                            consecutive_failures=0,
                            doc=last_doc,
                            allowed_etfs=allowed_etfs,
                        ),
                    )
            sleep_for = interval
        except Exception as exc:
            failures += 1
            err_msg = f"{type(exc).__name__}: {exc}"
            write_status_atomic(
                status_file,
                build_status_doc(
                    state="RECONNECTING",
                    last_ok_at=last_ok_at,
                    last_error=err_msg[:200],
                    consecutive_failures=failures,
                    doc=last_doc,
                    allowed_etfs=allowed_etfs,
                ),
            )
            print(f"SYNC_RETRY failures={failures} err={err_msg}", flush=True)
            if args.once:
                raise
            sleep_for = BACKOFF_STEPS[min(failures - 1, len(BACKOFF_STEPS) - 1)]

        if args.once:
            break
        time.sleep(sleep_for)


if __name__ == "__main__":
    main()
