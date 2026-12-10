"""OCTOP's deployed guard exposes only the two maintenance tools to the maintenance expert."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

path=Path(__file__).resolve().parents[1]/'deploy/octop_native_guard.py'
spec=importlib.util.spec_from_file_location('maintenance_guard_under_test',path)
guard=importlib.util.module_from_spec(spec)
with patch.dict('sys.modules',{'langchain.agents.middleware':SimpleNamespace(AgentMiddleware=object)}):
    spec.loader.exec_module(guard)


def state(*messages):
    return {'messages':[dict(role='user',content='执行ETF资料维护 market，北京时间10:00。'),*messages]}


def receipt(name,body):
    return dict(role='tool',name=guard.SERVER+'_'+name,content=body)


class MaintenanceGuard(unittest.TestCase):
    def test_maintenance_tools_are_prepare_and_status_only(self):
        self.assertEqual(len(guard.TOOLS),3)
        self.assertEqual(guard.MAINTENANCE_TOOLS,
                         frozenset({guard.SERVER+'_stock_etf_maintenance_prepare',guard.SERVER+'_stock_etf_maintenance_status'}))
        middleware=guard.StockNativeRoundsMiddleware()
        for operation in ('context','submit'):
            request=SimpleNamespace(state=state(),tool_call=dict(name=guard.SERVER+'_stock_etf_verification_'+operation,args={}))
            with self.assertRaisesRegex(RuntimeError,'TOOL_NOT_ALLOWED'):
                middleware._check_tool(request)
        request=SimpleNamespace(state=state(),tool_call=dict(name=guard.SERVER+'_stock_etf_maintenance_prepare',args=dict(mode='market')))
        middleware._check_tool(request)
        request.tool_call['args']=dict(mode='retry')
        with self.assertRaisesRegex(RuntimeError,'SLOT_MISMATCH'):
            middleware._check_tool(request)
        request.tool_call['args']=dict(mode='verify')
        with self.assertRaisesRegex(RuntimeError,'SLOT_MISMATCH'):
            middleware._check_tool(request)

    def test_completion_requires_the_original_task_terminal(self):
        middleware=guard.StockNativeRoundsMiddleware()
        done=receipt('stock_etf_maintenance_status',dict(state='PARTIAL',mode='market',run_id='market-job'))
        self.assertIsNone(middleware.after_agent(state(done),None))
        queued=receipt('stock_etf_maintenance_status',dict(state='RUNNING',mode='market',run_id='market-job'))
        with self.assertRaisesRegex(RuntimeError,'NOT_COMMITTED'):
            middleware.after_agent(state(queued),None)
        other=receipt('stock_etf_maintenance_status',dict(state='SUCCEEDED',mode='retry',run_id='retry-job'))
        with self.assertRaisesRegex(RuntimeError,'MAINTENANCE_NOT_COMMITTED'):
            middleware.after_agent(state(other),None)


if __name__ == '__main__':
    unittest.main()