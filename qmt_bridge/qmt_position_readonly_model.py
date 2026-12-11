# -*- coding: utf-8 -*-
"""
Hermes QMT read-only position/account/order/deal collector (FormulaOutput print). Version HPOS-2.0.0.

Paste into the QMT model editor and run in live trading mode with the broker
account bound. It calls the official read-only get_trade_detail_data API every
5 seconds and prints one CRC32-framed ASCII JSON line to FormulaOutput log.

Constraints:
  - Pure ASCII, Python 3.6.8 compatible.
  - NO shared memory, NO network/TCP, NO FileIO, NO trading API calls.
"""

import datetime
import json
import math
import zlib

ACCOUNT = ""  # leave empty to use the account bound to the model run
INTERVAL_SECONDS = 5
MAX_DEALS = 50
MAX_ORDERS = 50
VERSION = "HPOS-2.0.0"
FRAME_BEGIN = "HERMES_POS_SNAP_BEGIN"
FRAME_END = "HERMES_POS_SNAP_END"

_seq = 0


def _num(val):
    f = float(val)
    if not math.isfinite(f):
        raise ValueError("non-finite")
    return ("%.8f" % f).rstrip("0").rstrip(".") or "0"


def _sym(row):
    return str(row.m_strInstrumentID) + "." + str(row.m_strExchangeID)


def _pad_time(val):
    s = str(val or "").strip()
    if len(s) == 5 and s.isdigit():
        return "0" + s
    return s


def _safe_rows(ContextInfo, kind):
    try:
        rows = get_trade_detail_data(ACCOUNT, "STOCK", kind)  # noqa: F821
    except Exception as exc:
        msg = str(exc).replace("\n", " ")[:40]
        return [], "ERR:%s:%s" % (type(exc).__name__, msg)
    if rows is None:
        return [], "NONE"
    try:
        for row in rows:
            acct = getattr(row, "m_strAccountID", ACCOUNT)
            if acct not in (ACCOUNT, "", None):
                return [], "ACCOUNT_MISMATCH"
    except Exception as exc:
        return [], "ERR:" + type(exc).__name__
    return list(rows), "OK"


def build_snapshot(ContextInfo, seq):
    statuses = {}
    funds, statuses["ACCOUNT"] = _safe_rows(ContextInfo, "ACCOUNT")
    poss, statuses["POSITION"] = _safe_rows(ContextInfo, "POSITION")
    orders, statuses["ORDER"] = _safe_rows(ContextInfo, "ORDER")
    deals, statuses["DEAL"] = _safe_rows(ContextInfo, "DEAL")

    snap = dict(
        schema="qmt_pos_snap_v2",
        ver=VERSION,
        seq=int(seq),
        at=datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        account_bound=bool(ACCOUNT),
        account_tail=ACCOUNT[-4:] if len(ACCOUNT) >= 4 else "",
        statuses=statuses,
        cash_available=None,
        cash_frozen=None,
        total_asset=None,
        positions=[],
        orders_count=len(orders),
        deals_count=len(deals),
        deals=[],
        orders=[],
    )

    try:
        if funds:
            f0 = funds[0]
            snap["cash_available"] = _num(f0.m_dAvailable)
            snap["cash_frozen"] = _num(f0.m_dFrozenCash)
            snap["total_asset"] = _num(f0.m_dBalance)
    except Exception as exc:
        statuses["ACCOUNT"] = "FIELD_ERR:" + type(exc).__name__

    try:
        for p in poss:
            vol = int(getattr(p, "m_nVolume", 0) or 0)
            if vol != 0:
                snap["positions"].append(dict(
                    symbol=_sym(p),
                    total_shares=vol,
                    sellable_shares=int(getattr(p, "m_nCanUseVolume", 0) or 0),
                    frozen_shares=int(getattr(p, "m_nFrozenVolume", 0) or 0),
                    market_value=_num(getattr(p, "m_dMarketValue", 0.0) or 0.0),
                    unit_cost=_num(getattr(p, "m_dOpenPrice", 0.0) or 0.0),
                    float_profit=_num(getattr(p, "m_dFloatProfit", 0.0) or 0.0),
                ))
    except Exception as exc:
        statuses["POSITION"] = "FIELD_ERR:" + type(exc).__name__

    try:
        for d in deals[-MAX_DEALS:]:
            raw_fee = getattr(d, "m_dComission", None)
            if raw_fee in (None, 0, 0.0):
                raw_fee = getattr(d, "m_dCommission", None)
            fee_val = None
            try:
                if raw_fee is not None and float(raw_fee) > 0.0:
                    fee_val = _num(float(raw_fee))
            except Exception:
                fee_val = None
            deal_row = dict(
                id=str(getattr(d, "m_strTradeID", "")),
                sysid=str(getattr(d, "m_strOrderSysID", "")),
                remark=str(getattr(d, "m_strRemark", "")),
                symbol=_sym(d),
                side="BUY" if getattr(d, "m_nOffsetFlag", 0) == 48 else "SELL",
                quantity=int(getattr(d, "m_nVolume", 0) or 0),
                price=_num(getattr(d, "m_dPrice", 0.0) or 0.0),
                amount=_num(getattr(d, "m_dTradeAmount", 0.0) or 0.0),
                day=str(getattr(d, "m_strTradeDate", "")),
                time=_pad_time(getattr(d, "m_strTradeTime", "")),
            )
            if fee_val is not None:
                deal_row["fees_cny"] = fee_val
            snap["deals"].append(deal_row)
    except Exception as exc:
        statuses["DEAL"] = "FIELD_ERR:" + type(exc).__name__

    try:
        for o in orders[-MAX_ORDERS:]:
            snap["orders"].append(dict(
                sysid=str(getattr(o, "m_strOrderSysID", "")),
                remark=str(getattr(o, "m_strRemark", "")),
                symbol=_sym(o),
                side="BUY" if getattr(o, "m_nOffsetFlag", 0) == 48 else "SELL",
                status=int(getattr(o, "m_nOrderStatus", -1) if getattr(o, "m_nOrderStatus", None) is not None else -1),
                volume=int(getattr(o, "m_nVolumeTotalOriginal", 0) or 0),
                traded=int(getattr(o, "m_nVolumeTraded", 0) or 0),
                price=_num(getattr(o, "m_dLimitPrice", 0.0) or 0.0),
                msg=str(getattr(o, "m_strCancelInfo", ""))[:40],
                time=_pad_time(getattr(o, "m_strInsertTime", "")),
            ))
    except Exception as exc:
        statuses["ORDER"] = "FIELD_ERR:" + type(exc).__name__

    return snap


def format_frame(snap):
    body = json.dumps(snap, ensure_ascii=True, separators=(",", ":"))
    crc = zlib.crc32(body.encode("utf-8")) & 0xFFFFFFFF
    return "%s %08x %s %s" % (FRAME_BEGIN, crc, body, FRAME_END)


def _tick(ContextInfo):
    global _seq
    _seq += 1
    try:
        snap = build_snapshot(ContextInfo, _seq)
        print(format_frame(snap))
    except Exception as exc:
        print("HERMES_POS_ERR", type(exc).__name__, str(exc)[:80])


def init(ContextInfo):
    global ACCOUNT
    if ContextInfo.do_back_test:
        print("HERMES_POS_READONLY requires ordinary model run, not back-test")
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
    tail = ACCOUNT[-4:] if len(ACCOUNT) >= 4 else ""
    print("HERMES_POS_INIT bound=%s tail=%s" % (bool(ACCOUNT), tail))
    _tick(ContextInfo)
    try:
        ContextInfo.schedule_run(_tick, datetime.datetime.now(), -1,
                                 datetime.timedelta(seconds=INTERVAL_SECONDS),
                                 "hermes_pos_readonly")
    except Exception as exc:
        print("HERMES_POS_TIMER_ERR", type(exc).__name__)


def handlebar(ContextInfo):
    pass
