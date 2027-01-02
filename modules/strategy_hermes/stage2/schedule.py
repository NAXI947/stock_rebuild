"""Process OCTOP round requests and apply market quotes."""
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta
import json
import signal
import socket
import subprocess
import sys
from threading import Event
from time import monotonic

import psycopg
from redis.exceptions import RedisError

from ..background import periodic
from ..ledger import encode
from ..simulator import CHINA, moment
from .inputs import committed_market, shared_market
from .market_snapshots import uses_live_etf_feed
from .reference_runtime import runtime_calendar
from .maintenance_store import live_mapping
from .notifications import deliver_qq
from .octop_client import OctopClient
from .outbox import dispatch


def dispatch_qq(ledger, deliver):
    try:
        return {"qq_delivery": dispatch(ledger, "octop", deliver)}
    except (psycopg.Error, OSError, ValueError, KeyError, TypeError) as exc:
        return {"qq_delivery": "UNAVAILABLE", "qq_delivery_error": type(exc).__name__}


@contextmanager
def qq_lane(ledger, args, main_client, paused):
    from ..module_policies import managed
    control=getattr(ledger,"modules",None) if managed(ledger) else None
    if not args.qq and not (control and control.ready["qq_push"]):
        yield lambda: {}
        return
    if args.once or args.octop_stdio:
        # One-shot callers return a receipt. A single stdio peer cannot multiplex two RPC streams.
        yield lambda: dispatch_qq(ledger, lambda event: deliver_qq(ledger, main_client, event))
        return
    with connection(args) as notice_client:
        def send(stop):
            if stop.is_set() or paused():
                return {}
            if control:
                with control.work("qq_push") as claim:
                    if not claim:
                        return {}
                    return dispatch_qq(ledger, lambda event: deliver_qq(ledger, notice_client, event))
            return dispatch_qq(ledger, lambda event: deliver_qq(ledger, notice_client, event))

        with periodic("qq-outbox", send, interval=2, drain_seconds=90) as status:
            yield status


@contextmanager
def news_lane(ledger, args, paused):
    """OCTOP-triggered news windows: one owned thread with its own bridge connection for MX."""
    from .news_collect import configured
    if (args.once or args.octop_stdio or ledger.origin != "LIVE"
            or not configured(getattr(args, "kaipanla_captures", None))):
        yield lambda: {}
        return
    from .news_rounds import NewsWindows, news_tick
    news = NewsWindows(ledger, args.calendar, paused=paused)
    state = {}
    bridge = connection(args) if getattr(args, "octop_socket", None) else nullcontext()
    with bridge as client:
        def tick(stop):
            if stop.is_set() or paused():
                return {}
            result = news_tick(news, args.kaipanla_captures, client, state)
            return {"news_window": {key: result.get(key) for key in ("state", "window", "window_id") if result.get(key)}}

        with periodic("news-windows", tick, interval=2, drain_seconds=150) as status:
            yield status


@contextmanager
def light_lane(ledger, args, paused, cache=None):
    """OCTOP-triggered inter-round light observations (D5): isolated background lane."""
    if (args.once or args.octop_stdio or ledger.origin != "LIVE"
            or not hasattr(ledger, "_connect")):
        yield lambda: {}
        return
    from .light_rounds import LightRounds, light_tick
    light = LightRounds(ledger, args.calendar, paused=paused, args=args, cache=cache)

    def tick(stop):
        if stop.is_set() or paused():
            return {}
        try:
            res = light_tick(light)
            if res.get("state") not in ("IDLE", "BUSY", "PAUSED"):
                return {"light_round": {k: res.get(k) for k in ("state", "slot", "run_id") if res.get(k)}}
            return {}
        except (psycopg.Error, OSError, ValueError, KeyError, TypeError) as exc:
            return {"light_round": {"state": "UNAVAILABLE", "error": type(exc).__name__}}

    with periodic("light-rounds", tick, interval=2, drain_seconds=60) as status:
        yield status


@contextmanager
def connection(args):
    if args.octop_stdio:
        yield OctopClient(sys.stdin.fileno(), sys.stdout.fileno())
        return
    path = getattr(args, "octop_socket", None)
    if path:
        client = SocketClient(path)
        try:
            yield client
        finally:
            client.close()
        return
    argv = json.loads(args.octop_command_json)
    if not isinstance(argv, list) or not argv or not all(isinstance(item, str) and item for item in argv):
        raise ValueError("OCTOP command must be a nonempty JSON argument list")
    client = CommandClient(argv)
    try:
        yield client
    finally:
        client.close()


class CommandClient:
    """Restart the operator-configured bridge after a closed pipe."""
    def __init__(self, argv):
        self.argv = argv
        self.child = self.client = None

    def call(self, operation, payload, *, timeout):
        if self.child is None or self.child.poll() is not None:
            self.close()
            self.child = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
            self.client = OctopClient(self.child.stdout.fileno(), self.child.stdin.fileno())
        try:
            return self.client.call(operation, payload, timeout=timeout)
        except ConnectionError:
            self.close()
            raise

    def close(self):
        if self.child is None:
            return
        child, self.child, self.client = self.child, None, None
        child.stdin.close()
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        finally:
            child.stdout.close()


class SocketClient:
    """Use the worker-only socket without a Docker API or SSH credential."""
    def __init__(self, path):
        self.path = path
        self.socket = self.client = None

    def call(self, operation, payload, *, timeout):
        deadline = monotonic() + timeout
        try:
            if self.socket is None:
                self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.socket.settimeout(min(3, timeout))
                self.socket.connect(str(self.path))
                self.socket.setblocking(True)
                fd = self.socket.fileno()
                self.client = OctopClient(fd, fd)
            return self.client.call(operation, payload, timeout=deadline - monotonic())
        except TimeoutError:
            self.close()
            raise
        except OSError:
            self.close()
            raise ConnectionError("OCTOP socket unavailable") from None

    def close(self):
        if self.socket is not None:
            self.socket.close()
            self.socket = self.client = None


def serve(ledger, cache, args, *, paused=lambda: False, pulse=lambda: None):
    if args.received_at and (ledger.origin != "FROZEN" or not args.once):
        raise ValueError("explicit worker time requires --once and frozen inputs")
    if not 1 <= args.poll_seconds <= 60:
        raise ValueError("worker poll interval must be within 1-60 seconds")
    if args.qq and ledger.origin != "LIVE":
        raise ValueError("QQ delivery requires the live worker mode")
    trial = args.trial_day
    intraday = bool(args.tickflow_config or args.kaipanla_captures)
    if trial and (ledger.settings.env != "development" or ledger.origin != "LIVE" or args.qq):
        raise ValueError("live trial requires the isolated development worker")
    if trial and trial not in runtime_calendar(ledger, args.calendar, datetime.now(CHINA)):
        raise ValueError("trial date is outside the trading calendar")
    official = ledger.settings.env == "production" and ledger.origin == "LIVE"
    if intraday and (not (trial or official) or not args.snapshot_key
                     or not args.tickflow_config or not args.kaipanla_captures):
        raise ValueError("intraday collection requires a live environment, shared key and both source configurations")
    stock_research = getattr(args, "stock_research", False)
    if stock_research and not intraday:
        raise ValueError("stock research requires an active shared collector")
    findesk_config = getattr(args, "findesk_config", None)
    if findesk_config is not None and not intraday:
        raise ValueError("Findesk requires an active shared collector")
    if args.manual_queue and args.once:
        raise ValueError("manual queue requires the continuous worker")
    executor = nullcontext()
    if args.manual_queue:
        from ..manual_executor import ManualExecutor
        from ..manual_queue import ManualQueue
        executor = ManualExecutor(ManualQueue(ledger), paused=paused)
    clock = moment(args.received_at) if args.received_at else None
    output = sys.stderr if args.octop_stdio else sys.stdout
    stop = Event()
    from .native_rounds import NativeRounds, native_tick
    from .worker import apply_market, planned_at
    native_queue = NativeRounds(ledger, args.calendar, paused=paused)

    def load_market():
        if intraday and uses_live_etf_feed(ledger):
            return committed_market(ledger)
        return shared_market(ledger, cache, key=args.snapshot_key, path=args.snapshot_file)

    def shutdown(*_):
        stop.set()

    previous_handlers = {sig: signal.signal(sig, shutdown) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        from .v22_worker import monitor_worker
        from .report_enrichment import enrichment_lane
        with (connection(args) as client, executor, monitor_worker(ledger,cache,args,paused),
              qq_lane(ledger, args, client, lambda: stop.is_set() or paused()) as qq_status,
              news_lane(ledger, args, lambda: stop.is_set() or paused()) as news_status,
              light_lane(ledger, args, lambda: stop.is_set() or paused(), cache) as light_status,
              enrichment_lane(ledger, lambda: stop.is_set() or paused(), args=args) as enrich_status):
            while not stop.is_set():
                pulse()
                if paused():
                    stop.wait(args.poll_seconds)
                    continue
                if args.octop_stdio and not client.peer_open():
                    print("OCTOP_STDIO_CLOSED", file=output, flush=True)
                    return 1
                now = clock if clock is not None else datetime.now(CHINA)
                try:
                    if trial:
                        if now.date().isoformat() < trial:
                            stop.wait(args.poll_seconds)
                            continue
                        if now >= planned_at(trial, "14:30") + timedelta(minutes=8):
                            return 0
                    update = native_tick(native_queue, cache, args, client)
                    days = runtime_calendar(ledger,args.calendar,now)
                    mapping = live_mapping(ledger,args.mapping,now)
                    market = load_market()
                    result = apply_market(ledger, datetime.now(CHINA), days, mapping, market)
                    if intraday and not paused() and not stop.is_set() and update.get("state") in ("IDLE", "EMPTY", "PUBLISHED"):
                        from .pending_quotes import provider_enabled, tick as pending_quote_tick
                        try:
                            followup = pending_quote_tick(ledger, cache, args.snapshot_key, days,
                                args.tickflow_config, paused=lambda: paused() or stop.is_set()) if provider_enabled() else None
                            if followup is not None:
                                result["pending_quotes"] = followup
                                if followup["status"] == "PUBLISHED":
                                    market = load_market()
                                    result.update(apply_market(ledger, datetime.now(CHINA), days, mapping, market))
                        except (psycopg.Error, RedisError, OSError, ValueError, KeyError, TypeError) as exc:
                            result["pending_quotes"] = {"status": "UNAVAILABLE", "error_type": type(exc).__name__}
                    result["round"] = "NO_DUE_ROUND" if update.get("state") in ("IDLE", "EMPTY", None) else "NATIVE_" + update["state"]
                    if result["round"] != "NO_DUE_ROUND":
                        result["native"] = {key: update[key] for key in
                                            ("state", "run_id", "report_id", "slot", "error", "stage",
                                             "prepare_seconds")
                                            if key in update}
                except (psycopg.Error, RedisError, OSError, ValueError, KeyError, TypeError) as exc:
                    result = {"round": "WORKER_ERROR", "error_type": type(exc).__name__}
                if (args.qq or getattr(ledger,"modules",None)) and not paused() and not stop.is_set():
                    result.update(qq_status())
                news = news_status().get("news_window")
                if news and news.get("state") not in ("IDLE", "BUSY", "PAUSED"):
                    result["news_window"] = news
                light = light_status().get("light_round")
                if light:
                    result["light_round"] = light
                if args.once or result.get("pending_quotes") or result["round"] not in ("NO_DUE_ROUND", "ROUND_ALREADY_CLAIMED"):
                    print(encode(result), file=output, flush=True)
                if args.once:
                    return int(result["round"] in ("FAILED", "WORKER_ERROR"))
                stop.wait(2)
    finally:
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)
    return 0
