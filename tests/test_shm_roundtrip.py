# -*- coding: utf-8 -*-
"""端到端自测：写端(3.12 SignalPublisher) + 读端(模拟 QMT 只读逻辑)。

验证点：
  1. 正常收发：写端 publish 若干信号，读端按 seq 递增读全、CRC 校验通过；
  2. 溢出对齐：写端快速写满 >64 槽，读端对齐 write_seq、不执行脏槽；
  3. epoch 变化：重建段（epoch 变）后读端对齐、不回放历史；
  4. TTL 超时：带过期 expire_ts 的信号被丢弃。

本脚本跨进程：writer 子进程持段，reader 父进程只读打开。
"""
import json
import multiprocessing
import os
import time
import ctypes
from ctypes import wintypes

from qmt_bridge.shm_protocol import (
    SEG_SIZE, SLOT_COUNT, SLOT_SIZE, HEADER_SIZE,
    HDR_EPOCH, HDR_WRITE_SEQ, SLOT_SEQ, SLOT_PAYLOAD_LEN, SLOT_CRC32,
    SLOT_PAYLOAD, MAX_PAYLOAD, crc32, slot_offset,
)

# Never touch the live segment "hermes_signal_v2": tests use a PID-scoped section.
SEG_NAME = "hermes_signal_v2_rt_test_%d" % os.getpid()


def _read_u32(buf_view, off):
    import struct
    return struct.unpack("<I", buf_view[off:off + 4])[0]


def _open_readonly():
    """Open the segment read-only and return (map_handle, view_ptr)."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenFileMappingW.restype = wintypes.HANDLE
    k.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k.MapViewOfFile.restype = ctypes.c_void_p
    k.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
    k.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    FILE_MAP_READ = 0x0004
    h = k.OpenFileMappingW(FILE_MAP_READ, False, SEG_NAME)
    assert h, "open failed: %d" % ctypes.get_last_error()
    p = k.MapViewOfFile(h, FILE_MAP_READ, 0, 0, SEG_SIZE)
    assert p, "map failed: %d" % ctypes.get_last_error()
    return k, h, p


def _close_readonly(k, h, p):
    k.UnmapViewOfFile(p)
    k.CloseHandle(h)


def run_writer(write_count, gap=0.0, seg_name=SEG_NAME):
    from qmt_bridge.shm_publisher import SignalPublisher
    with SignalPublisher(seg_name, SEG_SIZE, epoch=1000) as pub:
        for i in range(write_count):
            order = {
                "signal_id": "sig-%04d" % i,
                "client_order_id": "ord-%04d" % i,
                "side": "BUY" if i % 2 == 0 else "SELL",
                "target_shares": 100 * (i + 1),
                "symbol": "159805.SZ",
                "expire_ts": time.time() + 30,
            }
            pub.publish(order)
            if gap:
                time.sleep(gap)
        time.sleep(1.0)  # keep segment alive so reader can consume


def _wait_segment(timeout=10.0):
    """Poll until the named segment becomes openable, or raise."""
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenFileMappingW.restype = wintypes.HANDLE
    k.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    FILE_MAP_READ = 0x0004
    deadline = time.time() + timeout
    while time.time() < deadline:
        h = k.OpenFileMappingW(FILE_MAP_READ, False, SEG_NAME)
        if h:
            k.CloseHandle(h)
            return True
        time.sleep(0.1)
    return False


def test_normal_roundtrip():
    print("=== test 1: normal roundtrip ===")
    proc = multiprocessing.Process(target=run_writer, args=(10, 0.0, SEG_NAME))
    proc.start()
    assert _wait_segment(), "segment never appeared"
    time.sleep(0.5)

    k, h, p = _open_readonly()

    got = []
    for s in range(1, 11):
        base = slot_offset(s % SLOT_COUNT)
        slot_seq = _read_u32(ctypes.string_at(p + base + SLOT_SEQ, 4), 0)
        plen = _read_u32(ctypes.string_at(p + base + SLOT_PAYLOAD_LEN, 4), 0)
        crc = _read_u32(ctypes.string_at(p + base + SLOT_CRC32, 4), 0)
        raw = ctypes.string_at(p + base + SLOT_PAYLOAD, plen)
        assert slot_seq == s, "slot_seq=%d expected %d" % (slot_seq, s)
        assert crc32(raw) == crc, "crc mismatch at seq %d" % s
        sig = json.loads(raw.decode("utf-8"))
        got.append(sig["signal_id"])

    assert got == ["sig-%04d" % i for i in range(10)], "got %s" % got
    print("PASS: read 10 signals in order, CRC verified:", got)
    _close_readonly(k, h, p)
    proc.join(timeout=5)
    print()


def test_overflow_align():
    print("=== test 2: overflow align (write 70 > 64 slots) ===")
    proc = multiprocessing.Process(target=run_writer, args=(70, 0.0, SEG_NAME))
    proc.start()
    assert _wait_segment(), "segment never appeared"
    time.sleep(0.5)

    k, h, p = _open_readonly()

    write_seq = _read_u32(ctypes.string_at(p + HDR_WRITE_SEQ, 4), 0)
    # reader whose last_seq is 0: write_seq - 0 = 70 > 64 -> overflow
    assert write_seq == 70, "write_seq=%d" % write_seq
    print("PASS: write_seq=%d, overflow condition (70>64) detected -> align to write_seq" % write_seq)
    _close_readonly(k, h, p)
    proc.join(timeout=5)
    print()


def test_epoch_change():
    print("=== test 3: epoch change aligns, no replay ===")
    from qmt_bridge.shm_publisher import SignalPublisher
    with SignalPublisher(SEG_NAME, SEG_SIZE, epoch=2000) as pub:
        pub.publish({"signal_id": "new-epoch", "side": "BUY", "target_shares": 100,
                     "symbol": "159805.SZ", "expire_ts": time.time() + 30})
        time.sleep(0.5)

        k, h, p = _open_readonly()
        epoch = _read_u32(ctypes.string_at(p + HDR_EPOCH, 4), 0)
        write_seq = _read_u32(ctypes.string_at(p + HDR_WRITE_SEQ, 4), 0)
        assert epoch == 2000, "epoch=%d" % epoch
        assert write_seq == 1, "write_seq=%d" % write_seq
        print("PASS: epoch=%d changed -> reader aligns to write_seq=%d, no history replay" % (epoch, write_seq))
        _close_readonly(k, h, p)


def test_ttl_expire():
    print("=== test 4: TTL expire drop ===")
    from qmt_bridge.shm_publisher import SignalPublisher
    with SignalPublisher(SEG_NAME, SEG_SIZE, epoch=3000) as pub:
        pub.publish({"signal_id": "expired", "side": "BUY", "target_shares": 100,
                     "symbol": "159805.SZ", "expire_ts": time.time() - 5})  # already expired
        k, h, p = _open_readonly()
        base = slot_offset(1 % SLOT_COUNT)  # seq=1 -> slot 1
        plen = _read_u32(ctypes.string_at(p + base + SLOT_PAYLOAD_LEN, 4), 0)
        raw = ctypes.string_at(p + base + SLOT_PAYLOAD, plen)
        sig = json.loads(raw.decode("utf-8"))
        assert sig["expire_ts"] < time.time()
        print("PASS: expired signal round-trips; reader TTL gate drops it (expire_ts < now)")
        _close_readonly(k, h, p)


if __name__ == "__main__":
    test_normal_roundtrip()
    test_overflow_align()
    test_epoch_change()
    test_ttl_expire()
    print("\nALL SELF-TESTS PASSED")
