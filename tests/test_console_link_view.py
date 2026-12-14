"""Read-only console state tests. No live files, relay worker or broker connection."""
from datetime import datetime, timedelta
import unittest
from unittest.mock import Mock

from qmt_bridge.relay_control import RelayController, link_view


class LinkViewTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.fromisoformat("2026-12-14T13:10:03+08:00")
        self.server = dict(at=self.now.isoformat(), link="ACTIVE", trigger_boundary="full_auto",
                           can_trade=False, blocked=["BUY:INTRADAY_SYS_RISK"],
                           sys_risk=dict(trigger="B", state="RED", lit_at="2026-12-14T13:01:02.146553+08:00"))
        self.doc = dict(at=self.now.isoformat(), link="ACTIVE", model_alive=True, model_dry=False,
                        frame_fresh=True, sftp="OK", models=["SHM_READER_MODEL_ACTION"], server=self.server)

    def view(self):
        return link_view("ACTIVE", self.doc, self.now)

    def test_red_light_is_not_transport_failure(self):
        for trigger in ("A", "B", "AB"):
            self.server["sys_risk"]["trigger"] = trigger
            result = self.view()
            self.assertEqual((result.link_tone, result.tone), ("ok", "warn"))
            for text in (trigger+" 类", "13:01:02", "暂停买入", "卖出和撤单", "无需重连"):
                self.assertIn(text, result.banner)
            self.assertNotIn("暂停下单", result.banner)

    def test_release_and_silent_stale_follow_the_server(self):
        self.server.update(can_trade=True, blocked=[], sys_risk=dict(state="DATA_STALE_SILENT"))
        self.assertEqual(self.view().tone, "ok")

    def test_real_faults_override_cached_risk(self):
        for fields in (dict(model_alive=False), dict(frame_fresh=False), dict(kill=True),
                       dict(sftp="ERROR"), dict(models=["one", "two"])):
            view = link_view("ACTIVE", dict(self.doc, **fields), self.now)
            self.assertEqual(view.link_tone, "error")
            self.assertNotIn("无需重连", view.banner)
        self.server["blocked"].append("LINK:STALE_HEARTBEAT")
        self.assertEqual(self.view().link_tone, "error")

    def test_stale_or_unconfirmed_status(self):
        old = (self.now - timedelta(minutes=1)).isoformat()
        for obj in (self.doc, self.server):
            obj["at"] = old
            self.assertEqual(self.view().policy, "待确认")
            obj["at"] = self.now.isoformat()
        self.server["link"] = "STOPPED"
        self.assertEqual(self.view().link, "同步中")

    def test_modes_are_distinct(self):
        self.assertEqual(link_view("STOPPED", self.doc, self.now).policy, "已断开")
        self.doc["model_dry"] = True
        self.assertEqual(self.view().policy, "模型空跑")
        self.doc["model_dry"] = False
        self.server["trigger_boundary"] = "dry_run"
        self.assertEqual(self.view().policy, "服务器空跑")
        self.server.update(trigger_boundary="full_auto", link="EXIT_ONLY", blocked=[], can_trade=True)
        self.doc["link"] = "EXIT_ONLY"
        self.assertEqual(link_view("EXIT_ONLY", self.doc, self.now).policy, "手动暂停买入")

    def test_symbol_and_global_gates(self):
        self.server["blocked"].append("515880.SH: WAIT_T1")
        self.assertIn("T+1", self.view().details[0])
        self.server["blocked"].pop(0)
        self.assertEqual(self.view().policy, "个别标的受限")
        for reason in ("SERVER_KILL", "STALE_SNAPSHOT", "NO_STRATEGY_TARGETS", "UNKNOWN"):
            self.server["blocked"] = ["BUY:INTRADAY_SYS_RISK", reason]
            self.assertEqual(self.view().policy, "下单受限")
            self.assertNotIn("卖出和撤单仍", self.view().banner)
        for reason in ("OPENING_CHECK:POSITION_MISMATCH", "BUY:SYS_RISK_STALE", "NO_CAPITAL"):
            self.server["blocked"] = [reason]
            self.assertEqual(self.view().policy, "暂停买入")

    def test_single_snapshot_per_refresh(self):
        controller = Mock(configured=True)
        controller.status.return_value = self.doc
        controller.link_state.return_value = "ACTIVE"
        controller.now_fn.return_value = self.now
        controller.forced_notice.return_value = []
        view, lines = RelayController.display(controller)
        controller.status.assert_called_once_with()
        self.assertEqual(view, self.view())
        self.assertNotIn("暂停下单", "".join(lines))
        controller.set_link.assert_not_called()
