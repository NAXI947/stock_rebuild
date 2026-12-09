# -*- coding: utf-8 -*-
"""Local-only unified desktop console: Hermes 交易链路控制台.

Manages the read-only FormulaOutput -> SFTP position sync worker with:
  - Single-instance Windows mutex guard (prevents duplicate sync workers)
  - Safe python.exe subprocess spawning + log file redirection (no pythonw stdout crash)
  - Single primary toggle button (start/stop sync) + automatic startup
  - System tray integration (closing window hides to tray while keeping sync alive)
  - Channel 2: full-auto trading link (connect / pause new / disconnect) via relay_control
  - Close snapshot once after 15:01 (snapshot/close/<day>.json)
  - 一键对账: server-side opening-check reconciliation and rebuild (tools/live_follow_rebase.py)
"""
import argparse
import ctypes
from ctypes import wintypes
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk
import webbrowser

from .relay_control import CloseSnapshotScheduler, RelayController

BG = "#F3F6F5"
INK = "#172E29"
MUTED = "#465F57"
WHITE = "#FFFFFF"
GREEN = "#10674E"
WARN = "#B25900"
ERROR = "#9D342C"
FONT = "Microsoft YaHei UI"
WORKBENCH_URL = "http://36.134.112.19:34234/"
MUTEX_NAME = "Local\\HermesQmtConsoleSingleInstance"
ERROR_ALREADY_EXISTS = 183
MAX_LOG_BYTES = 1024 * 1024

REPO_ROOT = Path(__file__).resolve().parent.parent
ICON_PATH = Path(__file__).resolve().parent / "assets" / "hermes_console.ico"
APP_ID = "Hermes.QmtConsole"


def _startup_log():
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    return base / "HermesQmtBridge" / "console_error.log"


def _apply_icon(root):
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)   # own taskbar icon
    except Exception:
        pass
    if ICON_PATH.is_file():
        try:
            root.iconbitmap(default=str(ICON_PATH))
        except tk.TclError:
            pass


def default_config_path():
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    return base / "HermesQmtBridge" / "pos-sync" / "config.json"


def _worker_python():
    from .relay_control import worker_python
    return worker_python()


def _acquire_single_instance_mutex(name=MUTEX_NAME):
    """Acquire a named Windows mutex. Returns (handle, already_exists)."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.restype = wintypes.HANDLE
    k.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k.CloseHandle.restype = wintypes.BOOL
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k.CreateMutexW(None, False, name)
    if not handle:
        raise OSError(f"CreateMutexW failed: {ctypes.get_last_error()}")
    already = ctypes.get_last_error() == ERROR_ALREADY_EXISTS
    return handle, already


def _release_single_instance_mutex(handle):
    if handle:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle(handle)


def summarize_status(status_doc, process_alive, *, now=None, stale_seconds=60):
    """Compute display-friendly status fields from status.json + process state."""
    now = now or datetime.now().astimezone()
    if not process_alive:
        state_text = "已停止（未运行同步进程）"
        state_color = MUTED
    elif not status_doc:
        state_text = "启动中（等待读取 QMT 日志）"
        state_color = WARN
    else:
        raw_state = status_doc.get("state")
        if raw_state == "RECONNECTING":
            state_text = f"重连中（连续失败 {status_doc.get('consecutive_failures', 0)} 次）"
            state_color = ERROR
        elif raw_state == "WAITING_QMT":
            state_text = "等待 QMT 采集帧（请确认 QMT 实盘运行只读模型）"
            state_color = WARN
        else:
            snap_at = status_doc.get("snapshot_at")
            age = None
            if snap_at:
                try:
                    age = max(0, int((now - datetime.fromisoformat(snap_at)).total_seconds()))
                except ValueError:
                    age = None
            if age is not None and age > stale_seconds:
                state_text = f"QMT 采集停滞（{age} 秒未更新）"
                state_color = ERROR
            else:
                age_hint = f" · {age}秒前" if age is not None else ""
                state_text = f"实时同步中{age_hint}"
                state_color = GREEN
    return state_text, state_color


class SyncPanel:
    def __init__(self, root, config_path, *, enable_tray=True, auto_start=True):
        self.root = root
        self.config_path = Path(config_path)
        self.cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.status_path = Path(
            self.cfg.get("status_file") or (self.config_path.parent / "status.json")
        )
        self.log_path = self.config_path.parent / "sync.log"
        self.process = None
        self.log_fp = None
        self.refresh_id = None
        self.tray = None
        self.closed = False

        root.title("Hermes 交易链路控制台")
        root.configure(bg=BG)
        root.geometry("620x500")
        root.minsize(500, 400)
        root.resizable(True, True)
        root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        self.relay = RelayController()
        self.close_snap = CloseSnapshotScheduler(self.config_path)
        self.relay.disconnect() if self.relay.configured else None   # every console start begins disconnected

        style = ttk.Style(root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("H.TNotebook", background=BG, borderwidth=0, tabmargins=(0, 4, 0, 0))
        style.configure("H.TNotebook.Tab", font=(FONT, 10, "bold"), padding=(16, 6), background="#E3EAE7",
                        foreground=MUTED, borderwidth=0)
        style.map("H.TNotebook.Tab", background=[("selected", WHITE)], foreground=[("selected", INK)])

        wrap = tk.Frame(root, bg=BG, padx=14, pady=10)
        wrap.pack(fill="both", expand=True)

        header = tk.Frame(wrap, bg=BG)
        header.pack(fill="x")
        tk.Label(header, text="Hermes 交易链路控制台", font=(FONT, 14, "bold"), fg=INK, bg=BG).pack(side="left")
        scope = f"{self.cfg.get('environment', 'prod')} / {self.cfg.get('account_alias', 'hermes-auto')}"
        tk.Label(header, text=scope, font=(FONT, 9), fg=MUTED, bg=BG).pack(side="right")

        strip = tk.Frame(wrap, bg=BG)
        strip.pack(fill="x", pady=(4, 6))
        self.strip_sync = tk.Label(strip, text="● 持仓同步：—", font=(FONT, 9, "bold"), fg=MUTED, bg=BG)
        self.strip_sync.pack(side="left", padx=(0, 16))
        self.strip_link = tk.Label(strip, text="● 交易链路：—", font=(FONT, 9, "bold"), fg=MUTED, bg=BG)
        self.strip_link.pack(side="left", padx=(0, 16))
        self.strip_server = tk.Label(strip, text="● 服务器：—", font=(FONT, 9, "bold"), fg=MUTED, bg=BG)
        self.strip_server.pack(side="left")

        self.tabs = ttk.Notebook(wrap, style="H.TNotebook")
        self.tabs.pack(fill="both", expand=True)
        t1 = tk.Frame(self.tabs, bg=WHITE, padx=14, pady=12)
        t2 = tk.Frame(self.tabs, bg=WHITE, padx=14, pady=12)
        self.tabs.add(t1, text="① 持仓同步")
        self.tabs.add(t2, text="② 全自动交易")
        self.wrapped = []

        # Tab 1: read-only position sync + holdings
        self.state_lbl = tk.Label(t1, text="未启动", font=(FONT, 13, "bold"), fg=MUTED, bg=WHITE, anchor="w", justify="left")
        self.state_lbl.pack(fill="x")
        self.meta_lbl = tk.Label(t1, text="—", font=(FONT, 9), fg=MUTED, bg=WHITE, justify="left", anchor="w")
        self.meta_lbl.pack(fill="x", pady=(2, 0))
        self.err_lbl = tk.Label(t1, text="", font=(FONT, 9, "bold"), fg=ERROR, bg=WHITE, justify="left", anchor="w")
        self.err_lbl.pack(fill="x")
        self.wrapped += [self.state_lbl, self.meta_lbl, self.err_lbl]
        btns = tk.Frame(t1, bg=WHITE)
        btns.pack(fill="x", pady=(8, 8))
        self.toggle_btn = tk.Button(btns, text="开启持仓同步", command=self.toggle_sync, bg=GREEN, fg=WHITE,
                                    font=(FONT, 9, "bold"), relief="flat", padx=14, pady=5, cursor="hand2")
        self.toggle_btn.pack(side="left", padx=(0, 8))
        tk.Button(btns, text="打开线上工作台", command=lambda: webbrowser.open(WORKBENCH_URL), bg=WHITE, fg=INK,
                  font=(FONT, 9), relief="solid", bd=1, padx=10, pady=4, cursor="hand2").pack(side="left")
        self.asset_lbl = tk.Label(t1, text="等待同步快照…", font=(FONT, 9), fg=INK, bg=WHITE, justify="left", anchor="w")
        self.asset_lbl.pack(fill="x", pady=(0, 4))
        self.wrapped.append(self.asset_lbl)
        box = tk.Frame(t1, bg=WHITE)
        box.pack(fill="both", expand=True)
        self.pos_text = tk.Text(box, height=4, font=("Consolas", 9), bg="#F6F9F8", fg=INK, relief="flat", bd=0,
                                wrap="none", padx=6, pady=4)
        sb = ttk.Scrollbar(box, orient="vertical", command=self.pos_text.yview)
        self.pos_text.configure(yscrollcommand=sb.set, state="disabled")
        sb.pack(side="right", fill="y")
        self.pos_text.pack(side="left", fill="both", expand=True)

        # Tab 2: full-auto trading link
        self.banner = tk.Label(t2, text="—", font=(FONT, 12, "bold"), fg=INK, bg="#EEF1F0", anchor="w",
                               justify="left", padx=12, pady=10)
        self.banner.pack(fill="x")
        self.link_lbl = tk.Label(t2, text="—", font=(FONT, 10, "bold"), fg=INK, bg=WHITE, anchor="w", justify="left")
        self.link_lbl.pack(fill="x", pady=(8, 0))
        self.link_meta = tk.Label(t2, text="", font=(FONT, 10), fg=INK, bg=WHITE, justify="left", anchor="w")
        self.link_meta.pack(fill="x", pady=(2, 0))
        self.wrapped += [self.banner, self.link_lbl, self.link_meta]
        lb = tk.Frame(t2, bg=WHITE)
        lb.pack(fill="x", pady=(10, 8))
        tk.Button(lb, text="连接", command=self.link_connect, bg=GREEN, fg=WHITE, font=(FONT, 10, "bold"),
                  relief="flat", padx=18, pady=6, cursor="hand2").pack(side="left", padx=(0, 8))
        tk.Button(lb, text="暂停新开", command=self.link_pause, bg="#FFF4E5", fg=WARN, font=(FONT, 10, "bold"),
                  relief="flat", padx=14, pady=6, cursor="hand2").pack(side="left", padx=(0, 8))
        tk.Button(lb, text="断开", command=self.link_disconnect, bg="#F2DEDA", fg=ERROR, font=(FONT, 10, "bold"),
                  relief="flat", padx=14, pady=6, cursor="hand2").pack(side="left")
        self.rebase_btn = tk.Button(lb, text="一键对账", command=self.reconcile, bg=WHITE, fg=INK,
                                    font=(FONT, 10, "bold"), relief="solid", bd=1, padx=14, pady=5, cursor="hand2")
        self.rebase_btn.pack(side="left", padx=(16, 0))
        self.rebase_busy = False
        hint = tk.Label(t2, font=(FONT, 9), fg=INK, bg=WHITE, justify="left", anchor="w", text=(
            "连接：服务器策略信号自动在 QMT 实盘下单\n"
            "暂停新开：只执行卖出和撤单，不再买入\n"
            "断开：服务器撤掉在途委托，链路停止下单"))
        hint.pack(fill="x", side="bottom")
        self.wrapped.append(hint)

        # Bottom bar
        bar = tk.Frame(wrap, bg=BG)
        bar.pack(fill="x", pady=(8, 0))
        tk.Button(bar, text="环境自检", command=self.self_check, bg=WHITE, fg=INK, font=(FONT, 9), relief="solid",
                  bd=1, padx=10, pady=3, cursor="hand2").pack(side="left")
        tk.Button(bar, text="下单日志", command=self.open_logs, bg=WHITE, fg=INK, font=(FONT, 9), relief="solid",
                  bd=1, padx=10, pady=3, cursor="hand2").pack(side="left", padx=(8, 0))
        tk.Button(bar, text="退出控制台", command=self.quit_panel, bg="#F2DEDA", fg=ERROR, font=(FONT, 9, "bold"),
                  relief="flat", padx=10, pady=4, cursor="hand2").pack(side="right")
        tk.Label(bar, text="关闭窗口会最小化到托盘", font=(FONT, 8), fg=MUTED, bg=BG).pack(side="right", padx=8)
        root.bind("<Configure>", self._rewrap)

        if enable_tray:
            try:
                from .tray import TrayIcon
                self.tray = TrayIcon(root, self.restore_from_tray, self.quit_panel)
            except Exception:
                self.tray = None

        if auto_start:
            self.start_sync()
        else:
            self.refresh()

    def _alive(self):
        return self.process is not None and self.process.poll() is None

    def _close_log(self):
        if self.log_fp is not None:
            try:
                self.log_fp.close()
            except OSError:
                pass
            self.log_fp = None

    def start_sync(self):
        if self._alive():
            return
        self._close_log()
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        mode = "ab"
        if self.log_path.is_file() and self.log_path.stat().st_size > MAX_LOG_BYTES:
            mode = "wb"
        self.log_fp = open(self.log_path, mode)
        from .relay_control import worker_command
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.process = subprocess.Popen(
            worker_command("pos-sync", "--config", self.config_path, "--status-file", self.status_path,
                           log=self.log_path),
            cwd=str(REPO_ROOT),
            stdout=self.log_fp,
            stderr=subprocess.STDOUT,
            creationflags=flags,
        )
        self.refresh()

    def stop_sync(self):
        if self._alive():
            self.process.terminate()
            try:
                self.process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self.process = None
        self._close_log()
        self.refresh()

    def _rewrap(self, event=None):
        width = max(300, self.root.winfo_width() - 70)
        for label in self.wrapped:
            label.configure(wraplength=width)

    def open_logs(self):
        path = self.relay.log_dir()
        path.mkdir(parents=True, exist_ok=True)
        today = path / ("order_chain_%s.log" % datetime.now().strftime("%Y%m%d"))
        os.startfile(str(today if today.is_file() else path))

    # ---------- 一键对账 ----------
    REBASE_TITLES = {
        "PASS": ("✔ 对账通过", "持仓与「收盘快照 + 本链路成交」逐只一致，可以恢复买入。"),
        "ALREADY_OK": ("✔ 对账通过", "今日开盘核对本来就是通过状态，无需处理。"),
        "APPLIED": ("✔ 已恢复买入", "服务器已重建今日基准，下一秒恢复买入。"),
        "FORCED": ("▲ 已强制恢复买入", "服务器已重建今日基准，账本持股未改，差异已记入审计。"),
        "DIFF": ("▲ 有差异", "有本链路成交解释不了的持仓变化，通常是人工买卖。确认后可强制恢复买入。"),
        "SHORTFALL": ("▲ 份额短缺", "账户持股少于本链路持有，可能有人工卖出或回报缺失。可强制恢复买入，事后请核查。"),
        "NO_REFERENCE": ("▲ 没有收盘快照", "服务器没有可用的收盘快照作参照。可强制恢复买入。"),
        "INFLIGHT": ("✘ 仍有在途委托", "已等待 60 秒，在途委托仍未终结，请稍后再点「一键对账」。"),
        "BLOCKED": ("✘ 暂不能对账", "快照过期、QMT 离线或账户尾号不符时不能恢复，处理后再点「一键对账」。"),
        "REJECTED": ("✘ 请求被拒绝", "服务器拒绝了这次请求。"),
    }
    FORCEABLE = ("DIFF", "SHORTFALL", "NO_REFERENCE")

    def reconcile(self):
        if not self.relay.configured:
            messagebox.showwarning("一键对账", "缺少 %LOCALAPPDATA%\\HermesQmtBridge\\relay\\config.json")
            return
        self._run_rebase("check")

    def _run_rebase(self, mode, force=False):
        if self.rebase_busy:
            return
        self.rebase_busy = True
        box = {"progress": "对账中…" if mode == "check" else "恢复中…"}
        self.rebase_btn.configure(state="disabled", text=box["progress"])

        def work():
            try:
                box["res"] = self.relay.rebase(mode=mode, force=force, note="console",
                                               progress=lambda text: box.__setitem__("progress", text))
            except Exception as exc:
                box["err"] = "%s: %s" % (type(exc).__name__, exc)

        worker = threading.Thread(target=work, daemon=True)
        worker.start()

        def poll():
            if worker.is_alive():
                self.rebase_btn.configure(text=box["progress"])
                self.root.after(200, poll)
                return
            self.rebase_busy = False
            self.rebase_btn.configure(state="normal", text="一键对账")
            self._show_rebase(box)

        self.root.after(200, poll)

    def _show_rebase(self, box):
        if "err" in box:
            messagebox.showerror("一键对账", "对账请求失败：\n" + box["err"])
            return
        res = box["res"]
        verdict = res.get("verdict")
        title, hint = self.REBASE_TITLES.get(verdict, ("对账结果：%s" % verdict, ""))
        win = tk.Toplevel(self.root)
        win.title("一键对账")
        win.configure(bg=WHITE)
        win.geometry("920x500")
        win.minsize(640, 360)
        win.transient(self.root)
        tone = GREEN if title.startswith("✔") else (WARN if title.startswith("▲") else ERROR)
        tk.Label(win, text=title, font=(FONT, 13, "bold"), fg=tone, bg=WHITE, anchor="w").pack(fill="x", padx=14,
                                                                                               pady=(12, 0))
        tk.Label(win, text=hint, font=(FONT, 9), fg=INK, bg=WHITE, anchor="w", justify="left",
                 wraplength=860).pack(fill="x", padx=14)
        bar = tk.Frame(win, bg=WHITE)
        bar.pack(side="bottom", fill="x", padx=14, pady=(0, 12))   # packed first so buttons always stay visible
        frame = tk.Frame(win, bg=WHITE)
        frame.pack(fill="both", expand=True, padx=14, pady=8)
        body = tk.Text(frame, font=("Consolas", 9), bg="#F6F9F8", fg=INK, relief="flat", wrap="none", padx=8, pady=6)
        xs = ttk.Scrollbar(frame, orient="horizontal", command=body.xview)
        body.configure(xscrollcommand=xs.set)
        body.insert("1.0", "\n".join(res.get("lines") or []))
        body.configure(state="disabled")
        xs.pack(side="bottom", fill="x")
        body.pack(fill="both", expand=True)

        def restore():
            if messagebox.askyesno("恢复买入", "服务器将重新核对一次，通过后重建今日基准，"
                                   "本金 %s 元，并恢复自动买入。继续？" % res.get("capital"), parent=win):
                win.destroy()
                self._run_rebase("apply")

        def force():
            diffs = ["  %s 期望 %s 股，实际 %s 股" % (r["symbol"], r["expected"], r["actual"])
                     for r in res.get("rows") or [] if not r.get("match")]
            short = ["  %s 本链路持有 %s 股，账户只有 %s 股" % (s["symbol"], s["owned"], s["actual"])
                     for s in res.get("shortfalls") or []]
            text = "\n".join((["持仓差异："] + diffs if diffs else []) + (["份额短缺："] + short if short else [])
                             + (["没有收盘快照作参照"] if verdict == "NO_REFERENCE" else []))
            if not messagebox.askyesno("强制恢复买入（1/2）", "%s\n\n强制后开盘核对视为通过，按最新快照计算本金 %s 元，"
                                       "账本持股不改，差异记入审计。继续？" % (text, res.get("capital")), parent=win):
                return
            if not messagebox.askyesno("强制恢复买入（2/2）", "最后确认：上述差异已知晓，立即恢复自动买入？",
                                       icon="warning", parent=win):
                return
            win.destroy()
            self._run_rebase("apply", force=True)

        if verdict == "PASS":
            tk.Button(bar, text="确认无误，恢复买入", command=restore, bg=GREEN, fg=WHITE,
                      font=(FONT, 10, "bold"), relief="flat", padx=14, pady=5, cursor="hand2").pack(side="left")
        elif verdict in self.FORCEABLE:
            tk.Button(bar, text="强制恢复买入", command=force, bg="#FFF4E5", fg=WARN,
                      font=(FONT, 10, "bold"), relief="flat", padx=14, pady=5, cursor="hand2").pack(side="left")
        tk.Button(bar, text="关闭", command=win.destroy, bg=WHITE, fg=INK, font=(FONT, 9), relief="solid", bd=1,
                  padx=12, pady=4, cursor="hand2").pack(side="right")

    def self_check(self):
        from .self_check import report_text, run
        rows = run()
        (messagebox.showinfo if all(r[0] is not False for r in rows) else messagebox.showwarning)(
            "Hermes 环境自检", report_text(rows))

    def link_connect(self):
        if not self.relay.configured:
            messagebox.showwarning("交易链路", "缺少 %LOCALAPPDATA%\\HermesQmtBridge\\relay\\config.json")
            return
        if not self._alive():
            self.start_sync()
        if messagebox.askyesno("连接交易链路", "连接后服务器策略信号将自动在 QMT 实盘下单。确认连接？"):
            self.relay.connect()
        self.refresh()

    def link_pause(self):
        if self.relay.configured:
            self.relay.pause_new()
        self.refresh()

    def link_disconnect(self):
        if self.relay.configured:
            self.relay.disconnect()
        self.refresh()

    def toggle_sync(self):
        if self._alive():
            self.stop_sync()
        else:
            self.start_sync()

    def hide_to_tray(self):
        if self.tray is not None:
            self.root.withdraw()
        else:
            self.quit_panel()

    def restore_from_tray(self):
        if not self.closed:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()

    def quit_panel(self):
        if self.closed:
            return
        if self.relay.configured and self.relay.alive() and not self.relay.can_exit():
            messagebox.showwarning("退出控制台", "请先点「断开」，并等待在途委托全部结束后再退出。")
            return
        if self._alive():
            if not messagebox.askyesno("退出控制台", "退出将停止本机持仓同步和交易链路进程，是否确认退出？"):
                return
            self.stop_sync()
        self.relay.stop()
        self.closed = True
        if self.refresh_id:
            try:
                self.root.after_cancel(self.refresh_id)
            except tk.TclError:
                pass
            self.refresh_id = None
        if self.tray is not None:
            try:
                self.tray.close()
            except Exception:
                pass
            self.tray = None
        self._close_log()
        self.root.destroy()

    def refresh(self):
        if self.closed:
            return
        doc = None
        if self.status_path.is_file():
            try:
                doc = json.loads(self.status_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                doc = None
        alive = self._alive()
        if not alive and self.process is not None:
            self.process = None
            self._close_log()
        state_text, color = summarize_status(doc, alive)
        self.state_lbl.configure(text=state_text, fg=color)
        self.strip_sync.configure(text="● 持仓同步：" + state_text, fg=color)
        if alive:
            self.toggle_btn.configure(text="停止持仓同步", bg="#DCE8E3", fg=INK)
        else:
            self.toggle_btn.configure(text="开启持仓同步", bg=GREEN, fg=WHITE)

        if doc:
            self.meta_lbl.configure(
                text=f"目标：{self.cfg.get('sftp_host')} -> {self.cfg.get('remote_path')}\n"
                     f"最新序号 seq={doc.get('sequence', '—')} | 快照时间={doc.get('snapshot_at', '—')} | 上次成功上传={doc.get('last_ok_at', '—')}"
            )
            self.err_lbl.configure(text=f"异常：{doc['last_error']}" if doc.get("last_error") else "")
            self.asset_lbl.configure(
                text=f"总资产：{doc.get('total_asset', '—')} 元  |  策略可用基数：{doc.get('strategy_asset_base', '—')} 元  |  "
                     f"剔除非策略市值：{doc.get('non_strategy_market_value', '0')} 元  |  可用资金：{doc.get('cash_available', '—')} 元"
            )
            lines = ["[策略 ETF 持仓]"]
            for p in doc.get("strategy_positions", []):
                lines.append(
                    f"  {p['symbol']}  总={p['total_shares']}  可卖={p['sellable_shares']}  "
                    f"市值={p['market_value']}  成本={p.get('unit_cost', '-')}"
                )
            if not doc.get("strategy_positions"):
                lines.append("  (无)")
            lines.append("")
            lines.append("[非策略持仓（仅只读展示，不参与策略与基数）]")
            for p in doc.get("non_strategy_positions", []):
                lines.append(
                    f"  {p['symbol']}  总={p['total_shares']}  可卖={p['sellable_shares']}  "
                    f"市值={p['market_value']}  成本={p.get('unit_cost', '-')}"
                )
            if not doc.get("non_strategy_positions"):
                lines.append("  (无)")
            self.pos_text.configure(state="normal")
            self.pos_text.delete("1.0", "end")
            self.pos_text.insert("1.0", "\n".join(lines))
            self.pos_text.configure(state="disabled")
        else:
            self.meta_lbl.configure(text=f"目标：{self.cfg.get('sftp_host')} -> {self.cfg.get('remote_path')}")
            self.err_lbl.configure(text="")

        try:
            text, tone, lines = self.relay.summary()
        except Exception as exc:   # never let the status view kill the console
            text, tone, lines = "状态读取失败", "error", [str(exc)[:120]]
        link_color = {"ok": GREEN, "warn": WARN, "error": ERROR}.get(tone, MUTED)
        self.link_lbl.configure(text=text, fg=link_color)
        self.strip_link.configure(text="● 交易链路：" + text.split("（")[0].split(" · ")[0], fg=link_color)
        try:
            btext, btone = self.relay.banner()
            stext, stone = self.relay.server_short()
        except Exception as exc:
            btext, btone, stext, stone = "状态读取失败：" + str(exc)[:80], "error", "—", "muted"
        palette = {"ok": ("#E1F3EA", GREEN), "warn": ("#FFF1DC", WARN), "error": ("#FBE2DE", ERROR),
                   "muted": ("#EEF1F0", INK)}
        bg, fg = palette.get(btone, palette["muted"])
        self.banner.configure(text=btext, bg=bg, fg=fg)
        self.strip_server.configure(text="● 服务器：" + stext, fg=palette.get(stone, palette["muted"])[1])
        if btone == "error" and self.relay.link_state() != "STOPPED":
            self.strip_link.configure(fg=ERROR)
        self.link_meta.configure(text="\n".join(lines))
        try:
            self.close_snap.tick()
        except Exception:
            pass

        self.refresh_id = self.root.after(1000, self.refresh)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", type=Path, default=default_config_path())
    args = ap.parse_args()

    mutex, already = _acquire_single_instance_mutex()
    if already:
        _release_single_instance_mutex(mutex)
        tmp = tk.Tk()
        tmp.withdraw()
        messagebox.showinfo("Hermes 交易链路控制台", "控制台已在运行中，请在任务栏或右下角系统托盘查看。")
        tmp.destroy()
        return

    try:
        if not args.config.is_file():
            tmp = tk.Tk()
            tmp.withdraw()
            messagebox.showerror("配置缺失", f"未找到持仓同步配置文件：\n{args.config}")
            tmp.destroy()
            return
        root = tk.Tk()
        _apply_icon(root)
        SyncPanel(root, args.config)
        root.mainloop()
    except Exception:
        # pythonw has no console: record the traceback and show it instead of vanishing silently
        import traceback
        detail = traceback.format_exc()
        log = _startup_log()
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "a", encoding="utf-8") as fp:
                fp.write(f"\n[{datetime.now().isoformat(timespec='seconds')}]\n{detail}")
        except OSError:
            pass
        try:
            tmp = tk.Tk()
            tmp.withdraw()
            messagebox.showerror("Hermes 交易链路控制台 启动失败", f"{detail[-900:]}\n\n完整记录：{log}")
            tmp.destroy()
        except Exception:
            pass
        raise
    finally:
        _release_single_instance_mutex(mutex)


if __name__ == "__main__":
    main()
