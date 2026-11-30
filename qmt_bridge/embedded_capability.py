#coding:gbk
"""QMT editor-only capability test. Never use a real account for test order calls."""
import time

# The saved model is dormant. Set the deadline only in a temporary editor run.
EDITOR_UNTIL = 0
TEST_ACCOUNT = 'HERMES_EDITOR_UNROUTED_91A2'
STRATEGY = 'HERMESCAP1130'
READ_ACCOUNT = ''
EDITOR_SIGNALS = False
SAMPLES = ((23, '159805.SZ', 1.040, 100, 'HC1130B'),
           (24, '159253.SZ', 1.098, 600, 'HC1130S'))
_started = False


def read_snapshot(account_id, source):
    for kind in ('ACCOUNT', 'POSITION', 'ORDER', 'DEAL'):
        try:
            rows = get_trade_detail_data(account_id, 'STOCK', kind)
            if rows is None:
                print('HC_QUERY', source, kind, 'NO_RESULT')
                continue
            matched = sum(1 for row in rows if getattr(row, 'm_strAccountID', None) == account_id)
            print('HC_QUERY', source, kind, len(rows), 'identity_matches', matched)
            if kind in ('ORDER', 'DEAL'):
                remarks = {sample[4] for sample in SAMPLES}
                seen = sum(1 for row in rows if getattr(row, 'm_strRemark', None) in remarks)
                print('HC_TEST_REMARKS', source, kind, seen)
        except Exception as exc:
            print('HC_QUERY_ERROR', source, kind, type(exc).__name__)


def init(C):
    global _started
    if _started or C.do_back_test or not (0 < EDITOR_UNTIL - time.time() <= 900):
        print('HC_DISABLED')
        return
    _started = True
    print('HC_BEGIN')
    for name, fn in (('passorder', lambda: passorder), ('cancel', lambda: cancel),
                     ('can_cancel_order', lambda: can_cancel_order),
                     ('get_trade_detail_data', lambda: get_trade_detail_data)):
        try:
            available = callable(fn())
        except NameError:
            available = False
        print('HC_ENTRY', name, available)
    try:
        selected = str(account or '').strip()
    except NameError:
        selected = ''
    read_id = READ_ACCOUNT or selected
    if read_id and read_id.isdigit():
        read_snapshot(read_id, 'selected')
    if selected or not EDITOR_SIGNALS:
        print('HC_READ_ONLY_END')
        return
    read_snapshot(TEST_ACCOUNT, 'unrouted')
    try:
        allowed = can_cancel_order('HERMES_NO_SUCH_ORDER', TEST_ACCOUNT, 'STOCK')
        print('HC_CAN_CANCEL', 'unrouted_missing_order', repr(allowed))
    except Exception as exc:
        print('HC_CAN_CANCEL_ERROR', type(exc).__name__)
    for op, symbol, price, qty, remark in SAMPLES:
        try:
            result = passorder(op, 1101, TEST_ACCOUNT, symbol, 11, price, qty,
                               STRATEGY, 2, remark, C)
            print('HC_CALL_RETURN', remark, op, symbol, qty, 'api_return', result if type(result) is int else type(result).__name__)
        except Exception as exc:
            print('HC_CALL_ERROR', remark, type(exc).__name__)
    print('HC_END')


def handlebar(C):
    pass
