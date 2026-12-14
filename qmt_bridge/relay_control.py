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
from typing import NamedTuple
from uuid import uuid4

SH = timezone(timedelta(hours=8))
REPO_ROOT = Path(__file__).resolve().parent.parent
LINK_STATES = ("ACTIVE", "EXIT_ONLY", "STOPPED")
REASONS = {
    "BUY:INTRADAY_SYS_RISK": "盘中风险红灯",
    "BUY:SYS_RISK_STALE": "风险信号已过期",
    "BUY:SYS_RISK_MISSING": "缺少风险信号",
    "BUY:SYS_RISK_BAD_CLOCK": "风险信号时间异常",
    "BUY:SYS_RISK_OTHER_DAY": "风险信号日期不符",
    "BUY:SYS_RISK_BAD_STATE": "风险信号状态异常",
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
    if code.startswith("BUY:SYS_RISK_UNREADABLE"):
        return "风险信号读取失败"
    if code.startswith("LINK:MULTIPLE_PCS"):
        return "两台电脑同时连接（请只保留一台）"
    if code.startswith("OPENING_CHECK"):
        return "开盘核对未通过：资产或持仓与收盘快照不一致（" + code.split(":", 1)[-1] + "）"
    if code.startswith("LINK:"):
        return "链路状态：" + code[5:]
    if ": " in code:
        sym, why = code.split(": ", 1)
        per_sym = {
            "BUSY": f"{sym} 有在途委托",
            "CYCLE_MISSING": f"{sym} 缺少模拟周期",
            "DIRTY_SIM_VIEW": f"{sym} 模拟持仓数据异常",
            "NO_REF_PRICE": f"{sym} 缺少参考价",
            "BAD_OPENED_AT": f"{sym} 开仓时间异常",
            "NO_SIM_FILL": f"{sym} 暂无模拟成交",
            "FUSE_SINGLE_CAP": f"{sym} 超出单笔上限",
            "FUSE_DAILY_COUNT": f"{sym} 今日买入次数已用完",
            "NO_CASH": f"{sym} 可用买入额度不足",
            "BELOW_UNIT": f"{sym} 不足一手",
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


class LinkView(NamedTuple):
    link: str
    link_tone: str
    policy: str
    banner: str
    tone: str
    details: tuple = ()


def _fresh(stamp, now):
    # The relay refreshes local status every second and reads server status every heartbeat.
    try:
        return -5 <= (now - datetime.fromisoformat(stamp)).total_seconds() <= 20
    except (TypeError, ValueError):
        return False


def link_view(link, doc, now):
    """Display only. A strategy restriction does not change transport health."""
    def fault(message):
        return LinkView("链路异常", "error", "请检查链路", message, "error")

    if link == "STOPPED":
        return LinkView("已断开", "muted", "已断开", "已断开 · 不发买卖新单，请留意在途委托", "muted")
    if not doc or not _fresh(doc.get("at"), now):
        return LinkView("等待心跳", "warn", "待确认", "本机状态未更新 · 请检查中转程序", "warn")
    if doc.get("sftp") != "OK":
        return fault("执行服务器连接失败 · " + str(doc.get("last_error") or "请检查网络")[:60])
    if doc.get("kill"):
        return fault("本机紧急停止已启用 · 请检查本机状态")
    if len(doc.get("models") or []) > 1:
        return fault("检测到多个下单模型 · 请只保留一份 SHM_READER_MODEL_ACTION")
    if not doc.get("model_alive"):
        return fault("未收到 QMT 下单模型心跳 · 请检查 SHM_READER_MODEL_ACTION")
    if not doc.get("frame_fresh"):
        return fault("持仓帧已过期 · 请检查 QMT 只读持仓模型")
    if doc.get("model_dry"):
        return LinkView("已连接", "ok", "模型空跑", "QMT 模型空跑 · 不向券商下单或撤单", "warn")
    srv = doc.get("server") or {}
    if not _fresh(srv.get("at"), now):
        return LinkView("等待服务器", "warn", "待确认", "服务器状态未更新 · 交易权限待确认", "warn")
    blocks = srv.get("blocked") or []
    transport = [reason_text(x) for x in blocks if x.startswith("LINK:")]
    if transport:
        return fault(" · ".join(transport))
    if doc.get("link") != link or srv.get("link") != link:
        return LinkView("同步中", "warn", "待确认", "正在同步交易模式 · 等待服务器确认", "warn")

    def policy(label, message, tone="warn", shown=()):
        details = tuple(reason_text(x) for x in blocks if x not in shown)
        return LinkView("连接正常", "ok", label, message, tone, details)

    if srv.get("trigger_boundary") == "dry_run":
        return policy("服务器空跑", "服务器空跑 · 不发买卖新单", shown=("TRIGGER_BOUNDARY:dry_run",))
    if srv.get("trigger_boundary") != "full_auto":
        return policy("待确认", "服务器交易模式未知 · 请核查")
    buy = [x for x in blocks if x.startswith(("BUY:", "OPENING_CHECK")) or x == "NO_CAPITAL"]
    symbols = [x for x in blocks if x.partition(": ")[0].endswith((".SH", ".SZ")) and ": " in x]
    other = [x for x in blocks if x not in buy and x not in symbols]
    if other:
        return policy("下单受限", "下单受限 · " + "；".join(map(reason_text, other)), shown=other)
    if link == "EXIT_ONLY":
        return policy("手动暂停买入", "已手动暂停买入 · 卖出和撤单仍按规则执行")
    if buy:
        if "BUY:INTRADAY_SYS_RISK" in buy:
            risk = srv.get("sys_risk") or {}
            kind = {"A": "A 类 · 市场普跌", "B": "B 类 · 上涨占比回落",
                    "AB": "AB 类 · 普跌和回落"}.get(risk.get("trigger"), "盘中风险")
            stamp = str(risk.get("lit_at") or "")[11:19]
            return policy("红灯 · 暂停买入", f"风控红灯（{kind}） {stamp} · 暂停买入\n"
                          "卖出和撤单仍按规则执行 · 风控解除后自动复核，无需重连",
                          shown=("BUY:INTRADAY_SYS_RISK",))
        return policy("暂停买入", "暂停买入 · " + "；".join(map(reason_text, buy)) +
                      "\n卖出和撤单仍按规则执行", shown=buy)
    if symbols:
        return policy("个别标的受限", "个别标的受限 · " + "；".join(map(reason_text, symbols)), shown=symbols)
    if srv.get("can_trade") is True:
        return policy("策略运行中", "自动跟单已连接 · 按策略信号和交易时段执行", "ok")
    return policy("待确认", "服务器未放行 · 暂未返回原因，请核查")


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

    def display(self):
        doc = self.status()
        link = self.link_state()
        if not self.configured:
            return LinkView("未配置", "error", "不可用", "缺少交易链路配置", "error"), []
        if not self.alive() and link != "STOPPED":
            return LinkView("中转未运行", "error", "不可用", "交易中转程序未运行 · 请检查控制台", "error"), []
        view = link_view(link, doc, self.now_fn())
        if not self.alive() or not doc or not _fresh(doc.get("at"), self.now_fn()):
            return view, []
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
            if srv and _fresh(srv.get("at"), self.now_fn()):
                if view.details:
                    lines.append("其他限制 · " + "；".join(view.details))
                if srv.get("capital"):
                    lines.append("实盘策略本金：%s 元 · 服务器在途 %s 笔" % (srv["capital"], srv.get("open_parents", 0)))
            today = doc.get("today") or {}
            lines.append("在途委托 %s 笔 · 今日：%s" % (doc.get("open_orders", 0),
                         "，".join("%s %s" % (k, v) for k, v in sorted(today.items())) or "无"))
            if doc.get("last_error"):
                lines.append("最近错误：" + str(doc["last_error"])[:120])
            lines.extend(self.forced_notice())
        return view, lines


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
