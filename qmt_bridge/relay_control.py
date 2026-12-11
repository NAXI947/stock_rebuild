# -*- coding: utf-8 -*-
"""Console-side control of the trading link (channel 2): relay process, link state, close snapshot.

The console is the only place where live trading is switched on or off:
  连接      -> link ACTIVE    (server may send buys and sells)
  暂停新开  -> link EXIT_ONLY (sells and cancels only)
  断开      -> link STOPPED   (server cancels open orders; the relay keeps forwarding cancels)
The relay keeps running while STOPPED so that cancels and receipts still flow; it is stopped
only when the console exits and no order is open.
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

SH = timezone(timedelta(hours=8))
REPO_ROOT = Path(__file__).resolve().parent.parent
LINK_STATES = ("ACTIVE", "EXIT_ONLY", "STOPPED")
REASONS = {
    "NO_STRATEGY_TARGETS": "暂无策略目标（等待模拟账户发布，通常在盘前重算或开盘首笔行情后出现）",
    "TRIGGER_BOUNDARY:dry_run": "服务器处于空跑模式",
    "STALE_SNAPSHOT": "持仓快照过期（检查通道①持仓同步和 QMT 只读持仓模型）",
    "NO_SNAPSHOT": "服务器没有持仓快照",
    "ZERO_ASSET_SNAPSHOT": "持仓快照资产为 0（QMT 账户未就绪）",
    "SNAPSHOT_STATUS": "QMT 资金或持仓查询失败",
    "ACCOUNT_TAIL_MISMATCH": "账户尾号不符",
    "SERVER_KILL": "服务器刹车已启用",
    "NO_CAPITAL": "实盘策略本金为 0",
    "LINK:STALE_HEARTBEAT": "服务器未收到本机心跳",
    "LINK:NO_HEARTBEAT": "服务器未收到本机心跳",
    "LINK:STOPPED": "链路已断开",
    "LINK:QMT_OR_KILL": "QMT 未连接或本机刹车",
}


def reason_text(code):
    if code in REASONS:
        return REASONS[code]
    if code.startswith("LINK:MULTIPLE_PCS"):
        return "两台电脑同时连接（请只保留一台）"
    if code.startswith("OPENING_CHECK"):
        return "开盘核对未通过：资产或持仓与收盘快照不一致（" + code.split(":", 1)[-1] + "）"
    if code.startswith("LINK:"):
        return "链路状态：" + code[5:]
    if ": " in code:
        sym, why = code.split(": ", 1)
        per_sym = {
            "MANUAL_INTERVENTION": f"{sym} 已手动撤单，今日暂停自动跟单（可用「一键对账」解除）",
            "WAIT_UNFREEZE": f"{sym} 等待撤单份额解冻后再重报",
            "SIM_WAIT_EXIT": f"{sym} 模拟盘待成交（WAIT_EXIT），等待模拟成交后再清仓",
            "WAIT_T1": f"{sym} T+1 或可卖份额不足",
            "FORCE_EXIT_ATTEMPTS": f"{sym} 清仓重试已达上限，请人工核查",
            "NORMAL_SELL_DONE_TODAY": f"{sym} 今日减仓已尝试",
        }
        if why in per_sym:
            return per_sym[why]
    return code


def default_relay_config():
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    return base / "HermesQmtBridge" / "relay" / "config.json"


FROZEN = bool(getattr(sys, "frozen", False))


def worker_command(kind, *args, log=None):
    """Command line for a background worker: the packaged exe in --worker mode, or python in the repo."""
    if FROZEN:
        cmd = [sys.executable, "--worker", kind]
        if log:
            cmd += ["--log", str(log)]
        return cmd + [str(a) for a in args]
    if kind == "relay":
        return [worker_python(), "-B", "-m", "qmt_bridge.pending_relay"] + [str(a) for a in args]
    if kind == "pos-sync":
        return [worker_python(), "-B", str(REPO_ROOT / "tools" / "qmt_pos_sftp_sync.py")] + [str(a) for a in args]
    raise ValueError("unknown worker")


def worker_python():
    """python.exe (never pythonw.exe) for child workers: repo venv, parent venv, or next to the console."""
    for candidate in (REPO_ROOT / ".venv" / "Scripts" / "python.exe",
                      REPO_ROOT.parent / ".venv" / "Scripts" / "python.exe",
                      Path(sys.executable).with_name("python.exe")):
        if candidate.is_file():
            return str(candidate)
    return sys.executable


class RelayController:
    def __init__(self, config_path=None, *, popen=subprocess.Popen, now_fn=None):
        self.config_path = Path(config_path or default_relay_config())
        self.cfg = json.loads(self.config_path.read_text(encoding="utf-8")) if self.config_path.is_file() else None
        self.popen = popen
        self.process = None
        self.log_fp = None
        self.now_fn = now_fn or (lambda: datetime.now(SH))

    @property
    def configured(self):
        return self.cfg is not None

    def _path(self, key, default_name):
        return Path(self.cfg.get(key) or (self.config_path.parent / default_name))

    def link_state(self):
        try:
            state = json.loads(self._path("link_file", "link_state.json").read_text(encoding="utf-8")).get("state")
            return state if state in LINK_STATES else "STOPPED"
        except (OSError, ValueError):
            return "STOPPED"

    def set_link(self, state, source="console"):
        if state not in LINK_STATES:
            raise ValueError("invalid link state")
        path = self._path("link_file", "link_state.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(path) + ".tmp")
        tmp.write_text(json.dumps(dict(state=state, at=self.now_fn().isoformat(), source=source)), encoding="utf-8")
        os.replace(tmp, path)

    def alive(self):
        return self.process is not None and self.process.poll() is None

    def start(self):
        if self.alive() or not self.configured:
            return
        log_path = self.config_path.parent / "relay.log"
        mode = "wb" if log_path.is_file() and log_path.stat().st_size > 2 * 1024 * 1024 else "ab"
        self.log_fp = open(log_path, mode)
        self.process = self.popen(
            worker_command("relay", "--config", self.config_path, log=log_path),
            cwd=str(REPO_ROOT), stdout=self.log_fp, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def stop(self):
        if self.alive():
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self.process = None
        if self.log_fp:
            self.log_fp.close()
            self.log_fp = None

    def connect(self):
        self.start()
        self.set_link("ACTIVE")

    def pause_new(self):
        self.start()
        self.set_link("EXIT_ONLY")

    def disconnect(self):
        self.set_link("STOPPED")   # the relay stays up to forward the server's cancels

    def status(self):
        if not self.configured:
            return None
        try:
            return json.loads(self._path("status_file", "status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def banner(self):
        """One prominent line for the console: (text, tone) where tone is ok / warn / error / muted."""
        if not self.configured:
            return "✘ 交易链路未配置（缺少 relay\\config.json）", "error"
        link = self.link_state()
        if link == "STOPPED":
            return "■ 已断开 · 不会自动下单", "muted"
        if not self.alive():
            return "✘ 交易链路程序未运行 · 请点「连接」", "error"
        doc = self.status()
        if not doc:
            return "… 正在启动交易链路", "warn"
        if doc.get("sftp") != "OK":
            return "✘ 连不上执行服务器 · " + str(doc.get("last_error") or "")[:60], "error"
        models = doc.get("models") or []
        if len(models) > 1:
            return "✘ QMT 同时运行了 %d 个下单模型 · 已停止下单，只保留 ACTION" % len(models), "error"
        if not doc.get("model_alive"):
            return "✘ QMT 下单模型未运行 · 请在 QMT 启动 SHM_READER_MODEL_ACTION（实盘模式）", "error"
        if doc.get("model_dry"):
            return "▲ QMT 下单模型是空跑模式（DRY_RUN=True）· 不会真实下单", "warn"
        if not doc.get("frame_fresh"):
            return "✘ QMT 持仓帧停滞 · 请检查 QMT_POSITION_READONLY_MODEL", "error"
        srv = doc.get("server")
        if not srv:
            return "… 等待服务器状态", "warn"
        if srv.get("can_trade"):
            if link == "EXIT_ONLY":
                return "▲ 暂停新开 · 只执行卖出和撤单", "warn"
            return "✔ 全自动交易运行中 · 服务器可下单", "ok"
        reasons = [reason_text(b) for b in srv.get("blocked") or []]
        return "▲ 服务器暂停下单：" + "；".join(reasons or ["原因未知"]), "warn"

    def server_short(self):
        doc = self.status() or {}
        srv = doc.get("server") or {}
        if not srv or self.link_state() == "STOPPED" or not self.alive():
            return "—", "muted"
        return ("可下单", "ok") if srv.get("can_trade") else ("暂停下单", "warn")

    def log_dir(self):
        if self.cfg and self.cfg.get("log_dir"):
            return Path(self.cfg["log_dir"])
        return self.config_path.parent.parent / "logs"

    def rebase(self, mode="check", accept_diff=False, note="", force=False, progress=None):
        """一键对账 (see RebaseClient). Blocking; call from a worker thread."""
        if not self.configured:
            raise RuntimeError("交易链路未配置（缺少 relay\\config.json）")
        return RebaseClient(self.cfg, log_dir=self.log_dir(), state_path=self.rebase_state_path()).request(
            mode=mode, accept_diff=accept_diff, note=note, force=force, progress=progress)

    def rebase_state_path(self):
        return self.config_path.parent / "rebase_state.json"

    def forced_notice(self):
        """Reminder lines for today's forced recovery (shortfalls the operator still has to sort out)."""
        try:
            doc = json.loads(self.rebase_state_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if doc.get("day") != self.now_fn().date().isoformat():
            return []
        lines = ["▲ 今日已强制恢复买入（%s）" % str(doc.get("at") or "")[11:19]]
        for s in doc.get("shortfalls") or []:
            lines.append("  请核查 %s：本链路持有 %s 股，账户只有 %s 股" % (s.get("symbol"), s.get("owned"), s.get("actual")))
        return lines

    def can_exit(self):
        doc = self.status() or {}
        return self.link_state() == "STOPPED" and int(doc.get("open_orders") or 0) == 0

    def summary(self):
        doc = self.status()
        link = self.link_state()
        names = {"ACTIVE": "已连接（全自动交易中）", "EXIT_ONLY": "暂停新开（只卖出和撤单）", "STOPPED": "已断开"}
        if not self.configured:
            return "未配置（缺少 relay\\config.json）", "warn", []
        if not self.alive():
            return names[link] + " · 中转程序未运行", "muted" if link == "STOPPED" else "error", []
        lines = []
        if doc:
            models = doc.get("models") or []
            if len(models) > 1:
                lines.append("⚠ QMT 同时运行了 %d 个下单模型（%s），已停止新下单：只保留一个" % (len(models), "、".join(models)))
            else:
                lines.append("QMT 下单模型：%s%s%s" % ("在线" if doc.get("model_alive") else "离线",
                                                 "（空跑模式）" if doc.get("model_dry") else "",
                                                 " · " + models[0] if models else ""))
            lines.append("持仓帧：%s · 总资产 %s 元 · 单笔保险丝 %s 元" % (
                "正常" if doc.get("frame_fresh") else "停滞", doc.get("total_asset") or "—", doc.get("max_order_cny")))
            srv = doc.get("server") or {}
            if srv:
                lines.append("服务器：%s（%s）" % ("可下单" if srv.get("can_trade") else "暂停下单",
                                              "全自动" if srv.get("trigger_boundary") == "full_auto" else "空跑"))
                if srv.get("capital"):
                    lines.append("实盘策略本金：%s 元 · 服务器在途 %s 笔" % (srv["capital"], srv.get("open_parents", 0)))
            today = doc.get("today") or {}
            lines.append("在途委托 %s 笔 · 今日：%s" % (doc.get("open_orders", 0),
                         "，".join("%s %s" % (k, v) for k, v in sorted(today.items())) or "无"))
            if doc.get("last_error"):
                lines.append("最近错误：" + str(doc["last_error"])[:120])
            lines.extend(self.forced_notice())
        tone = "ok" if link == "ACTIVE" and doc and doc.get("model_alive") and doc.get("sftp") == "OK" and \
            (doc.get("server") or {}).get("can_trade") else \
            ("warn" if link != "STOPPED" else "muted")
        return names[link], tone, lines


class RebaseClient:
    """一键对账: ask the server's reconciliation responder (tools/live_follow_rebase.py serve) over the restricted
    SFTP account. ``check`` only reports; ``apply`` re-runs the same check on the server and rebuilds today's
    basis when it passes. The server decides; the console never edits server state directly."""

    INFLIGHT_WAIT_SECONDS = 60
    INFLIGHT_RETRY_SECONDS = 5

    def __init__(self, cfg, *, files_factory=None, now_fn=None, sleep=time.sleep, log_dir=None, state_path=None):
        self.cfg = cfg
        self.files_factory = files_factory or self._sftp
        self.now_fn = now_fn or (lambda: datetime.now(SH))
        self.sleep = sleep
        self.log_dir = Path(log_dir) if log_dir else None
        self.state_path = Path(state_path) if state_path else None

    def _sftp(self):
        from .transport import SftpFiles
        c = self.cfg
        return SftpFiles(c["sftp_host"], int(c.get("sftp_port", 22)), c["sftp_user"], c["sftp_key"],
                         c["known_hosts"], c.get("sftp_root", "."))

    def request(self, mode="check", accept_diff=False, note="", timeout=45.0, force=False, wait_inflight=None,
                progress=None):
        """Send one request; while the server reports orders in flight, re-ask every 5 s for up to 60 s."""
        wait = self.INFLIGHT_WAIT_SECONDS if wait_inflight is None else wait_inflight
        deadline = time.monotonic() + wait
        while True:
            res = self._request_once(mode, accept_diff, note, timeout, force)
            if res.get("verdict") != "INFLIGHT" or time.monotonic() >= deadline:
                return res
            if progress:
                progress("等待 %s 笔在途委托终结…" % res.get("inflight"))
            self.sleep(self.INFLIGHT_RETRY_SECONDS)

    def _request_once(self, mode, accept_diff, note, timeout, force):
        if mode not in ("check", "apply") or (force and mode != "apply"):
            raise ValueError("invalid mode")
        now = self.now_fn()
        rid = uuid4().hex
        req = dict(schema="rebase_req_v1", id=rid, mode=mode, accept_diff=bool(accept_diff), force=bool(force),
                   note=str(note)[:200],
                   day=now.date().isoformat(), created_at=now.isoformat(),
                   environment=self.cfg.get("environment"), bridge_mode=self.cfg.get("bridge_mode"),
                   account_alias=self.cfg.get("account_alias"))
        files = self.files_factory()
        try:
            files.publish_request("req-%s.json" % rid, json.dumps(req, ensure_ascii=False).encode("utf-8"))
            deadline = time.monotonic() + timeout
            while True:
                self.sleep(1.0)
                try:
                    res = json.loads(files.read("rebase_result", "res-%s.json" % rid).decode("utf-8"))
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("服务器 %d 秒内未答复（服务器对账服务 hermes-live-follow-rebase 未运行？）"
                                           % timeout)
        finally:
            try:
                files.close()
            except Exception:
                pass
        self._audit(req, res)
        self._remember(res)
        return res

    def _remember(self, res):
        """Keep today's forced-recovery shortfalls so the console can keep reminding the operator."""
        if not self.state_path or res.get("verdict") != "FORCED":
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_name(self.state_path.name + ".tmp")
            tmp.write_text(json.dumps(dict(day=res.get("day"), at=res.get("at"), shortfalls=res.get("shortfalls") or [],
                                           diffs=[r for r in res.get("rows") or [] if not r.get("match")]),
                                      ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def _audit(self, req, res):
        if not self.log_dir:
            return
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            path = self.log_dir / ("rebase_%s.log" % self.now_fn().strftime("%Y%m%d"))
            with open(path, "a", encoding="utf-8") as fp:
                fp.write("%s %s accept_diff=%s force=%s verdict=%s\n" % (
                    self.now_fn().isoformat(timespec="seconds"), req["mode"], req["accept_diff"], req["force"],
                    res.get("verdict")))
                for line in res.get("lines") or []:
                    fp.write("    " + str(line) + "\n")
        except OSError:
            pass


class CloseSnapshotScheduler:
    """After 15:01 run the position sync once in --close-only mode until it reports success."""

    def __init__(self, pos_config_path, *, popen=subprocess.Popen, now_fn=None):
        self.pos_config_path = Path(pos_config_path)
        self.popen = popen
        self.now_fn = now_fn or (lambda: datetime.now(SH))
        self.last_try = 0.0
        self.proc = None

    def marker(self, day):
        return self.pos_config_path.parent / f"close_{day}.done"

    def due(self):
        now = self.now_fn()
        return now.weekday() < 5 and (now.hour, now.minute) >= (15, 1) and now.hour < 20 and \
            not self.marker(now.date().isoformat()).exists()

    def tick(self):
        if self.proc is not None and self.proc.poll() is None:
            return
        self.proc = None
        if not self.due() or time.monotonic() - self.last_try < 60:
            return
        self.last_try = time.monotonic()
        status = self.pos_config_path.parent / "status.json"
        self.proc = self.popen(worker_command("pos-sync", "--config", self.pos_config_path, "--status-file", status,
                                              "--close-only", log=self.pos_config_path.parent / "close.log"),
                               cwd=str(REPO_ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
