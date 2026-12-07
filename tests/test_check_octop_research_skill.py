"""The read-only skill check applies the same limits as the OCTOP guard."""
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from tools import check_octop_research_skill as check


class SkillCheck(TestCase):
    def test_guard_limits_and_exit_code(self):
        good = ("# 规则\n" + "stock_hermes_submit etf_choices evidence_refs\n" * 60).encode()
        self.assertEqual(check.problems(good), [])
        self.assertTrue(check.problems(b"short"))
        self.assertTrue(any("YAML" in p for p in check.problems(b"---\nname: x\n---\n" + good)))
        self.assertTrue(any("标记" in p for p in check.problems(good + check.MARKER.encode())))
        with TemporaryDirectory() as root:
            skill, last, log = Path(root, "SKILL.md"), Path(root, "last.md"), Path(root, "octop.log")
            skill.write_bytes(good)
            log.write_text("x STOCK_NATIVE_SKILL slot=09:35 sha256=a source=workspace\nother\n", encoding="utf-8")
            with patch.object(check, "SKILL", skill), patch.object(check, "LAST_GOOD", last), patch.object(check, "LOG", log):
                self.assertEqual(check.main([]), 0)
                skill.write_bytes(b"short")
                self.assertEqual(check.main([]), 1)
