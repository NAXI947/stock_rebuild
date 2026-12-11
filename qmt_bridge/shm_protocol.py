# -*- coding: utf-8 -*-
"""Hermes shared-memory signal channel v2 - protocol constants (shared by writer and reader).

Segment ``hermes_signal_v2`` = 32-byte header + 64 slots x 1024 bytes.

HEADER (little-endian u32):
    [0:4)   epoch            writer start time (s). Reader re-aligns on change, never replays history.
    [4:8)   write_seq        sequence of the last committed slot.
    [8:12)  relay_heartbeat  unix seconds, refreshed by the Windows relay every second.
    [12:16) link_state       0 STOPPED, 1 ACTIVE, 2 EXIT_ONLY (set by the console via the relay).
    [16:20) max_order_cny    per-order notional fuse in CNY (relay value; the model also keeps a hard ceiling).
    [20:24) max_daily_buys   per-day parent buy count fuse.
    [24:28) protocol         2.
    [28:32) reserved.

SLOT k: [0:4) slot_seq (commit marker, written LAST) [4:8) payload_len [8:12) crc32 [12:1024) payload.

Signals (UTF-8 JSON, <= 1012 bytes):
    {"t":"ORDER","sid":"H<20hex>","cid":"lf-...","sym":"512480.SH","side":"BUY","qty":1000,
     "px":"1.206","exp":1796265631,"acct":"9072","day":"2026-12-07"}
    {"t":"CANCEL","sid":"H<20hex>","cid":"lf-...","exp":...,"acct":"9072","day":"2026-12-07"}
    (optional "sysid":"<broker_order_sysid>" forwarded by pending_relay from HERMES_POS)
``sid`` is passed to passorder as userOrderId and comes back as the order/deal remark.
"""

import struct
import zlib

SEG_NAME = "hermes_signal_v2"
SLOT_COUNT = 64
SLOT_SIZE = 1024
HEADER_SIZE = 32
SEG_SIZE = HEADER_SIZE + SLOT_COUNT * SLOT_SIZE

HDR_EPOCH = 0
HDR_WRITE_SEQ = 4
HDR_RELAY_HB = 8
HDR_LINK_STATE = 12
HDR_MAX_ORDER_CNY = 16
HDR_MAX_DAILY_BUYS = 20
HDR_PROTOCOL = 24
PROTOCOL_VERSION = 2

LINK_STOPPED, LINK_ACTIVE, LINK_EXIT_ONLY = 0, 1, 2
LINK_CODES = {"STOPPED": LINK_STOPPED, "PAUSED": LINK_STOPPED, "ACTIVE": LINK_ACTIVE, "EXIT_ONLY": LINK_EXIT_ONLY}

SLOT_SEQ = 0
SLOT_PAYLOAD_LEN = 4
SLOT_CRC32 = 8
SLOT_PAYLOAD = 12
MAX_PAYLOAD = SLOT_SIZE - SLOT_PAYLOAD  # 1012 bytes


def crc32(data):
    return zlib.crc32(data) & 0xFFFFFFFF


def pack_u32(v):
    return struct.pack("<I", v & 0xFFFFFFFF)


def unpack_u32(b):
    return struct.unpack("<I", b)[0]


def slot_offset(k):
    return HEADER_SIZE + k * SLOT_SIZE


def user_order_id(client_order_id):
    """lf-<20hex> -> H<20hex>: alphanumeric only, 21 chars (broker remark safe)."""
    tail = client_order_id.split("-", 1)[-1]
    if not tail or not all(c in "0123456789abcdef" for c in tail) or len(tail) > 30:
        raise ValueError("unsupported client_order_id for userOrderId")
    return "H" + tail
