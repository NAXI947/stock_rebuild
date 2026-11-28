# coding: gbk
"""QMT embedded Python smoke test. Run from the Backtest button on daily bars."""

SYMBOL = "510300.SH"
PAPER_ACCOUNT = "test"


def init(ctx):
    if not ctx.do_back_test:
        raise RuntimeError("Backtest mode required")
    ctx.start = "2026-11-23 00:00:00"
    ctx.end = "2026-11-27 23:59:59"
    ctx.capital = 50000
    ctx.set_universe([SYMBOL])
    download_history_data(SYMBOL, "1d", "20261120", "20261127")
    ctx.last_test_day = ""
    print("HERMES_BT start", SYMBOL)


def handlebar(ctx):
    if not ctx.do_back_test:
        return
    day = timetag_to_datetime(ctx.get_bar_timetag(ctx.barpos), "%Y%m%d")
    if ctx.last_test_day == day or not "20261123" <= day <= "20261127":
        return
    ctx.last_test_day = day
    size = {"20261124": 100, "20261126": -100}.get(day)
    if size:
        order_shares(SYMBOL, size, "LATEST", 0, ctx, PAPER_ACCOUNT)
        print("HERMES_BT intent", day, SYMBOL, size)
    positions = get_trade_detail_data(PAPER_ACCOUNT, "stock", "position")
    held = sum(p.m_nVolume for p in positions if p.m_strInstrumentID == "510300")
    print("HERMES_BT position", day, held)
    trades = get_trade_detail_data(PAPER_ACCOUNT, "stock", "deal")
    for trade in trades:
        if trade.m_strInstrumentID == "510300":
            print("HERMES_BT deal", trade.m_strTradeDate, trade.m_nVolume, trade.m_dPrice)
