# -*- coding: utf-8 -*-
"""Environment self-check for a new PC: configs, QMT log, SFTP + host key, clock, shared memory, models."""
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

SH = timezone(timedelta(hours=8))
BASE = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "HermesQmtBridge"


def _load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def run():
    """-> list of (ok: True/False/None for warning, item, detail)"""
    out = []
    pos_path, relay_path = BASE / "pos-sync" / "config.json", BASE / "relay" / "config.json"
    pos = relay = None
    for name, path in (("持仓同步配置", pos_path), ("交易链路配置", relay_path)):
        try:
            doc = _load(path)
            out.append((True, name, str(path)))
            if name == "持仓同步配置":
                pos = doc
            else:
                relay = doc
        except (OSError, ValueError) as exc:
            out.append((False, name, f"{path}：{exc}"))
    cfg = relay or pos or {}
    log_dir = Path(cfg.get("qmt_log_dir") or (pos or {}).get("qmt_log_dir") or r"D:\XTQMT\userdata\log")
    today = log_dir / f"XtClient_FormulaOutput_{datetime.now(SH):%Y%m%d}.log"
    if not log_dir.is_dir():
        out.append((False, "QMT 日志目录", f"{log_dir} 不存在（检查 QMT 安装路径）"))
    elif not today.is_file():
        out.append((None, "QMT 日志目录", f"{log_dir} 存在；今日日志尚未生成（QMT 运行模型后出现）"))
    else:
        text = today.read_bytes()[-400_000:].decode("gb18030", errors="replace")
        out.append((True, "QMT 日志目录", str(today)))
        for label, marks in (("QMT 下单模型", ("HSHM ALIVE", "HSHM INIT")),
                             ("QMT 只读持仓模型", ("HERMES_POS_SNAP_BEGIN",))):
            found = any(m in text for m in marks)
            ver = ""
            if label == "QMT 下单模型" and "ver=" in text:
                ver = text[text.rfind("ver=") + 4:].split()[0]
            out.append((True if found else None, label, ("已在运行 " + ver) if found else "今日日志中未见输出（请在 QMT 模型交易中运行）"))
    key, hosts = cfg.get("sftp_key"), cfg.get("known_hosts")
    for label, p in (("SFTP 私钥", key), ("服务器主机指纹 known_hosts", hosts)):
        out.append((bool(p) and Path(p).is_file(), label, str(p)))
    if cfg.get("sftp_host") and key and hosts and Path(key).is_file() and Path(hosts).is_file():
        try:
            from .transport import SftpFiles
            t0 = time.time()
            files = SftpFiles(cfg["sftp_host"], int(cfg.get("sftp_port", 22)), cfg["sftp_user"], key, hosts,
                              cfg.get("sftp_root", "/"))
            try:
                files.list("pending")
                stat = files.sftp.stat("heartbeat")
                out.append((True, "SFTP 连接", f"{cfg['sftp_user']}@{cfg['sftp_host']}，{time.time() - t0:.1f} 秒"))
                # clock skew: write nothing; compare with the server directory mtime is unreliable, use snapshot file
                try:
                    st = files.sftp.stat("snapshot/latest_snapshot.json")
                    out.append((True, "服务器快照文件", datetime.fromtimestamp(st.st_mtime, SH).isoformat(timespec="seconds")))
                except OSError:
                    out.append((None, "服务器快照文件", "尚未上传（开启持仓同步后出现）"))
            finally:
                files.close()
        except Exception as exc:
            out.append((False, "SFTP 连接", f"{type(exc).__name__}: {str(exc)[:160]}"))
    try:
        from .shm_publisher import SignalPublisher
        from .shm_protocol import SEG_NAME
        import ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k.OpenFileMappingW(0x0004, False, SEG_NAME)
        if h:
            k.CloseHandle(h)
            out.append((True, "共享内存", f"{SEG_NAME} 已由交易链路创建"))
        else:
            pub = SignalPublisher(name=SEG_NAME + "_selfcheck")
            pub.close()
            out.append((True, "共享内存", "可创建（交易链路启动后建立 " + SEG_NAME + "）"))
    except Exception as exc:
        out.append((False, "共享内存", f"{type(exc).__name__}: {exc}"))
    tail = cfg.get("account_tail")
    out.append((bool(tail), "账户尾号", tail or "未配置"))
    return out


def report_text(rows):
    sign = {True: "✔", False: "✘", None: "！"}
    lines = [f"{sign[ok]} {item}：{detail}" for ok, item, detail in rows]
    bad = sum(1 for r in rows if r[0] is False)
    lines.append("")
    lines.append("结论：" + ("全部通过" if bad == 0 else f"{bad} 项未通过，请按提示处理"))
    return "\n".join(lines)


def show():
    import tkinter as tk
    from tkinter import messagebox
    rows = run()
    root = tk.Tk()
    root.withdraw()
    (messagebox.showinfo if all(r[0] is not False for r in rows) else messagebox.showwarning)(
        "Hermes 环境自检", report_text(rows))
    root.destroy()
    return 0 if all(r[0] is not False for r in rows) else 1


if __name__ == "__main__":
    print(report_text(run()))
