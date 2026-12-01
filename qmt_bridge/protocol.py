"""Shared qmt_bridge_v2 validation. Paths only use validated ASCII identifiers."""
import hashlib
import json
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal

VERSION = "qmt_bridge_v2"
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", re.ASCII)
SYMBOL = re.compile(r"[0-9]{6}\.(SH|SZ)", re.ASCII)
FINAL = {"FILLED", "PARTIAL_CANCELLED", "CANCELLED", "EXPIRED", "REJECTED"}
ACTIVE = {"ACKED", "SUBMITTED", "PARTIAL_FILLED", "UNKNOWN"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def load(raw):
    require(len(raw) <= 4_194_304, "message too large")
    message = json.loads(raw.decode("utf8"), object_pairs_hook=unique,
                         parse_constant=lambda _: require(False, "invalid number"))
    require(isinstance(message, dict), "expected object")
    return message


def dump(message):
    return json.dumps(message, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf8")


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def token(value):
    require(isinstance(value, str) and TOKEN.fullmatch(value), "invalid identifier")
    return value


def integer(value, minimum=0):
    require(type(value) is int and minimum <= value <= 2**63 - 1, "invalid integer")
    return value


def decimal(value, positive=False):
    require(isinstance(value, str) and re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,12})?", value),
            "invalid decimal")
    result = Decimal(value)
    require(not positive or result > 0, "expected positive amount")
    return result


def estimated_order_fee(terms, amount):
    """Estimate per filled child, or reserve a fixed amount pending a broker voucher."""
    if 'pending_fee_reserve_cny' in terms:
        require((terms['environment'], terms['bridge_mode'], terms['account_alias']) ==
                ('prod', 'live', 'first-trial'), 'provisional fee is only for a single live trial')
        require('minimum_fee' not in terms and 'fee_rate' not in terms, 'choose one fee basis')
        reserve = decimal(terms['pending_fee_reserve_cny'], True)
        require(reserve == reserve.quantize(Decimal('.01')), 'reserve must be in cents')
        return reserve
    return max(decimal(terms['minimum_fee']), amount * decimal(terms['fee_rate']))


def clock(value):
    require(isinstance(value, str) and value.endswith("+08:00"), "Shanghai timestamp required")
    return datetime.fromisoformat(value)


def scope(message):
    key = tuple(token(message[k]) for k in ("environment", "bridge_mode", "account_alias"))
    require(key[0] in {"test", "prod"} and key[1] in {"dry_run", "sim", "live"}, "invalid scope")
    require(key[:2] != ("test","live"), "test scope cannot bind live")
    return key


def order(m):
    created, expires = clock(m["created_at"]), clock(m["expire_at"])
    require(created < expires and created.date() == expires.date() == date.fromisoformat(m["trade_date"]),
            "invalid validity window")
    integer(m["position_version"])
    if "signal_at" in m:
        require(clock(m["signal_at"]) <= created,"signal follows authorization")
    token(m["cycle_id"])
    require(isinstance(m["source_order_id"],str) and 0 < len(m["source_order_id"]) <= 1024, "source id missing")
    require(SYMBOL.fullmatch(m["symbol"]), "invalid ETF symbol")
    token(m["reason_code"])
    integer(m["target_shares"],1)
    for k in ("limit_price","ref_price"):
        decimal(m[k],True)
    if m["action_type"] == "OPEN_BUY":
        require((m["side"],m["urgency"],m["sell_ratio"],m["min_sell_price"]) ==
                ("BUY","NORMAL",None,None), "invalid buy fields")
        require(expires-created <= timedelta(seconds=30) and expires.time() <= time(14,55),
                "buy expiration exceeds authorization")
        decimal(m["max_buy_price"],True)
        decimal(m["target_amount_cny"],True)
    else:
        # Sell actions. ``sell_ratio`` is a legacy signal retained for schema
        # compatibility; the authoritative quantity is always ``target_shares``
        # (post-sale target for REDUCE_TO, 0 for CLOSE_ALL). REDUCE_HALF is the
        # legacy dry-run enum (a 50% haircut); REDUCE_TO is the unambiguous
        # auto-bridge enum (sell down TO a target). Both carry explicit shares.
        ratios = {"REDUCE_HALF": "0.5", "REDUCE_TO": "0.5", "CLOSE_ALL": "1.0"}
        require(m["action_type"] in ratios and m["sell_ratio"] == ratios[m["action_type"]]
                and m["side"] == "SELL" and m["max_buy_price"] is None and m["target_amount_cny"] is None,
                "invalid sell fields")
        require(m["urgency"] == "NORMAL" or (m["action_type"] == "CLOSE_ALL" and m["urgency"] == "FORCE_EXIT"),
                "invalid urgency")
        require(expires.time() <= time(14,57), "invalid sell deadline")
        decimal(m["min_sell_price"],True)


def receipt(m):
    integer(m["revision"],1)
    clock(m["reported_at"])
    date.fromisoformat(m["trade_date"])
    fee = decimal(m["fee_cny"])
    require(fee == fee.quantize(Decimal(".01")), "fractional cent fee")
    if m["event_type"] == "FEE_ADJUSTMENT":
        require(0 < integer(m["settled_revision"]) < m["revision"] and m["fee_source"] == "BROKER"
                and bool(m["voucher_id"]), "invalid fee voucher")
        return
    require(m["event_type"] == "ORDER_STATE" and m["fee_source"] in {"BROKER","ESTIMATED"}, "invalid event")
    s = m["status"]
    require(s in ACTIVE | FINAL and m["is_final"] is (s in FINAL), "invalid status")
    require(m["side"] in {"BUY","SELL"} and SYMBOL.fullmatch(m["symbol"]), "invalid instrument")
    requested, filled = integer(m["requested_shares"]), integer(m["filled_shares"])
    amount = decimal(m["filled_amount_cny"])
    children = {token(c["attempt_id"]): c for c in m["children"]}
    require(len(children) == len(m["children"]), "duplicate attempt")
    for c in children.values():
        integer(c["submitted_shares"],1)
        require(c["state"] in ACTIVE | FINAL | {"PENDING_SEND","CANCEL_PENDING"}, "invalid attempt state")
        if s in FINAL:
            require(c["state"] in FINAL, "open attempt at settlement")
    keys = set()
    total_qty, total_amount = 0, Decimal(0)
    per_child = {k:0 for k in children}
    for fill in m["fills"]:
        child = fill["attempt_id"]
        key = (fill["market"],fill["traded_id"])
        require(key not in keys and child in children and bool(key[1]) and key[0] == m["symbol"][-2:],
                "conflicting fill identity")
        keys.add(key)
        qty = integer(fill["shares"],1)
        amt = decimal(fill["amount_cny"],True)
        clock(fill["traded_at"])
        require(abs(qty*decimal(fill["price"],True)-amt) <= Decimal(".005"), "invalid fill amount")
        total_qty += qty
        total_amount += amt
        per_child[child] += qty
    require(all(q <= children[k]["submitted_shares"] for k,q in per_child.items()), "overfilled attempt")
    require(total_qty == filled <= requested and total_amount == amount, "invalid totals")
    if filled:
        require(abs(decimal(m["filled_avg_price"],True)-amount/filled) <= Decimal(".000001"), "invalid average")
    else:
        require(m["filled_avg_price"] is None and fee == 0, "empty fill totals")
    if s in FINAL:
        expected = "FILLED" if filled and filled == requested else "PARTIAL_CANCELLED" if filled else None
        require(s == expected if expected else s in {"CANCELLED","EXPIRED","REJECTED"}, "invalid terminal")


def validate(kind, m, expected_scope):
    require(m.get("schema_version") == VERSION and scope(m) == tuple(expected_scope), "schema/scope mismatch")
    if kind == "heartbeat":
        require(m.get("request_link_state",None if m["bridge_mode"]=="live" else "ACTIVE") in ("ACTIVE","EXIT_ONLY","PAUSED","STOPPED"),"invalid request link state")
        if "buy_enabled_after" in m:
            clock(m["buy_enabled_after"])
        if "external_stop_active" in m:
            require(type(m["external_stop_active"]) is bool, "invalid external stop flag")
        if "state_source" in m:
            token(m["state_source"])
        changes = m.get("link_transitions", [])
        require(isinstance(changes,list) and len(changes)<=32,"invalid link transition window")
        last = 0
        for change in changes:
            require(isinstance(change,dict) and change["mode"] in ("ACTIVE","EXIT_ONLY","PAUSED","STOPPED"),"invalid link transition")
            require(integer(change["id"],1)>last,"unordered link transitions")
            last=change["id"]
            token(change["source"])
            clock(change["at"])
        seq = integer(m["sequence"],1)
        clock(m["reported_at"])
        clock(m["executor_progress_at"])
        for k in ("account_query_ok","qmt_connected","kill_switch_active"):
            require(type(m[k]) is bool, "invalid health flag")
        for code,version in m["position_versions"].items():
            require(SYMBOL.fullmatch(code), "invalid position symbol")
            integer(version)
        if m["account_query_ok"] or m["snapshot_at"] is not None:
            clock(m["snapshot_at"])
            for k in ("cash_available","cash_frozen","total_asset"):
                decimal(m[k])
            for pos in m["positions"]:
                require(SYMBOL.fullmatch(pos["symbol"]) and integer(pos["sellable_shares"]) <=
                        integer(pos["total_shares"]), "invalid position")
                decimal(pos["market_value"])
            require(len({p["symbol"] for p in m["positions"]})==len(m["positions"]),"duplicate position")
        if "reconciliation" in m:
            proof=m["reconciliation"]
            require(proof["window"] in {"PRE_OPEN","POST_CLOSE","RECOVERY"},"invalid window")
            require(clock(proof["as_of"]).date()==date.fromisoformat(proof["trade_date"]),"invalid proof date")
            for k in ("orders_query_ok","trades_query_ok"):
                require(type(proof[k]) is bool,"invalid query status")
            for k in ("orders","trades"):
                require(isinstance(proof[k],list) and all(isinstance(r,dict) for r in proof[k]),"invalid proof rows")
            for parent,rev in proof["receipt_watermarks"].items():
                token(parent)
                integer(rev,1)
        return f"hb_{seq}.json"
    parent = token(m["client_order_id"])
    if kind == "pending":
        order(m)
        return f"{parent}.json"
    if kind == "control":
        require(m["control_type"] == "CANCEL", "invalid control")
        clock(m["created_at"])
        date.fromisoformat(m["trade_date"])
        return token(m["control_id"])+".json"
    require(kind == "receipts", "unknown queue")
    receipt(m)
    return f"{parent}__r{m['revision']}.json"
