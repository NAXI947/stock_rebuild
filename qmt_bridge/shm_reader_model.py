# -*- coding: utf-8 -*-
"""
Hermes SHM order model v2 (QMT embedded, READ-ONLY shared memory).

Paste into the QMT model editor, bind the live stock account, run in live trading mode.
Version: HSHM-2.0.4

Data flow: executor server -> SFTP -> Windows relay -> shared memory "hermes_signal_v2" -> this model
-> passorder / cancel. The model never writes the segment, never opens a socket or a file.

Gates kept here (last line of defence, see AGENTS.md 8):
  * relay heartbeat in the header must be fresh (<= RELAY_HB_TTL seconds), else no BUY/SELL
  * link state from the console: BUY only when ACTIVE; SELL when ACTIVE or EXIT_ONLY; CANCEL always
  * account tail, trade day, signal expiry, trading sessions (BUY < 14:55, SELL < 14:56:30)
  * BUY notional <= min(header fuse, HARD_MAX_ORDER_CNY); BUY count/day <= min(header, HARD_MAX_DAILY_BUYS)
  * BUY volume must be a multiple of 100; price rounded half-up to 0.001
  * each signal id is handled once per process; a reload aligns to write_seq (no history replay)

Log lines (parsed by the relay; one line each, key=value):
  HSHM ALIVE ver=... epoch=... seq=... dry=0|1
  HSHM ORDER sid=... side=BUY sym=... qty=... px=... rc=...
  HSHM DRYRUN sid=... side=... sym=... qty=... px=...
  HSHM REJECT sid=... reason=...
  HSHM CANCEL sid=... sysid=... rc=...
  HSHM CANCEL_SKIP sid=... reason=...
Python 3.6 compatible, ASCII only.
"""

import ctypes
import datetime
import json
import struct
import time
import zlib
from ctypes import wintypes
from decimal import Decimal, ROUND_HALF_UP

VERSION = "HSHM-2.0.4"
DRY_RUN = False             # True only for drills: prints HSHM DRYRUN instead of calling passorder
ACCOUNT = ""                # empty: use the account bound to the model run
HARD_MAX_ORDER_CNY = 30000  # absolute per-order ceiling; raise only when live capital grows
HARD_MAX_DAILY_BUYS = 10
RELAY_HB_TTL = 10
CANCEL_RETRY_SECONDS = 18  # relay owns the next attempt after 20 trading seconds
ALIVE_SECONDS = 5

SEG_NAME = "hermes_signal_v2"
SLOT_COUNT = 64
SLOT_SIZE = 1024
HEADER_SIZE = 32
SEG_SIZE = HEADER_SIZE + SLOT_COUNT * SLOT_SIZE
HDR_EPOCH, HDR_WRITE_SEQ, HDR_RELAY_HB, HDR_LINK_STATE = 0, 4, 8, 12
HDR_MAX_ORDER_CNY, HDR_MAX_DAILY_BUYS, HDR_PROTOCOL = 16, 20, 24
LINK_STOPPED, LINK_ACTIVE, LINK_EXIT_ONLY = 0, 1, 2
SLOT_SEQ, SLOT_PAYLOAD_LEN, SLOT_CRC32, SLOT_PAYLOAD = 0, 4, 8, 12
MAX_PAYLOAD = SLOT_SIZE - SLOT_PAYLOAD
FILE_MAP_READ = 0x0004
PRTYPE_LIMIT = 11
OP = {"BUY": 23, "SELL": 24}

if hasattr(ctypes, "WinDLL"):
    _k = ctypes.WinDLL("kernel32", use_last_error=True)
    _k.OpenFileMappingW.restype = wintypes.HANDLE
    _k.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    _k.MapViewOfFile.restype = ctypes.c_void_p
    _k.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
else:
    _k = None

_CTX = None
_view = None
_epoch = None
_last_seq = 0
_seen = set()
_cancels = {}          # sid -> {"ts": first_seen_ts, "sysid": sysid_str, "qerr": False}
_cancel_done = {}  # sid -> highest accepted attempt, not a broker terminal
_buys = {}             # day -> count of BUY passorder calls
_last_alive = 0.0


def _log(kind, **kv):
    parts = ["HSHM", kind]
    for key in sorted(kv):
        parts.append("%s=%s" % (key, str(kv[key]).replace(" ", "_")))
    print(" ".join(parts))


def _u32(off):
    return struct.unpack("<I", ctypes.string_at(_view + off, 4))[0]


def _mount():
    global _view
    if _view:
        return True
    if _k is None:
        return False
    h = _k.OpenFileMappingW(FILE_MAP_READ, False, SEG_NAME)
    if not h:
        return False
    v = _k.MapViewOfFile(h, FILE_MAP_READ, 0, 0, SEG_SIZE)
    if not v:
        return False
    _view = v
    return True


def _align(reason):
    global _last_seq
    _last_seq = _u32(HDR_WRITE_SEQ)
    _log("ALIGN", reason=reason, seq=_last_seq)


def _price(px):
    return float(Decimal(str(px)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP))


def _in_session(side, now):
    if now.weekday() >= 5:
        return False
    t = now.time()
    if datetime.time(9, 30) <= t < datetime.time(11, 30):
        return True
    cutoff = datetime.time(14, 55) if side == "BUY" else datetime.time(14, 56, 30)
    return datetime.time(13, 0) <= t < cutoff


def _cancel_open(now):
    if now.weekday() >= 5:
        return False
    t = now.time()
    return (datetime.time(9, 30) <= t <= datetime.time(11, 30)
            or datetime.time(13, 0) <= t <= datetime.time(15, 0))


def _common_gate(sig, now_ts):
    if ACCOUNT and sig.get("acct") and not ACCOUNT.endswith(str(sig.get("acct"))):
        return "ACCOUNT_TAIL"
    if sig.get("day") != datetime.date.today().isoformat():
        return "WRONG_DAY"
    try:
        if now_ts > float(sig.get("exp")):
            return "EXPIRED"
    except (TypeError, ValueError):
        return "BAD_EXPIRY"
    return None


def _order(ContextInfo, sig, now_ts):
    sid = sig.get("sid")
    side, sym = sig.get("side"), sig.get("sym")
    try:
        qty = int(sig.get("qty"))
        px = _price(sig.get("px"))
    except (TypeError, ValueError, ArithmeticError):
        return _log("REJECT", sid=sid, reason="BAD_TERMS")
    reason = _common_gate(sig, now_ts)
    hb_age = now_ts - _u32(HDR_RELAY_HB)
    link = _u32(HDR_LINK_STATE)
    now = datetime.datetime.now()
    if reason is None and side not in OP:
        reason = "BAD_SIDE"
    if reason is None and not (0 <= hb_age <= RELAY_HB_TTL):
        reason = "RELAY_HEARTBEAT"
    if reason is None and (link == LINK_STOPPED or (side == "BUY" and link != LINK_ACTIVE)):
        reason = "LINK_STATE_%d" % link
    if reason is None and not _in_session(side, now):
        reason = "OUTSIDE_SESSION"
    if reason is None and (qty <= 0 or px <= 0):
        reason = "NON_POSITIVE"
    if reason is None and side == "BUY":
        day = now.date().isoformat()
        cap = min(_u32(HDR_MAX_ORDER_CNY), HARD_MAX_ORDER_CNY)
        if qty % 100 != 0:
            reason = "NOT_ROUND_LOT"
        elif qty * px > cap:
            reason = "FUSE_NOTIONAL"
        elif _buys.get(day, 0) >= min(_u32(HDR_MAX_DAILY_BUYS), HARD_MAX_DAILY_BUYS):
            reason = "FUSE_DAILY_BUYS"
    if reason:
        return _log("REJECT", sid=sid, reason=reason)
    if DRY_RUN:
        return _log("DRYRUN", sid=sid, side=side, sym=sym, qty=qty, px=px)
    if side == "BUY":
        day = now.date().isoformat()
        _buys[day] = _buys.get(day, 0) + 1
    ctx = ContextInfo if ContextInfo is not None else _CTX
    rc = passorder(OP[side], 1101, ACCOUNT, sym, PRTYPE_LIMIT, px, qty, "HermesQmt", 2, sid, ctx)  # noqa: F821
    _log("ORDER", sid=sid, side=side, sym=sym, qty=qty, px=px, rc=rc)


def _find_order(ContextInfo, sid):
    rows = get_trade_detail_data(ACCOUNT, "STOCK", "ORDER")  # noqa: F821
    for r in rows or []:
        if str(getattr(r, "m_strRemark", "")) == sid:
            return r
    return None


def _sanitize_err(exc):
    tb = getattr(exc, "__traceback__", None)
    line = getattr(tb, "tb_lineno", 0)
    raw = "L%s_%s" % (line, str(exc)[:48])
    if ACCOUNT:
        raw = raw.replace(ACCOUNT, "account")
    out = "".join(ch if (ch.isalnum() or ch in "_.:-") else "_" for ch in raw)
    return out or "-"


def _try_cancel(ContextInfo, sid, now_ts):
    entry = _cancels.get(sid) or {"ts": now_ts, "sysid": "", "qerr": False, "cerr": False, "rerr": False}
    if not _cancel_open(datetime.datetime.now()):
        entry["ts"] = now_ts
        return False
    started = entry["ts"]
    sysid = str(entry.get("sysid") or "").strip()
    if not sysid:
        try:
            row = _find_order(ContextInfo, sid)
        except Exception as exc:
            if not entry.get("qerr"):
                entry["qerr"] = True
                _log("CANCEL_SKIP", sid=sid, reason="QUERY_" + type(exc).__name__, detail=_sanitize_err(exc))
            return (now_ts - started) > CANCEL_RETRY_SECONDS
        if row is None:
            if (now_ts - started) > CANCEL_RETRY_SECONDS:
                _log("CANCEL_SKIP", sid=sid, reason="ORDER_NOT_FOUND")
                return True
            return False
        sysid = str(getattr(row, "m_strOrderSysID", "") or "").strip()
        if not sysid:
            if (now_ts - started) > CANCEL_RETRY_SECONDS:
                _log("CANCEL_SKIP", sid=sid, reason="EMPTY_SYSID")
                return True
            return False
    try:
        ok = can_cancel_order(sysid, ACCOUNT, "STOCK")  # noqa: F821
    except Exception:
        ok = True
    if not ok:
        _log("CANCEL_SKIP", sid=sid, sysid=sysid, reason="NOT_CANCELLABLE")
        return True
    if DRY_RUN:
        _cancel_done[sid] = entry.get("attempt", 0)
        _log("CANCEL", sid=sid, sysid=sysid, rc="DRYRUN")
        return True
    ctx = ContextInfo if ContextInfo is not None else _CTX
    try:
        rc = cancel(sysid, ACCOUNT, "STOCK", ctx)  # noqa: F821
    except Exception as exc:
        if not entry.get("cerr"):
            entry["cerr"] = True
            _log("CANCEL_SKIP", sid=sid, sysid=sysid, reason="ERROR_" + type(exc).__name__, detail=_sanitize_err(exc))
        return (now_ts - started) > CANCEL_RETRY_SECONDS
    if not rc:
        if (now_ts - started) <= CANCEL_RETRY_SECONDS:
            if not entry.get("rerr"):
                entry["rerr"] = True
                _log("CANCEL_SKIP", sid=sid, sysid=sysid, reason="CANCEL_FALSE")
            return False
        _log("CANCEL_SKIP", sid=sid, sysid=sysid, reason="CANCEL_FALSE_TIMEOUT")
        return True
    _cancel_done[sid] = entry.get("attempt", 0)
    _log("CANCEL", sid=sid, sysid=sysid, rc=rc, attempt=entry.get("attempt", 0))
    return True


def _handle(ContextInfo, sig, now_ts):
    kind, sid = sig.get("t"), sig.get("sid")
    if kind == "ORDER":
        key = "ORDER:%s" % sid
        if not sid or key in _seen:
            return
        _seen.add(key)
        _order(ContextInfo, sig, now_ts)
    elif kind == "CANCEL":
        attempt = sig.get("cancel_attempt", 0)
        if not sid or type(attempt) is not int or not 0 <= attempt <= 2:
            return
        if attempt <= _cancel_done.get(sid, -1):
            return
        sysid = str(sig.get("sysid") or "").strip()
        key = "CANCEL:%s:%s:%d" % (sid, sysid, attempt)
        if key in _seen:
            return
        _seen.add(key)
        reason = _common_gate(dict(sig, exp=now_ts + 1), now_ts)   # a cancel never expires
        if reason:
            return _log("CANCEL_SKIP", sid=sid, reason=reason)
        cur = _cancels.get(sid)
        if cur is None or attempt > cur.get("attempt", 0):
            _cancels[sid] = {"ts": now_ts, "sysid": sysid, "attempt": attempt,
                             "qerr": False, "cerr": False, "rerr": False}
        elif sysid and not cur.get("sysid"):
            cur["sysid"] = sysid
            cur["ts"] = now_ts
            cur["cerr"] = False
            cur["rerr"] = False
    else:
        key = "%s:%s" % (kind, sid)
        if not sid or key in _seen:
            return
        _seen.add(key)
        _log("REJECT", sid=sid, reason="BAD_KIND")


def _tick(ContextInfo=None, *args, **kwargs):
    global _CTX, _epoch, _last_seq, _last_alive
    if ContextInfo is not None:
        _CTX = ContextInfo
    else:
        ContextInfo = _CTX
    if not _mount():
        return
    now_ts = time.time()
    if now_ts - _last_alive >= ALIVE_SECONDS:
        _last_alive = now_ts
        _log("ALIVE", ver=VERSION, epoch=_u32(HDR_EPOCH), seq=_last_seq, dry=int(DRY_RUN),
             proto=_u32(HDR_PROTOCOL))
    if _u32(HDR_PROTOCOL) != 2:
        return
    epoch, write_seq = _u32(HDR_EPOCH), _u32(HDR_WRITE_SEQ)
    if _epoch is None or epoch != _epoch:
        label = "mount" if _epoch is None else "epoch"
        _epoch = epoch
        _align(label)
        return
    if write_seq - _last_seq > SLOT_COUNT:
        _align("overflow")
    for seq in range(_last_seq + 1, write_seq + 1):
        base = HEADER_SIZE + (seq % SLOT_COUNT) * SLOT_SIZE
        if _u32(base + SLOT_SEQ) != seq:
            continue
        n = _u32(base + SLOT_PAYLOAD_LEN)
        if n == 0 or n > MAX_PAYLOAD:
            _last_seq = seq
            continue
        raw = ctypes.string_at(_view + base + SLOT_PAYLOAD, n)
        if (zlib.crc32(raw) & 0xFFFFFFFF) != _u32(base + SLOT_CRC32):
            _log("CRC_FAIL", seq=seq)
            return            # torn write: retry next tick
        _last_seq = seq
        try:
            sig = json.loads(raw.decode("ascii"))
        except (ValueError, UnicodeDecodeError):
            _log("REJECT", sid="-", reason="BAD_JSON")
            continue
        try:
            _handle(ContextInfo, sig, now_ts)
        except Exception as exc:
            _log("REJECT", sid=sig.get("sid"), reason="ERROR_" + type(exc).__name__)
    for sid in list(_cancels):
        try:
            done = _try_cancel(ContextInfo, sid, now_ts)
        except Exception as exc:
            entry = _cancels.get(sid) or {"ts": now_ts}
            if not entry.get("cerr"):
                entry["cerr"] = True
                _log("CANCEL_SKIP", sid=sid, reason="ERROR_" + type(exc).__name__, detail=_sanitize_err(exc))
            done = (now_ts - entry.get("ts", now_ts)) > CANCEL_RETRY_SECONDS
        if done:
            _cancels.pop(sid, None)


def init(ContextInfo):
    global _CTX, ACCOUNT
    _CTX = ContextInfo
    if ContextInfo.do_back_test:
        print("HSHM requires an ordinary model run, not back-test")
        return
    if not ACCOUNT:
        src = getattr(ContextInfo, "account", None) or globals().get("account")
        if src:
            ACCOUNT = str(src).strip()
    if ACCOUNT and hasattr(ContextInfo, "set_account"):
        try:
            ContextInfo.set_account(ACCOUNT)
        except Exception:
            pass
    _log("INIT", ver=VERSION, tail=ACCOUNT[-4:] if ACCOUNT else "none", dry=int(DRY_RUN))
    _tick(ContextInfo)
    ContextInfo.schedule_run(_tick, datetime.datetime.now(), -1, datetime.timedelta(seconds=1), "hermes_shm_v2")


def handlebar(ContextInfo):
    global _CTX
    if getattr(ContextInfo, "do_back_test", False):
        return
    try:
        if not ContextInfo.is_last_bar():
            return
    except Exception:
        pass
    _CTX = ContextInfo
    if _cancels:
        _tick(ContextInfo)
