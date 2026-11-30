import contextlib
import io
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from qmt_bridge import embedded_capability as model


class EditorTest(unittest.TestCase):
    def run_model(self, selected=None, window=150, backtest=False, repeat=False, signals=True):
        send = Mock()
        withdraw = Mock()
        details = Mock(return_value=[])
        with patch.multiple(
            model, create=True, account=selected, passorder=send, cancel=withdraw,
            can_cancel_order=Mock(return_value=False), get_trade_detail_data=details,
            EDITOR_UNTIL=int(time.time()) + window, EDITOR_SIGNALS=signals, _started=False,
        ), contextlib.redirect_stdout(io.StringIO()):
            ctx = SimpleNamespace(do_back_test=backtest)
            model.init(ctx)
            if repeat:
                model.init(ctx)
        withdraw.assert_not_called()
        return send, details

    def test_editor_calls_are_one_shot_and_never_target_the_read_account(self):
        with patch.object(model, 'READ_ACCOUNT', '000001'):
            send, details = self.run_model(repeat=True)
        self.assertEqual([(c.args[0], c.args[2], c.args[3], c.args[6]) for c in send.call_args_list], [
            (23, model.TEST_ACCOUNT, '159805.SZ', 100),
            (24, model.TEST_ACCOUNT, '159253.SZ', 600),
        ])
        self.assertIn('000001', [c.args[0] for c in details.call_args_list])

    def test_strategy_account_is_query_only(self):
        send, details = self.run_model(selected='000001')
        send.assert_not_called()
        self.assertEqual([c.args for c in details.call_args_list],
                         [('000001', 'STOCK', kind) for kind in ('ACCOUNT', 'POSITION', 'ORDER', 'DEAL')])

    def test_default_signal_switch_is_off(self):
        self.assertFalse(model.EDITOR_SIGNALS)
        send, details = self.run_model(signals=False)
        send.assert_not_called()
        details.assert_not_called()

    def test_inactive_paths(self):
        for params in ({'window': -1}, {'window': 905}, {'backtest': True}):
            with self.subTest(params=params):
                send, details = self.run_model(**params)
                send.assert_not_called()
                details.assert_not_called()
