"""Deployment configuration keeps native tool submission within reviewed budgets."""
import unittest

from tools.configure_octop_native import agent_body, system_prompt
from tools.configure_octop_maintenance import bundle as maintenance_bundle
from tools.octop_native_local import SKILL_FILE, install_research_skill
from modules.strategy_hermes.stage2.research_contract import (
    BUY_PRIORITY_CONTRACT, CONTRACT, SKILL_PATH, SYSTEM_PROMPT_MARKER, skill_body)
from modules.strategy_hermes.stage2.native_rounds import _instructions
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory


class NativeConfiguration(unittest.TestCase):
    def test_maintenance_expert_has_two_tools_and_no_review_loop(self):
        config=maintenance_bundle('provider/model')
        self.assertEqual([job['trigger'] for job in config['jobs']],['cron:0 10 * * mon-fri','cron:15 14 * * mon-fri'])
        prompt=config['agent']['system_prompt']
        for text in ('最多24次模型调用','stock_etf_maintenance_prepare','stock_etf_maintenance_status','交易所规则表'):
            self.assertIn(text,prompt)
        for text in ('stock_etf_verification_context','stock_etf_verification_submit','mode=verify','materials'):
            self.assertNotIn(text,prompt)
        self.assertEqual(config['schema'],'stock-v4-etf-maintenance-v2')
        self.assertEqual(config['agent']['max_input_length'],128000)

    def test_reviewed_native_budget_and_fact_contract_are_deployed_together(self):
        body = agent_body("provider/model", system_prompt())
        self.assertEqual(body["max_tokens"], 32000)
        self.assertEqual(body["max_input_length"], 128000)
        self.assertEqual(body["max_iters"], 768)
        self.assertTrue(body["system_prompt"].startswith(SYSTEM_PROMPT_MARKER))
        rules = skill_body()
        self.assertIn("最多60次模型调用", rules)
        self.assertIn("研判单次最多360秒", rules)
        self.assertIn("预留170秒", rules)
        self.assertIn("scoped-facts-v1", rules)
        self.assertIn("explicit-etfs-v1", rules)
        self.assertEqual(body["mcp_servers"], ["stock-v4-rounds"])

    def test_repository_expert_skill_and_ready_instructions_share_exact_bytes(self):
        expected = SKILL_PATH.read_bytes()
        prompt = system_prompt()
        # The stored system prompt is only the marker; the guard injects the workspace skill each call.
        self.assertTrue(prompt.startswith(SYSTEM_PROMPT_MARKER))
        self.assertNotIn("a-share-hotspot-scout（version", prompt)
        body = skill_body()
        self.assertTrue(expected.decode("utf-8").endswith(body))
        self.assertFalse(body.startswith("---"))
        self.assertIn("version: " + CONTRACT, expected.decode("utf-8"))
        ready = _instructions(BUY_PRIORITY_CONTRACT)
        self.assertNotIn("sha256=", ready)
        self.assertIn("buy_priority_contract=" + BUY_PRIORITY_CONTRACT, ready)
        self.assertLess(len(ready.encode("utf-8")), len(expected) // 5)
        self.assertEqual(sha256(_instructions(CONTRACT).encode()).hexdigest(),
                         "70d30fa87156eaa1fd4917589c75b56b636174d77612260999cf2803cfdb0719")
        with TemporaryDirectory() as workspace:
            install_research_skill(Path(workspace), body, sha256(body.encode()).hexdigest())
            self.assertEqual((Path(workspace) / SKILL_FILE).read_text(encoding="utf-8"), body)


if __name__ == "__main__":
    unittest.main()
