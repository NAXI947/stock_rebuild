# -*- coding: utf-8 -*-
"""Hermes shared-memory signal channel v2 - Windows writer (SignalPublisher).

Owned by the relay process. Writes signals into the named segment read by the QMT model.
Write order per slot: payload + length + crc first, slot_seq LAST, then header write_seq.
The writer also refreshes the header heartbeat / link state / fuse every second.
No TCP, no files: pure kernel section memory.
"""

import ctypes
import json
import struct
import threading
import time
from ctypes import wintypes

from .shm_protocol import (
    SEG_NAME, SEG_SIZE, SLOT_COUNT, SLOT_SIZE, HDR_EPOCH, HDR_WRITE_SEQ, HDR_RELAY_HB, HDR_LINK_STATE,
    HDR_MAX_ORDER_CNY, HDR_MAX_DAILY_BUYS, HDR_PROTOCOL, PROTOCOL_VERSION, LINK_CODES,
    SLOT_SEQ, SLOT_PAYLOAD_LEN, SLOT_CRC32, SLOT_PAYLOAD, MAX_PAYLOAD, crc32, pack_u32, slot_offset,
)

PAGE_READWRITE = 0x04
FILE_MAP_ALL_ACCESS = 0x000F0016
ERROR_ALREADY_EXISTS = 183


class _Kernel:
    def __init__(self):
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileMappingW.restype = wintypes.HANDLE
        k.CreateFileMappingW.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                         wintypes.DWORD, wintypes.LPCWSTR]
        k.MapViewOfFile.restype = ctypes.c_void_p
        k.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
        k.UnmapViewOfFile.restype = wintypes.BOOL
        k.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
        k.CloseHandle.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        self.k = k


class SignalPublisher:
    """Creates and owns the segment; one writer per machine (the relay holds a mutex)."""

    def __init__(self, name=SEG_NAME, size=SEG_SIZE, epoch=None):
        self.name = name
        self.size = size
        self._kern = _Kernel()
        k = self._kern.k
        self._epoch = int(epoch if epoch is not None else time.time())
        self._h = k.CreateFileMappingW(None, None, PAGE_READWRITE, 0, size, name)
        if not self._h:
            raise OSError("CreateFileMappingW failed: %d" % ctypes.get_last_error())
        self._view = k.MapViewOfFile(self._h, FILE_MAP_ALL_ACCESS, 0, 0, size)
        if not self._view:
            k.CloseHandle(self._h)
            raise OSError("MapViewOfFile failed: %d" % ctypes.get_last_error())
        ctypes.memset(self._view, 0, size)
        self._write_u32(HDR_PROTOCOL, PROTOCOL_VERSION)
        self._write_u32(HDR_EPOCH, self._epoch)
        self._seq = 0
        self._lock = threading.Lock()

    @property
    def epoch(self):
        return self._epoch

    def _read_u32(self, off):
        return struct.unpack("<I", ctypes.string_at(self._view + off, 4))[0]

    def _write_u32(self, off, v):
        ctypes.memmove(self._view + off, pack_u32(int(v)), 4)

    def _write_bytes(self, off, data):
        ctypes.memmove(self._view + off, data, len(data))

    def close(self):
        k = self._kern.k
        if self._view:
            k.UnmapViewOfFile(self._view)
            self._view = None
        if self._h:
            k.CloseHandle(self._h)
            self._h = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def set_status(self, link_state, max_order_cny, max_daily_buys, now=None):
        """Refresh heartbeat + link state + fuses. Call at least once per second."""
        with self._lock:
            self._write_u32(HDR_LINK_STATE, LINK_CODES[link_state])
            self._write_u32(HDR_MAX_ORDER_CNY, max(0, int(max_order_cny)))
            self._write_u32(HDR_MAX_DAILY_BUYS, max(0, int(max_daily_buys)))
            self._write_u32(HDR_RELAY_HB, int(now if now is not None else time.time()))

    def publish(self, signal):
        payload = json.dumps(signal, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("ascii")
        if len(payload) > MAX_PAYLOAD:
            raise ValueError("signal payload %d > MAX_PAYLOAD %d" % (len(payload), MAX_PAYLOAD))
        with self._lock:
            self._seq += 1
            seq = self._seq
            base = slot_offset(seq % SLOT_COUNT)
            self._write_bytes(base + SLOT_PAYLOAD, payload)
            ctypes.memset(self._view + base + SLOT_PAYLOAD + len(payload), 0,
                          SLOT_SIZE - SLOT_PAYLOAD - len(payload))
            self._write_u32(base + SLOT_PAYLOAD_LEN, len(payload))
            self._write_u32(base + SLOT_CRC32, crc32(payload))
            self._write_u32(base + SLOT_SEQ, seq)
            self._write_u32(HDR_WRITE_SEQ, seq)
        return seq


def struct_unpack_u32_at(view, off):
    return struct.unpack("<I", ctypes.string_at(view + off, 4))[0]
