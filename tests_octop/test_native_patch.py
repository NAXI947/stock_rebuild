"""Validate the scoped final configuration with OCTOP's real config classes."""
import ast
import asyncio
from contextlib import suppress
import inspect
import logging
from pathlib import Path
from threading import get_ident
from types import SimpleNamespace
import textwrap
import unittest
from unittest.mock import AsyncMock

from tools.prepare_octop_native_patch import CONFIG_INSERT, patch_task_lifecycle


class NativePatchTests(unittest.TestCase):
    def final_config(self, native):
        from octop_harness.config import HarnessAgentConfig
        from octop_harness.security.models import SecurityPolicy
        config = HarnessAgentConfig(system_prompt="original", model_retry_enabled=True)
        applied = SecurityPolicy().apply_to_config(config)
        namespace = dict(applied=applied, cfg={"stock_native_rounds": native}, row=SimpleNamespace(system_prompt="stable rules"))
        exec(textwrap.dedent(CONFIG_INSERT), namespace)
        return applied

    def test_native_controls_are_final_after_security_policy(self):
        applied = self.final_config(True)
        self.assertFalse(applied.model_retry_enabled)
        self.assertFalse(applied.bootstrap_enabled)
        self.assertFalse(applied.memory_enabled)
        self.assertFalse(applied.subagents_auto_load)
        self.assertFalse(applied.team_enabled)
        self.assertIn("task", applied.tools_disabled)
        self.assertEqual(applied.system_prompt, "stable rules")
        self.assertEqual(applied.tool_search_mode, "eager")

    def test_other_experts_keep_original_settings(self):
        applied = self.final_config(False)
        self.assertTrue(applied.model_retry_enabled)
        self.assertEqual(applied.system_prompt, "original")

    def test_generated_manager_drains_owned_tasks_and_merges_scans_on_the_loop(self):
        from octop.infra.agents.manager import AgentManager
        source = Path(inspect.getfile(AgentManager)).read_text(encoding="utf-8")
        self.run_lifecycle(source)

    @staticmethod
    def run_lifecycle(source):
        # Use the actual pinned manager's patched methods with no database or agent sessions.
        generated = ast.parse(patch_task_lifecycle(source))
        manager = next(cls for cls in generated.body if isinstance(cls, ast.ClassDef) and cls.name == "AgentManager")
        needed = {"_keep_task", "_forward_to_owner", "_sweep_bloated_stores", "schedule_store_reclaim", "shutdown"}
        manager.body = [method for method in manager.body if getattr(method, "name", None) in needed]
        log = logging.getLogger("test.stock.octop.patch")
        scope = {"asyncio": asyncio, "suppress": suppress, "logger": log}
        exec(compile(ast.Module(body=[manager], type_ignores=[]), "generated-manager", "exec"), scope)

        async def exercise():
            owner = get_ident()
            model = scope["AgentManager"]()
            model._stock_tasks = set()
            model._stock_loop = asyncio.get_running_loop()
            model._stock_stopping = False
            model._reclaim_pending = set()
            model._reclaim_task = model._harness_manager = model._reclaim_sweep_task = None
            model._host_models = SimpleNamespace(close=lambda: None)
            model._lock = asyncio.Lock()
            model.memory_slim = SimpleNamespace(close=AsyncMock())
            wake_threads = []
            model._ensure_reclaim_task = lambda: wake_threads.append(get_ident())
            def scan():
                if get_ident() == owner:
                    raise AssertionError("scan must run outside the owner thread")
                return ["disk"]
            model._queue_bloated_sqlite_stores = scan
            await model._sweep_bloated_stores()
            await asyncio.to_thread(model.schedule_store_reclaim, "foreign")
            await asyncio.sleep(0)
            assert model._reclaim_pending == {"foreign", "disk"} and wake_threads == [owner, owner]

            async def fail():
                raise ValueError("observed")
            task = model._keep_task(asyncio.create_task(fail(), name="deliberate-test-failure"))
            assert task in model._stock_tasks
            with unittest.TestCase().assertLogs(log, "ERROR"):
                await model.shutdown()
            assert not model._stock_tasks and task.done()
            model.memory_slim.close.assert_awaited_once()
        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
