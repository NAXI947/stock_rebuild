"""Prepare a reversible, image-pinned OCTOP native expert middleware overlay.

This command writes reviewable files only; it does not restart containers.
"""
import argparse
import ast
from hashlib import sha256
import json
from pathlib import Path

IMAGE_REF = "ghcr.io/tencentcloud/octop:1.0.2"
IMAGE_ID = "sha256:c15e792f405a5b5aca8f3625adcc11f3421e13f6d01da7217ea18e6f0b98553f"
SOURCE_SHA256 = "445669cd8286acd7533a18a0fc66e558d3b7bb65d7fe0cabe8a7cfa5ec52f8e0"
DELIVERY_SHA256 = "db237e17ae1212b935d3dd8b4fe6a123bc4152c171dd9c0fd0c73326ae8216a4"
WORKSPACE = "/data/.octop/stock-native-workspace"
ANCHOR = "        merged_tools: list[Any] = []\n"
INSERT = '''        # Stock V4: scoped native-round tool and completion boundary.
        if cfg.get("stock_native_rounds") is True:
            native_backend = cfg.get("backend") or {}
            if (not isinstance(native_backend, dict)
                    or native_backend.get("type") != "filesystem"
                    or native_backend.get("root_dir") not in (
                        "/data/.octop/stock-native-workspace",
                        "/data/stock-native-workspace",
                        "/data/stock-light-workspace",
                    )
                    or native_backend.get("virtual_mode") is not True):
                raise ValueError("Stock native rounds require the isolated filesystem backend")
            from octop.infra.agents.middleware.stock_native_rounds import StockNativeRoundsMiddleware, native_filesystem_middleware
            agent_middleware.append(native_filesystem_middleware(native_backend["root_dir"]))
            agent_middleware.append(StockNativeRoundsMiddleware())

        if row.agent_id == "my-stock":
            from octop.infra.agents.middleware.stock_qq_daily import StockQQDailyMiddleware
            agent_middleware.append(StockQQDailyMiddleware())

'''
STREAM_ANCHOR = "    async def stream(self, agent_id: str, request: dict[str, Any]) -> AsyncIterator[Any]:\n"
STREAM_INSERT = '''    async def stream(self, agent_id: str, request: dict[str, Any]) -> AsyncIterator[Any]:
        from octop.infra.agents.middleware.stock_qq_daily import qq_daily_scope
        with qq_daily_scope(agent_id, request.get("source"), request.get("thread_id")):
            async for chunk in self._stream_qq_scoped(agent_id, request):
                yield chunk

    async def _stream_qq_scoped(self, agent_id: str, request: dict[str, Any]) -> AsyncIterator[Any]:
'''
CALL_ANCHOR = "    async def call(self, agent_id: str, request: dict[str, Any]) -> dict[str, Any]:\n"
CALL_INSERT = '''    async def call(self, agent_id: str, request: dict[str, Any]) -> dict[str, Any]:
        from octop.infra.agents.middleware.stock_qq_daily import qq_daily_scope
        with qq_daily_scope(agent_id, request.get("source"), request.get("thread_id")):
            return await self._call_qq_scoped(agent_id, request)

    async def _call_qq_scoped(self, agent_id: str, request: dict[str, Any]) -> dict[str, Any]:
'''
CONFIG_ANCHOR = "        if applied.model_retry_enabled:\n"
CONFIG_INSERT = '''        if cfg.get("stock_native_rounds") is True:
            applied.system_prompt = row.system_prompt
            applied.bootstrap_enabled = False
            applied.memory = ()
            applied.memory_enabled = False
            applied.memory_extract_on_session_end = False
            applied.subagents_auto_load = False
            applied.team_enabled = False
            applied.tool_search_mode = "eager"
            applied.decision = None
            applied.model_retry_enabled = False
            applied.tools_disabled = frozenset(set(applied.tools_disabled) | {"task"})

'''
DELIVERY_ANCHOR = "    async def _deliver_agent(\n"
DELIVERY_INSERT = '''    async def _deliver_agent(self, command, session):
        if self._agent_manager.get_config(command.agent_id).get("stock_native_rounds") is True:
            from octop.infra.cron.stock_native_delivery import deliver_native_round
            return await deliver_native_round(self, command, session)
        return await self._deliver_agent_unscoped(command, session)

    async def _deliver_agent_unscoped(
'''


TASK_METHODS = '''    def _keep_task(self, task):
        self._stock_tasks.add(task)
        def finished(done):
            self._stock_tasks.discard(done)
            if not done.cancelled():
                failure = done.exception()
                if failure is not None:
                    logger.error("OCTOP task %s failed", done.get_name(), exc_info=failure)
        task.add_done_callback(finished)
        return task

    def _forward_to_owner(self, callback, *args):
        owner = self._stock_loop
        if owner is None:
            return False
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is owner:
            return False
        if not owner.is_closed():
            try:
                owner.call_soon_threadsafe(callback, *args)
            except RuntimeError:
                if not owner.is_closed():
                    raise
        return True

    async def _compact_without_abandoning_thread(self, agent_id):
        task = asyncio.create_task(asyncio.to_thread(self._compact_agent_database_sync, agent_id))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

'''


def patch_task_lifecycle(text):
    """Patch the reviewed manager without copying its other runtime or security logic."""
    changes = [
        ('        self._reclaim_pending: set[str] = set()', '''        self._stock_tasks: set[asyncio.Task] = set()
        self._stock_loop = None
        self._stock_stopping = False
        self._reclaim_pending: set[str] = set()'''),
        ('    async def boot(self) -> None:\n', TASK_METHODS + '''    async def boot(self) -> None:
        self._stock_loop = asyncio.get_running_loop()
        self._stock_stopping = False
'''),
        ('        self._reclaim_pending.clear()\n        reclaim_task', '''        self._stock_stopping = True
        self._reclaim_pending.clear()
        reclaim_task'''),
        ('        await self.memory_slim.close()', '''        while self._stock_tasks:
            await asyncio.gather(*tuple(self._stock_tasks), return_exceptions=True)
        await self.memory_slim.close()'''),
        ('''                asyncio.create_task(
                    self._complete_create_bootstrap(row),
                    name=f"bootstrap-agent-{agent_id}",
                )''', '''                self._keep_task(asyncio.create_task(
                    self._complete_create_bootstrap(row),
                    name=f"bootstrap-agent-{agent_id}",
                ))'''),
        ('''            asyncio.get_running_loop().create_task(
                self._sweep_bloated_stores(), name="store-reclaim-sweep"
            )''', '''            if self._stock_stopping:
                return
            if self._forward_to_owner(self.schedule_idle_reclaim_sweep):
                return
            self._keep_task(asyncio.get_running_loop().create_task(
                self._sweep_bloated_stores(), name="store-reclaim-sweep"
            ))'''),
        ('        self._reload_dirty.add(agent_id)', '''        if self._stock_stopping:
            return
        if self._forward_to_owner(self._schedule_reload, agent_id):
            return
        self._reload_dirty.add(agent_id)'''),
        ('        self._reclaim_pending.add(agent_id)\n        self._ensure_reclaim_task()', '''        if self._stock_stopping:
            return
        if self._forward_to_owner(self.schedule_store_reclaim, agent_id):
            return
        self._reclaim_pending.add(agent_id)
        self._ensure_reclaim_task()'''),
        ('        asyncio.create_task(self._reload_worker(agent_id), name=f"reload-agent-{agent_id}")',
         '        self._keep_task(asyncio.create_task(self._reload_worker(agent_id), name=f"reload-agent-{agent_id}"))'),
        ('    def _ensure_reclaim_task(self) -> None:\n', '''    def _ensure_reclaim_task(self) -> None:
        if self._stock_stopping:
            return
'''),
        ('        self._reclaim_task = loop.create_task(self._reclaim_pending_loop(), name="store-reclaim")',
         '        self._reclaim_task = self._keep_task(loop.create_task(self._reclaim_pending_loop(), name="store-reclaim"))'),
        ('        if queued:\n            self._ensure_reclaim_task()', '''        if queued and not self._stock_stopping:
            self._reclaim_pending.update(queued)
            self._ensure_reclaim_task()'''),
        ('    def _queue_bloated_sqlite_stores(self) -> int:', '    def _queue_bloated_sqlite_stores(self) -> list[str]:'),
        ('        queued = 0\n        for row in self._repos.agent_repo.list_all(include_disabled=True):',
         '        queued = []\n        for row in self._repos.agent_repo.list_all(include_disabled=True):'),
        ('            self._reclaim_pending.add(row.agent_id)\n            queued += 1', '            queued.append(row.agent_id)'),
    ]
    # 1.0.3 owns its sweep and joins it in shutdown. Preserve that join and
    # marshal all cross-thread scheduling onto the manager's loop.
    if "self._reclaim_sweep_task: asyncio.Task" in text:
        changes = [(old, new) for old, new in changes
                   if "_reclaim_pending.clear()" not in old and "_sweep_bloated_stores()" not in old
                   and "if queued:" not in old]
        changes.extend([
            ("        sweep = self._reclaim_sweep_task",
             "        self._stock_stopping = True\n        sweep = self._reclaim_sweep_task"),
            ("        current = self._reclaim_sweep_task",
             "        if self._stock_stopping or self._forward_to_owner(self.schedule_idle_reclaim_sweep):\n"
             "            return\n        current = self._reclaim_sweep_task"),
            ("            if queued:\n                self._ensure_reclaim_task()",
             "            if queued and not self._stock_stopping:\n"
             "                self._reclaim_pending.update(queued)\n                self._ensure_reclaim_task()"),
        ])
    compact = 'await asyncio.to_thread(self._compact_agent_database_sync, agent_id)'
    if text.count(compact) != 2:
        raise ValueError("OCTOP compact anchors changed")
    text = text.replace(compact, 'await self._compact_without_abandoning_thread(agent_id)')
    for old, new in changes:
        if text.count(old) != 1:
            raise ValueError("OCTOP task lifecycle anchor is not unique: " + old.splitlines()[0])
        text = text.replace(old, new)
    return text


def prepare(source, guard, output, image_ref, image_id, delivery_source=None):
    raw = source.read_bytes()
    if (image_ref, image_id, sha256(raw).hexdigest()) != (IMAGE_REF, IMAGE_ID, SOURCE_SHA256):
        raise ValueError("OCTOP image/source does not match the reviewed version")
    text = raw.decode("utf-8")
    if any(text.count(anchor) != 1 for anchor in (ANCHOR, CONFIG_ANCHOR, STREAM_ANCHOR, CALL_ANCHOR)):
        raise ValueError("OCTOP patch anchor is not unique")
    patched = patch_task_lifecycle(text).replace(ANCHOR, INSERT + ANCHOR)
    patched = patched.replace(CONFIG_ANCHOR, CONFIG_INSERT + CONFIG_ANCHOR)
    patched = patched.replace(STREAM_ANCHOR, STREAM_INSERT).replace(CALL_ANCHOR, CALL_INSERT)
    ast.parse(patched)
    guard_bytes = guard.read_bytes()
    ast.parse(guard_bytes.decode("utf-8"))
    daily_bytes = guard.with_name("octop_qq_daily.py").read_bytes()
    ast.parse(daily_bytes.decode("utf-8"))
    output.mkdir(parents=True, exist_ok=True)
    original = output / "manager.original.py"
    if original.exists() and original.read_bytes() != raw:
        raise ValueError("Existing OCTOP manager backup differs")
    original.write_bytes(raw)
    (output / "manager.py").write_bytes(patched.encode("utf-8"))
    (output / "stock_native_rounds.py").write_bytes(guard_bytes)
    (output / "stock_qq_daily.py").write_bytes(daily_bytes)
    manifest = dict(image_ref=image_ref, image_id=image_id, original_sha256=sha256(raw).hexdigest(),
                    manager_sha256=sha256(patched.encode()).hexdigest(),
                    guard_sha256=sha256(guard_bytes).hexdigest(),
                    daily_sha256=sha256(daily_bytes).hexdigest(),
                    manager_target="/app/src/octop/infra/agents/manager.py",
                    daily_target="/app/src/octop/infra/agents/middleware/stock_qq_daily.py",
                    guard_target="/app/src/octop/infra/agents/middleware/stock_native_rounds.py")
    if delivery_source is not None:
        delivery = delivery_source.read_bytes()
        if sha256(delivery).hexdigest() != DELIVERY_SHA256:
            raise ValueError("OCTOP cron delivery source does not match the reviewed version")
        text = delivery.decode("utf-8")
        if text.count(DELIVERY_ANCHOR) != 1:
            raise ValueError("OCTOP cron delivery patch anchor is not unique")
        patched_delivery = text.replace(DELIVERY_ANCHOR, DELIVERY_INSERT).encode()
        ast.parse(patched_delivery.decode())
        helper = guard.with_name("octop_native_delivery.py").read_bytes()
        ast.parse(helper.decode())
        original_delivery = output / "delivery.original.py"
        if original_delivery.exists() and original_delivery.read_bytes() != delivery:
            raise ValueError("Existing OCTOP delivery backup differs")
        original_delivery.write_bytes(delivery)
        (output / "delivery.py").write_bytes(patched_delivery)
        (output / "stock_native_delivery.py").write_bytes(helper)
        manifest.update(delivery_original_sha256=DELIVERY_SHA256,
                        delivery_sha256=sha256(patched_delivery).hexdigest(),
                        delivery_helper_sha256=sha256(helper).hexdigest(),
                        delivery_target="/app/src/octop/infra/cron/delivery.py",
                        delivery_helper_target="/app/src/octop/infra/cron/stock_native_delivery.py")
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manager-source", type=Path, required=True)
    parser.add_argument("--delivery-source", type=Path)
    parser.add_argument("--image-ref", required=True)
    parser.add_argument("--image-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    guard = Path(__file__).resolve().parents[1] / "deploy" / "octop_native_guard.py"
    print(json.dumps(prepare(args.manager_source, guard, args.output, args.image_ref, args.image_id,
                             args.delivery_source), indent=2))


if __name__ == "__main__":
    main()
