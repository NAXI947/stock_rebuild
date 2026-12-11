import json
import sqlite3
from datetime import datetime

from qmt_bridge.live_follow import SCHEMA
from tools.live_follow_rebase import SH, run

NOW = datetime(2026, 12, 9, 9, 38, tzinfo=SH)


def _pos(sym, qty, mv):
    return dict(symbol=sym, total_shares=qty, sellable_shares=qty, market_value=mv)


def _setup(tmp_path, actual_positions, *, open_parent=False, owned=9000, total_asset="78149.61"):
    root = tmp_path / "auto"
    (root / "snapshot" / "close").mkdir(parents=True)
    close = dict(snapshot_at="2026-12-05T20:58:06+08:00", total_asset="78278.88",
                 positions=[_pos("515880.SH", 100, "45"), _pos("000833.SZ", 100, "1516")])
    (root / "snapshot" / "close" / "2026-12-05.json").write_text(json.dumps(close), encoding="utf-8")
    actual = dict(snapshot_at="2026-12-09T09:37:50+08:00", total_asset=total_asset, account_tail="9072",
                  statuses=dict(ACCOUNT="OK", POSITION="OK"), positions=actual_positions)
    (root / "snapshot" / "latest_snapshot.json").write_text(json.dumps(actual), encoding="utf-8")
    ledger = tmp_path / "live.sqlite"
    db = sqlite3.connect(ledger)
    db.executescript(SCHEMA)
    db.execute("insert into live_cycle values('c1','159325.SZ','2026-12-08T13:10:25+08:00',11700,'1.53',?,1,'x')",
               (owned,))
    for pid, side, qty, at, final in (("p1", "BUY", 17900, "2026-12-08T13:10:27+08:00", 1),
                                      ("p2", "SELL", 8900, "2026-12-09T09:30:07+08:00", 1)):
        db.execute("insert into parent(id,cycle_key,symbol,side,action,urgency,shares,trade_date,attempt,emitted_at,"
                   "status,is_final,filled,raw) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (pid, "c1", "159325.SZ", side, "X", "NORMAL", qty, at[:10], 0, at, "FILLED", final, qty, b"{}"))
    if open_parent:
        db.execute("insert into parent(id,cycle_key,symbol,side,action,urgency,shares,trade_date,attempt,emitted_at,"
                   "raw) values('p3','c1','159325.SZ','SELL','X','NORMAL',9000,'2026-12-09',0,"
                   "'2026-12-09T09:37:00+08:00',x'7b7d')")
    db.execute("insert into meta values('basis:2026-12-09',?)",
               (json.dumps(dict(day="2026-12-09", ok=False, reasons=["POSITION_MISMATCH"])),))
    db.commit()
    db.close()
    cfg = dict(live_ledger=str(ledger), queue_root=str(root), account_tail="9072", capital_ratio="1.0",
               actual_snapshot_path=str(root / "snapshot" / "latest_snapshot.json"))
    return cfg, ledger


GOOD = [_pos("515880.SH", 100, "40.7"), _pos("000833.SZ", 100, "1477"), _pos("159325.SZ", 9000, "7650")]


def _basis(ledger):
    db = sqlite3.connect(ledger)
    row = json.loads(db.execute("select v from meta where k='basis:2026-12-09'").fetchone()[0])
    events = db.execute("select count(*) from event where kind='DAY_BASIS_MANUAL_REBASE'").fetchone()[0]
    db.close()
    return row, events


def test_read_only_reports_match_without_writing(tmp_path):
    cfg, ledger = _setup(tmp_path, GOOD)
    lines = []
    assert run(cfg, day="2026-12-09", now=NOW, out=lines.append) == 0
    assert _basis(ledger) == (dict(day="2026-12-09", ok=False, reasons=["POSITION_MISMATCH"]), 0)
    assert any("159325.SZ" in s and "✔" in s for s in lines)


def test_apply_rebuilds_basis_with_backup_and_event(tmp_path):
    cfg, ledger = _setup(tmp_path, GOOD)
    assert run(cfg, day="2026-12-09", now=NOW, apply=True, note="t", out=lambda s: None) == 0
    basis, events = _basis(ledger)
    assert basis["ok"] is True and basis["reasons"] == [] and events == 1
    assert basis["capital"] == "76631.91"   # 78149.61 - 40.7 - 1477 (159325 fully owned)
    assert basis["source"] == "MANUAL_REBASE:CLOSE:2026-12-05+OWN_FILLS"
    assert basis["manual"]["prev"]["reasons"] == ["POSITION_MISMATCH"]
    assert (tmp_path / basis["manual"]["backup"].split("/")[-1].split("\\")[-1]).exists()


def test_manual_trade_needs_accept_diff(tmp_path):
    cfg, ledger = _setup(tmp_path, GOOD[1:])          # 515880 sold by hand
    assert run(cfg, day="2026-12-09", now=NOW, apply=True, out=lambda s: None) == 2
    assert _basis(ledger)[0]["ok"] is False
    assert run(cfg, day="2026-12-09", now=NOW, apply=True, accept_diff=True, out=lambda s: None) == 0
    basis = _basis(ledger)[0]
    assert basis["ok"] is True and basis["manual"]["accepted_diff"] == [
        dict(symbol="515880.SH", expected=100, actual=0)]


def test_shortfall_is_not_accepted_without_force(tmp_path):
    cfg, ledger = _setup(tmp_path, [_pos("515880.SH", 100, "40.7"), _pos("000833.SZ", 100, "1477"),
                                    _pos("159325.SZ", 5000, "4250")])
    assert run(cfg, day="2026-12-09", now=NOW, apply=True, accept_diff=True, out=lambda s: None) == 2
    assert _basis(ledger)[0]["ok"] is False


def test_refuses_with_order_in_flight_or_stale_snapshot(tmp_path):
    cfg, ledger = _setup(tmp_path, GOOD, open_parent=True)
    assert run(cfg, day="2026-12-09", now=NOW, apply=True, out=lambda s: None) == 3
    cfg2, ledger2 = _setup(tmp_path / "b", GOOD)
    late = datetime(2026, 12, 9, 9, 45, tzinfo=SH)
    assert run(cfg2, day="2026-12-09", now=late, apply=True, out=lambda s: None) == 3
    assert _basis(ledger)[0]["ok"] is False and _basis(ledger2)[0]["ok"] is False


# ---------- console responder (serve) and client ----------
from qmt_bridge.relay_control import RebaseClient
from tools.live_follow_rebase import serve_once

SCOPE = dict(environment="prod", bridge_mode="live", account_alias="hermes-auto")


def _responder_cfg(tmp_path, positions=GOOD):
    cfg, ledger = _setup(tmp_path, positions)
    cfg.update(SCOPE)
    root = tmp_path / "auto"
    (root / "rebase_req").mkdir()
    (root / "rebase_result").mkdir()
    return cfg, ledger, root


class DirFiles:
    """In-process stand-in for SftpFiles over the chroot directory; runs the responder on each read."""

    def __init__(self, root, cfg, now):
        self.root, self.cfg, self.now, self.state, self.closed = root, cfg, now, {}, False

    def publish_request(self, name, raw):
        (self.root / "rebase_req" / name).write_bytes(raw)

    def read(self, queue, name):
        serve_once(self.cfg, self.now, self.state)
        return (self.root / queue / name).read_bytes()

    def close(self):
        self.closed = True


def _client(root, cfg):
    files = DirFiles(root, cfg, NOW)
    return RebaseClient(dict(SCOPE), files_factory=lambda: files, now_fn=lambda: NOW, sleep=lambda s: None), files


def test_console_check_then_apply_round_trip(tmp_path):
    cfg, ledger, root = _responder_cfg(tmp_path)
    client, files = _client(root, cfg)
    res = client.request("check")
    assert res["verdict"] == "PASS" and res["capital"] == "76631.91" and files.closed
    assert _basis(ledger)[0]["ok"] is False                       # check never writes
    res = client.request("apply")
    assert res["verdict"] == "APPLIED"
    basis = _basis(ledger)[0]
    assert basis["ok"] is True and basis["manual"]["via"] == "console"
    assert list((root / "rebase_req").iterdir()) == []            # requests consumed
    assert client.request("check")["verdict"] == "ALREADY_OK"


def test_console_diff_needs_explicit_accept(tmp_path):
    cfg, ledger, root = _responder_cfg(tmp_path, GOOD[1:])
    client, _ = _client(root, cfg)
    assert client.request("apply")["verdict"] == "DIFF"
    assert _basis(ledger)[0]["ok"] is False
    assert client.request("apply", force=True)["verdict"] == "FORCED"
    assert _basis(ledger)[0]["manual"]["accepted_diff"] == [dict(symbol="515880.SH", expected=100, actual=0)]


def test_responder_rejects_bad_scope_expired_and_rapid_apply(tmp_path):
    cfg, ledger, root = _responder_cfg(tmp_path)

    def send(name, doc):
        (root / "rebase_req" / name).write_text(json.dumps(doc), encoding="utf-8")
        state = {}
        serve_once(cfg, NOW, state)
        return json.loads((root / "rebase_result" / name.replace("req-", "res-")).read_text(encoding="utf-8"))

    base = dict(schema="rebase_req_v1", mode="apply", accept_diff=False, day="2026-12-09",
                created_at=NOW.isoformat(), **SCOPE)
    rid = "a" * 32
    assert send("req-%s.json" % rid, dict(base, id=rid, account_alias="other"))["lines"] == [
        "✘ 请求无效：SCOPE_MISMATCH:account_alias"]
    rid = "b" * 32
    old = datetime(2026, 12, 9, 9, 30, tzinfo=SH).isoformat()
    assert send("req-%s.json" % rid, dict(base, id=rid, created_at=old))["lines"] == ["✘ 请求无效：EXPIRED"]
    rid = "c" * 32
    assert send("req-%s.json" % rid, dict(base, id="d" * 32))["lines"] == ["✘ 请求无效：BAD_SCHEMA"]
    assert _basis(ledger)[0]["ok"] is False
    state = {}
    for rid in ("e" * 32, "f" * 32):
        (root / "rebase_req" / ("req-%s.json" % rid)).write_text(json.dumps(dict(base, id=rid, mode="check")))
    (root / "rebase_req" / "evil.json").write_text("{}")
    assert serve_once(cfg, NOW, state) == 3
    assert not (root / "rebase_req" / "evil.json").exists()
    state = {"last_apply": __import__("time").monotonic()}
    rid = "1" * 32
    (root / "rebase_req" / ("req-%s.json" % rid)).write_text(json.dumps(dict(base, id=rid)))
    serve_once(cfg, NOW, state)
    assert json.loads((root / "rebase_result" / ("res-%s.json" % rid)).read_text(encoding="utf-8"))["verdict"] == "REJECTED"


def test_client_times_out_when_responder_is_down(tmp_path):
    class Silent:
        def publish_request(self, name, raw):
            pass

        def read(self, queue, name):
            raise FileNotFoundError(name)

        def close(self):
            pass

    client = RebaseClient(dict(SCOPE), files_factory=Silent, now_fn=lambda: NOW, sleep=lambda s: None)
    try:
        client.request("check", timeout=0)
    except TimeoutError as exc:
        assert "hermes-live-follow-rebase" in str(exc)
    else:
        raise AssertionError("expected timeout")


# ---------- force recovery and in-flight waiting ----------
from qmt_bridge.relay_control import RelayController
from tools.live_follow_rebase import evaluate, parse_request


def _owned(ledger):
    db = sqlite3.connect(ledger)
    v = db.execute("select owned from live_cycle where cycle_key='c1'").fetchone()[0]
    kinds = [r[0] for r in db.execute("select kind from event")]
    db.close()
    return v, kinds


SHORT = [_pos("515880.SH", 100, "40.7"), _pos("000833.SZ", 100, "1477"), _pos("159325.SZ", 5000, "4250")]


def test_force_accepts_shortfall_without_touching_owned_shares(tmp_path):
    cfg, ledger = _setup(tmp_path, SHORT)
    res = evaluate(cfg, day="2026-12-09", now=NOW, apply=True, force=True)
    assert res["verdict"] == "FORCED" and res["shortfalls"] == [dict(symbol="159325.SZ", owned=9000, actual=5000)]
    basis = _basis(ledger)[0]
    assert basis["ok"] is True and basis["manual"]["forced"] is True
    assert basis["source"] == "MANUAL_FORCE:CLOSE:2026-12-05+OWN_FILLS"
    assert basis["capital"] == "76631.91"   # 78149.61 - 40.7 - 1477; 159325 fully owned (5000 <= 9000)
    assert _owned(ledger) == (9000, ["DAY_BASIS_MANUAL_FORCE"])


def test_force_without_close_snapshot(tmp_path):
    cfg, ledger = _setup(tmp_path, GOOD)
    (tmp_path / "auto" / "snapshot" / "close" / "2026-12-05.json").unlink()
    assert evaluate(cfg, day="2026-12-09", now=NOW, apply=True)["verdict"] == "NO_REFERENCE"
    res = evaluate(cfg, day="2026-12-09", now=NOW, apply=True, force=True)
    assert res["verdict"] == "FORCED"
    assert _basis(ledger)[0]["source"] == "MANUAL_FORCE:NO_CLOSE+OWN_FILLS"


def test_force_never_overrides_stale_snapshot_wrong_account_or_inflight(tmp_path):
    cfg, ledger = _setup(tmp_path, GOOD)
    late = datetime(2026, 12, 9, 9, 45, tzinfo=SH)
    assert evaluate(cfg, day="2026-12-09", now=late, apply=True, force=True)["verdict"] == "BLOCKED"
    assert evaluate(dict(cfg, account_tail="0000"), day="2026-12-09", now=NOW, apply=True,
                    force=True)["verdict"] == "BLOCKED"
    cfg2, ledger2 = _setup(tmp_path / "b", GOOD, open_parent=True)
    res = evaluate(cfg2, day="2026-12-09", now=NOW, apply=True, force=True)
    assert res["verdict"] == "INFLIGHT" and res["inflight"] == 1
    assert _basis(ledger)[0]["ok"] is False and _basis(ledger2)[0]["ok"] is False


def test_force_request_must_be_apply():
    base = dict(schema="rebase_req_v1", id="a" * 32, mode="check", force=True, accept_diff=False, day="2026-12-09",
                created_at=NOW.isoformat(), **SCOPE)
    assert parse_request(json.dumps(base).encode(), "req-%s.json" % ("a" * 32), dict(SCOPE), NOW) == (None, "BAD_MODE")
    req, why = parse_request(json.dumps(dict(base, mode="apply")).encode(), "req-%s.json" % ("a" * 32), dict(SCOPE), NOW)
    assert why is None and req["force"] is True


def test_console_waits_for_inflight_then_forces_and_reminds(tmp_path):
    cfg, ledger, root = _responder_cfg(tmp_path, SHORT)
    db = sqlite3.connect(ledger)
    db.execute("update parent set is_final=0 where id='p2'")
    db.commit()
    db.close()
    files = DirFiles(root, cfg, NOW)
    progress, sleeps = [], []

    def sleep(seconds):
        sleeps.append(seconds)
        if seconds == RebaseClient.INFLIGHT_RETRY_SECONDS:   # the order finishes while we wait
            con = sqlite3.connect(ledger)
            con.execute("update parent set is_final=1")
            con.commit()
            con.close()

    state = tmp_path / "relay" / "rebase_state.json"
    client = RebaseClient(dict(SCOPE), files_factory=lambda: files, now_fn=lambda: NOW, sleep=sleep,
                          state_path=state)
    res = client.request("check", progress=progress.append)
    assert res["verdict"] == "SHORTFALL" and progress == ["等待 1 笔在途委托终结…"]
    assert client.request("apply", force=True)["verdict"] == "FORCED"
    assert _owned(ledger)[0] == 9000
    cfg_path = tmp_path / "relay" / "config.json"
    cfg_path.write_text(json.dumps(dict(SCOPE)), encoding="utf-8")
    notice = RelayController(cfg_path, now_fn=lambda: NOW).forced_notice()
    assert notice[0].startswith("▲ 今日已强制恢复买入") and "159325.SZ" in notice[1]
    tomorrow = datetime(2026, 12, 10, 9, 0, tzinfo=SH)
    assert RelayController(cfg_path, now_fn=lambda: tomorrow).forced_notice() == []


def test_rebase_clears_manual_lock_even_when_basis_already_ok(tmp_path):
    cfg, ledger = _setup(tmp_path, GOOD)
    db = sqlite3.connect(ledger)
    db.execute("insert or replace into meta values('basis:2026-12-09', ?)",
               (json.dumps(dict(day="2026-12-09", ok=True, reasons=[])),))
    db.execute("create table if not exists manual_lock(cycle_key text primary key, symbol text not null,"
               "trade_date text not null, reason text not null, parent_id text, locked_at text not null)")
    db.execute("insert into manual_lock values('c1','159325.SZ','2026-12-09','EXTERNAL_CANCEL','p2','2026-12-09T09:35:00+08:00')")
    db.commit()
    db.close()
    res = evaluate(cfg, day="2026-12-09", now=NOW, apply=False)
    assert res["verdict"] == "PASS" and len(res["manual_locks"]) == 1
    res2 = evaluate(cfg, day="2026-12-09", now=NOW, apply=True, note="unlock")
    assert res2["verdict"] == "APPLIED"
    db = sqlite3.connect(ledger)
    assert db.execute("select count(*) from manual_lock").fetchone()[0] == 0
    assert db.execute("select count(*) from event where kind='MANUAL_LOCK_CLEARED'").fetchone()[0] == 1
    db.close()


def test_rebase_reconciles_external_fill_without_shortfall(tmp_path):
    # 159325.SZ had 9000 owned, user sold 9000 manually on APP (external_fill) -> actual 0 matches expected 0.
    cfg, ledger = _setup(tmp_path, GOOD[:2], owned=0)
    db = sqlite3.connect(ledger)
    db.execute("create table if not exists external_fill(deal_id text primary key, cycle_key text not null,"
               "symbol text not null, shares integer not null, price text, trade_date text not null,"
               "traded_at text not null, recorded_at text not null)")
    db.execute("insert into external_fill values('D1','c1','159325.SZ',9000,'0.850','2026-12-09',"
               "'2026-12-09T09:36:00+08:00','2026-12-09T09:36:05+08:00')")
    db.commit()
    db.close()
    res = evaluate(cfg, day="2026-12-09", now=NOW, apply=True, note="ext")
    assert res["verdict"] == "APPLIED" and res["shortfalls"] == []
