"""QQ visual fields preserve saved facts, unknowns and simulation conditions."""
from copy import deepcopy
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from modules.strategy_hermes import account_v22
from modules.strategy_hermes.qq_templates import FIELDS, render_message
from modules.strategy_hermes.simulator import Calendar, moment
from modules.strategy_hermes.v22_views import qq_buy_plan, qq_orders_and_holdings
from modules.strategy_hermes.stage2.notifications import brief_sections, visual_brief_sections
from test_engine_v22 import DAYS, candidate, published, quote
from test_notifications import report, SID, ETF, STOCK


def fixture():
    entry = report()
    raw = json.loads(entry['raw'])
    raw['source_facts'] = {SID: {'breadth': dict(
        status='PARTIAL', member_count=40, observed_count=30, up=24, down=5, flat=1,
        coverage='.75', up_ratio='.8', median_return='.012',
        oldest_at='2026-11-13T14:30:12+08:00', newest_at='2026-11-13T14:30:18+08:00')}}
    entry['raw'] = json.dumps(raw)
    entry['input_meta'].update(source_observed_at='2026-11-13T14:30:18+08:00',
        market_scope=dict(board_count=20, board_counts=dict(up=10, down=5, flat=3, unknown=2),
                          etf_count=12, mapped_count=3, analyzed_count=1,
                          stock_quotes='AVAILABLE', iopv='UNAVAILABLE',
                          gainers=[dict(name='银行',return_ratio='.02')],
                          decliners=[dict(name='煤炭',return_ratio='-.03')]),
        stock_watchlist={SID:[STOCK]}, rotation_window=[dict(slot='14:05')],
        octop=dict(receipt={'status':'READY'}, market_evidence={SID:{'board_return_ratio':'.02'}},
                   research_explanations={SID:dict(rationale='当前上涨家数较多，但新增量能尚未确认。',
                       counter_evidence_status='NOT_CHECKED',
                       invalidation_condition='若上涨不足六成且中位数转负，则不能维持强势判断。',
                       key_unknown='成交增量与权重股承接尚待核实。')}))
    return entry


class QQPendingSell(TestCase):
    days = ["2026-11-25", "2026-11-26", "2026-11-27"]

    def setUp(self):
        dates = patch("test_engine_v22.DAYS", self.days)
        dates.start()
        self.addCleanup(dates.stop)
        self.state = account_v22.account("50000")
        self.calendar = Calendar(self.days)
        account_v22.report(self.state, published(day=1))
        account_v22.quote(self.state, quote(day=1), self.calendar)
        self.code = candidate(1)["etf"]
        self.lots = self.state["positions"][self.code]["book"]["lots"]
        self.report = published(day=1, hour="13:05:00")
        self.report.update(slot="13:05", choices=[])
        self.report["sectors"]["1"]["state"] = "WEAK"
        account_v22.report(self.state, self.report)
        self.order = self.state["orders"][-1]
        self.assertEqual((self.order["action"], self.order["remaining"]), ("REDUCE", 500))

    def sections(self, at=None):
        stamp = at or self.report["at"]
        before = deepcopy(self.state)
        orders, holdings = qq_orders_and_holdings(
            self.state, self.report["id"], None, moment(stamp), self.days
        )
        report = fixture()
        report["at"] = stamp
        fields = visual_brief_sections("13:05", report, orders, cycles=holdings)
        self.assertEqual(self.state, before)
        return fields["simulation"], fields["holdings"]

    def test_same_day_reduction_shows_first_sellable_date_in_node_and_holding(self):
        self.assertEqual(self.lots[0]["sellable_from"], "2026-11-27")
        for line in self.sections():
            self.assertIn("等待 T+1，11 月 27 日起可卖", line)

    def test_mixed_lots_can_sell_now_then_wait_for_the_partial_order_balance(self):
        new = self.lots[0]
        older = dict(new, bought_on="2026-11-25", sellable_from="2026-11-26",
                     remaining=200, basis="2000.00")
        new.update(remaining=800, basis="8000.00")
        self.lots.insert(0, older)
        for line in self.sections():
            self.assertIn("等待节点后新报价", line)
        observed = quote(day=1, hour="13:05:05")
        account_v22.quote(self.state, observed, self.calendar)
        self.assertEqual(self.state["fills"][-1]["quantity"], 200)
        self.assertEqual((self.order["state"], self.order["remaining"]), ("PENDING", 300))
        nodes, holding = self.sections(observed["at"])
        self.assertIn("减300份", nodes)
        self.assertIn("已部分减仓", holding)
        for line in (nodes, holding):
            self.assertIn("等待 T+1，11 月 27 日起可卖", line)

    def test_unlocked_overnight_order_shows_review_then_current_quote_block(self):
        self.order["last_block"] = "WAIT_T1"
        stamp = "2026-11-27T09:40:05+08:00"
        for line in self.sections(stamp):
            self.assertIn("等待隔夜复核", line)
        self.order.update(reviewed_day="2026-11-27", last_block="HALTED")
        for line in self.sections(stamp):
            self.assertIn("暂停交易", line)

    def test_unresolved_settlement_day_retains_calendar_wait(self):
        self.lots[0]["sellable_from"] = None
        for line in self.sections():
            self.assertIn("交易日历", line)
            self.assertNotIn("日起可卖", line)


class QQVisualReport(TestCase):
    def test_report_lists_the_allocated_buy_then_the_actual_fallback_queue(self):
        state = account_v22.account("50000")
        account_v22.report(state, published(1))
        event = published(4, hour="10:35:00")
        for sid in ("2", "4"):
            event["sectors"][sid].pop("buy_priority")
        event["sectors"]["3"]["buy_priority"] = 1
        event["sectors"]["1"]["buy_priority"] = 4
        account_v22.report(state, event)
        at = moment(event["at"])
        orders, holdings = qq_orders_and_holdings(state, event["id"], None, at, DAYS)
        fields = visual_brief_sections("10:35", fixture(), orders, cycles=holdings, buy_plan=qq_buy_plan(state, event["id"]))
        lines = fields["etf_candidates"].splitlines()
        self.assertEqual(len(lines), 3)
        for rank, (line, index) in enumerate(zip(lines, (3, 4, 2)), 1):
            self.assertIn(f"第{rank}顺位", line)
            self.assertIn(candidate(index)["etf"], line)
            self.assertIn("待买" if rank == 1 else "候补", line)
        self.assertIn(candidate(1)["etf"] + "（已有活动订单，跳过买入）", fields["etf_blocked"])
        text = render_message("research", fields)["text"]
        self.assertIn("待买 预占 10,000.00 元 [等待研判后的新报价]", text)
        self.assertIn("待买｜预占 10,000.00 元｜等待研判后的新报价", text)
        self.assertNotIn("买入0份", text)

    def test_pending_buy_uses_last_block_and_filled_buy_uses_the_account_fill(self):
        state = account_v22.account("50000")
        event = published(1)
        account_v22.report(state, event)
        order = state["orders"][0]
        order["last_block"] = "SPREAD_TOO_WIDE"
        at = moment(event["at"])
        def render():
            orders, holdings = qq_orders_and_holdings(state, event["id"], None, at, DAYS)
            return visual_brief_sections("09:35", fixture(), orders, cycles=holdings)
        fields = render()
        for section in ("simulation", "holdings"):
            self.assertIn("买卖价差超过0.25%，等待盘口复核", fields[section])
        account_v22.quote(state, quote(), Calendar(DAYS))
        at = moment(state["fills"][0]["at"])
        self.assertEqual(state["fills"][0]["quantity"], 1000)
        self.assertNotIn("target", order)
        self.assertIn("买入1000份 [已成交]", render()["simulation"])

    def test_manual_recovery_identifies_original_slot_fact_cutoff_and_real_publication(self):
        entry = fixture()
        entry['input_meta']['manual_recovery'] = dict(retry_of='failed-run',
            source_cutoff='2026-11-17T10:35:14+08:00', executed_at='2026-11-17T11:15:25+08:00',
            decision_hash='saved-decision-hash')
        original = deepcopy(entry)
        for render in (brief_sections, visual_brief_sections):
            fields = render('10:35', entry, [])
            self.assertIn('10:35轮·手动恢复', fields['title'])
            self.assertIn('事实截止 11-17 10:35:14', fields['clock'])
            self.assertIn('恢复发布 11-17 11:15:25', fields['clock'])
            self.assertNotIn('14:30:18', fields['clock'])
            self.assertNotIn('saved-decision-hash', str(fields))
        self.assertEqual(entry, original)

    def test_unknown_direction_shows_actual_gaps_without_changing_saved_signal(self):
        entry = fixture()
        entry['sectors'][SID].update(state='UNKNOWN', phase='UNKNOWN', label='待核实')
        raw = json.loads(entry['raw'])
        raw['sectors'][0]['risks'] = ['SECTOR_MEMBERS_UNAVAILABLE', 'STOCK_QUOTES_MISSING']
        entry['raw'] = json.dumps(raw)
        original = deepcopy(entry)
        boards = brief_sections('14:30', entry, [])['boards']
        self.assertIn('缺成分名单', boards)
        self.assertIn('缺个股行情', boards)
        self.assertNotIn('缺可比前序', boards)
        self.assertIn('本轮无新增/加强板块', visual_brief_sections('14:30', entry, [])['attention_boards'])
        self.assertEqual(entry, original)

    def test_read_only_rendering_keeps_old_fields_and_business_facts(self):
        entry=fixture(); original=deepcopy(entry)
        old=brief_sections('14:30',entry,[])
        fields=visual_brief_sections('14:30',entry,[])
        self.assertEqual(entry,original)
        self.assertEqual(brief_sections('14:30',entry,[]),old)
        self.assertEqual(set(fields),set(FIELDS['research'].split()))
        self.assertIn('14:30:18',fields['clock'])
        self.assertIn('（北京时间）',fields['clock'])
        self.assertIn('⚠️部分证据',fields['clock'])
        self.assertIn('🟢 银行 (加强×2)',fields['attention_boards'])

    def test_market_bar_uses_all_boards_including_flat_and_unknown(self):
        fields=visual_brief_sections('14:30',fixture(),[])
        self.assertIn('涨10/20 ▰▰▰▰▰▱▱▱▱▱',fields['market'])
        self.assertIn('跌5 (平3·未知2)',fields['market'])
        self.assertEqual(len(fields['market'].splitlines()),2)
        self.assertIn('🚀 领涨：银行 +2.00%\n💧 领跌：煤炭 -3.00%',fields['leaders'])

    def test_small_positive_ratio_may_round_to_zero_cells_without_losing_counts(self):
        entry=fixture()
        entry['input_meta']['market_scope'].update(board_count=243,board_counts=dict(up=10,down=233,flat=0,unknown=0))
        value=visual_brief_sections('14:30',entry,[])['market']
        self.assertIn('涨10/243 ▱▱▱▱▱▱▱▱▱▱ 跌233',value)

    def test_unknown_market_count_is_not_rendered_as_zero_or_a_valid_scale(self):
        entry=fixture()
        del entry['input_meta']['market_scope']['board_counts']['up']
        value=visual_brief_sections('14:30',entry,[])['market']
        self.assertIn('涨未知/20 待核实',value)
        self.assertNotIn('▱',value)
        entry['input_meta'].pop('market_scope')
        fields=visual_brief_sections('14:30',entry,[])
        self.assertEqual(fields['market'],'市场覆盖待核实')
        self.assertEqual(fields['regime'],'待核实')

    def test_partial_breadth_retains_observed_and_total_denominators_with_source_clock(self):
        card=visual_brief_sections('14:30',fixture(),[])['details'][0]
        self.assertEqual(len(card.splitlines()),4)
        self.assertIn('涨24/30 (▰▰▰▰▰▰▰▰▱▱ 80%)',card)
        self.assertIn('覆盖30/40(75%)',card)
        self.assertIn('中位+1.20%',card)
        self.assertIn('源14:30:12–14:30:18',card)
        self.assertNotIn('涨24/40',card)

    def test_unknown_breadth_and_counter_evidence_remain_unknown(self):
        entry=fixture();raw=json.loads(entry['raw'])
        raw['source_facts'][SID]['breadth'].update(status='UNKNOWN',up=None,coverage=None,up_ratio=None)
        entry['raw']=json.dumps(raw)
        card=visual_brief_sections('14:30',entry,[])['details'][0]
        self.assertIn('宽度 待核验',card)
        self.assertIn('⚡ 反证：待核实',card)
        self.assertNotIn('反证：暂无',card)
        self.assertNotIn('▱',card)

    def test_known_absence_and_found_counter_evidence_are_distinct(self):
        entry=fixture();meta=entry['input_meta']['octop']
        item=meta['research_explanations'][SID]
        item['counter_evidence_status']='NOT_FOUND'
        self.assertIn('⚡ 反证：暂无（已核实）',visual_brief_sections('14:30',entry,[])['details'][0])
        item.update(counter_evidence_status='FOUND',counter_evidence_refs=['stock-ref'])
        meta['research_explanation_evidence']={SID:{'stock-ref':dict(code=STOCK,return_ratio='-.021',observed_at='2026-11-13T14:29:01+08:00')}}
        card=visual_brief_sections('14:30',entry,[])['details'][0]
        self.assertIn('⚡ 反证：14:29 600000.SH -2.10%',card)
        self.assertNotIn('反证：暂无',card)

    def test_longer_than_twenty_characters_keeps_negation_and_invalidation_condition(self):
        entry=fixture();item=entry['input_meta']['octop']['research_explanations'][SID]
        self.assertGreater(len(item['invalidation_condition']),20)
        card=visual_brief_sections('14:30',entry,[])['details'][0]
        for key in ('rationale','invalidation_condition','key_unknown'):
            self.assertIn(item[key],card)

    def test_simulated_nodes_keep_t_plus_one_calendar_units_and_prior_marker(self):
        entry=fixture()
        orders=[(ETF,'REDUCE',500,'PENDING','2026-11-16T09:30:00+08:00',False),
                (ETF,'EXIT',500,'PENDING',None,True),
                (ETF,'BUY',50,'BELOW_TRADING_UNIT',entry['at'],True)]
        value=visual_brief_sections('14:30',entry,orders)['simulation']
        for part in ('转弱减500份 [等待 T+1，11 月 16 日起可卖]（前轮）','退潮清500份 [待交易日历]','买入50份 [低于最小单位]'):
            self.assertIn(part,value)
        self.assertNotIn('已成交',value)

    def test_v2_nodes_name_their_trigger_and_show_quote_exits_already_filled(self):
        entry=fixture()
        orders=[(ETF,'EXIT',0,'FILLED','2026-11-13T09:30:00+08:00',None,None,'STOP_LOSS_HIT','0.970',1000),
                (ETF,'REDUCE',500,'PENDING','2026-11-16T09:30:00+08:00',None,None,'TARGET_PROFIT_REDUCE','1.045',500),
                (ETF,'EXIT',500,'PENDING','2026-11-16T09:30:00+08:00',True,None,'AI_WEAK_CROSS_DAY_2','1.010',500),
                (ETF,'REDUCE',500,'PENDING','2026-11-16T09:30:00+08:00',False,None,None,None,500)]
        value=visual_brief_sections('14:30',entry,orders)['simulation']
        for part in ('止损清1000份 触发价0.970 [已成交]（报价触发）',
                     '目标止盈减500份 触发价1.045 [等待 T+1，11 月 16 日起可卖]（报价触发）',
                     '跨日转弱清500份 [等待 T+1，11 月 16 日起可卖]',
                     '转弱减500份 [等待 T+1，11 月 16 日起可卖]（前轮）'):
            self.assertIn(part,value)
        legacy='\n'.join(str(item) for item in brief_sections('14:30',entry,orders).values())
        self.assertIn('止损清1000份 触发价0.970，已成交（报价触发）',legacy)
        self.assertIn('首次转弱减仓 500 份，待 T+1（前轮）',legacy)

    def test_visual_etf_categories_keep_existing_representative_order_and_conditions(self):
        entry=fixture()
        entry['input_meta']['etf_recommendations']={'sectors':{SID:{
            'representatives':['512900.SH',ETF],
            'products':[dict(etf=ETF,recommendation_status='CONFIRMED',execution_status='PARTIAL',representative_current=True),
                        dict(etf='512900.SH',recommendation_status='CONFIRMED',execution_status='COMPLETE',representative_current=True),
                        dict(etf='510300.SH',recommendation_status='STATIC_ONLY',execution_status='UNKNOWN'),
                        dict(etf='512700.SH',recommendation_status='CONFIRMED',execution_status='FAILED')]}}}
        fields=visual_brief_sections('14:30',entry,[])
        self.assertLess(fields['etf_candidates'].index('512900.SH'),fields['etf_candidates'].index(ETF))
        self.assertIn('条件待核',fields['etf_candidates'])
        self.assertNotIn('510300.SH',fields['etf_candidates'])
        self.assertIn('512700.SH（交易条件未通过）',fields['etf_blocked'])
        self.assertNotIn('512700.SH',fields['etf_candidates'])

    def test_two_atomic_cards_and_omission_hint_cover_larger_report(self):
        entry=json.loads((Path(__file__).with_name('fixtures')/'qq_discovery_ten_boards.json').read_text())
        original=deepcopy(entry)
        fields=visual_brief_sections('14:30',entry,[])
        self.assertEqual(len(fields['details']),3)
        self.assertTrue(all(len(card.splitlines())==4 for card in fields['details'][:2]))
        self.assertEqual(fields['details'][-1],'⋯ 其余详见工作台报告')
        self.assertNotIn('维持', fields['attention_boards'])
        self.assertEqual(entry,original)

    def test_preview_uses_actual_saved_source_clock_without_activating_directions(self):
        entry=fixture();entry['at']='2026-11-13T16:00:00+08:00'
        fields=visual_brief_sections('14:30',entry,[],preview=True)
        self.assertIn('盘后试发',fields['title'])
        self.assertIn('快照 14:30:18 · 试发 16:00:00',fields['clock'])
        self.assertNotIn('active_directions', fields)
        self.assertEqual(fields['simulation'],'本次试发无节点')

    def test_held_risk_precedes_large_down_move_and_negative_board_is_not_green(self):
        entry=fixture();entry['input_meta']['market_scope']['iopv']='AVAILABLE'
        entry['sectors'][SID].update(state='WEAK', phase='WEAKEN', label='减弱')
        other = 'kaipanla:000001'
        raw = json.loads(entry['raw'])
        raw['sectors'].append({'sector_name': '芯片'})
        entry['raw'] = json.dumps(raw)
        entry['sectors'][other] = dict(row=1, state='UP', phase='STRENGTHEN', label='加强')
        entry['input_meta']['octop']['market_evidence'][other] = {'board_return_ratio': '-.015'}
        holding = dict(status='OPEN', reduced=True, etf=ETF, display_name='银行ETF', primary_sector=SID,
                       valuation=dict(unrealized='21'), book=dict(lots=[dict(basis='1000')]),
                       orders=[dict(status='FILLED', action='REDUCE')], elapsed_trade_days=2, exit_view=dict(sampled_at=entry['at'],
                           return_ratio='.021', peak_return_ratio='.045', max_days=5, breakeven_armed=True))
        fields = visual_brief_sections('14:30', entry, [], cycles=[holding], regime='BEAR_DEFENSE')
        self.assertEqual(fields['regime'], '弱势防御')
        self.assertIn('银行ETF｜已减半｜浮盈 +2.10%（峰 +4.50%）｜T+2/5｜保本已启用', fields['holdings'])
        self.assertIn('持仓主线', fields['risk_boards'].splitlines()[0])
        self.assertIn('芯片 (加强) -1.50%', fields['risk_boards'])
        self.assertNotIn('🟢', fields['attention_boards'])
        self.assertNotIn('iopv', fields)

    def test_reduction_waiting_for_t1_does_not_count_as_halved(self):
        entry = fixture()
        order = dict(status='PENDING', action='REDUCE', target=500, remaining=500,
                     eligible_at='2026-11-16T09:30:00+08:00')
        holding = dict(status='OPEN', reduced=True, etf=ETF, primary_sector=SID, orders=[order],
                       elapsed_trade_days=0, exit_view=dict(max_days=5),
                       valuation=dict(unrealized=None), book=dict(lots=[dict(basis='1000')]))
        fields = visual_brief_sections('14:30', entry, [], cycles=[holding])
        self.assertIn('满仓', fields['holdings'])
        self.assertIn('等待 T+1，11 月 16 日起可卖', fields['holdings'])
        self.assertNotIn('已减半', fields['holdings'])
        order['remaining'] = 200
        self.assertIn('已部分减仓', visual_brief_sections('14:30', entry, [], cycles=[holding])['holdings'])

    def test_waiting_exit_uses_latest_mark_not_the_trigger_sample(self):
        entry = fixture()
        order = dict(status='PENDING', action='EXIT', eligible_at='2026-11-16T09:30:00+08:00')
        holding = dict(status='WAIT_EXIT', etf=ETF, primary_sector=SID, orders=[order],
                       elapsed_trade_days=0, exit_view=dict(sampled_at=entry['at'], return_ratio='-.06',
                           peak_return_ratio='.01', max_days=5), valuation=dict(unrealized='-75'),
                       book=dict(lots=[dict(basis='1000')]))
        line = visual_brief_sections('14:30', entry, [], cycles=[holding])['holdings']
        self.assertIn('待平仓｜浮盈 -7.50%（峰 +1.00%）', line)
        self.assertIn('等待 T+1，11 月 16 日起可卖', line)
        holding['valuation']['unrealized'] = None
        holding['exit_view']['sampled_at'] = '2026-11-13T14:10:00+08:00'
        line = visual_brief_sections('14:30', entry, [], cycles=[holding])['holdings']
        self.assertIn('浮盈 14:10 策略样本 -6.00%', line)
        for outside_round in ('2026-11-12T14:10:00+08:00', '2026-11-13T14:59:00+08:00'):
            holding['exit_view']['sampled_at'] = outside_round
            line = visual_brief_sections('14:30', entry, [], cycles=[holding])['holdings']
            self.assertIn('浮盈 待核实', line)

    def test_program_fact_card_does_not_repeat_facts_as_qualitative_rationale(self):
        entry = fixture()
        explanation = entry['input_meta']['octop']['research_explanations'][SID]
        explanation.update(source='PROGRAM_FACTS', qualitative_rationale='',
                           rationale='涨12/20，目前无定性依据')
        card = visual_brief_sections('14:30', entry, [])['details'][0]
        self.assertIn('依据：见首行已核验事实', card)
        self.assertNotIn(explanation['rationale'], card)

class CompactResearch(TestCase):
    def test_all_restrictions_and_multiple_causes_survive(self):
        entries = [("159326.SZ", "WEAK_QUOTE_UNAVAILABLE"), ("588200.SH", "WEAK_QUOTE_UNAVAILABLE"),
                   ("159796.SZ", "WEAK_T0_LOCKED"), ("159766.SZ", "CHASE_DAY_HIGH"),
                   ("159766.SZ", "INTRADAY_SYS_RISK"), ("510001.SH", "UNKNOWN_NEW")]
        state = dict(orders=[], queue=[], positions={}, audit=[
            dict(event="r", etf=code, reason="SKIP_" + reason) for code, reason in entries])
        fields = visual_brief_sections("14:30", fixture(), [], buy_plan=qq_buy_plan(state, "r"))
        text = render_message("research", fields)["text"]
        for code, _ in entries:
            self.assertIn(code, text)
        for label in ("T+1限制卖出", "盘中最高涨幅", "市场风险过高", "原因待核实"):
            self.assertIn(label, text)
        self.assertEqual(text.count("行情不可用"), 1)
        for tag in ("📋【模拟交易】", "💼【持仓与待买】", "⛔【交易限制】", "📊【大盘】",
                    "⚠️ 行情不可用", "🔒 159796.SZ", "🚫 159766.SZ", "📈 领涨", "📉 领跌"):
            self.assertIn(tag, text)
        for wrong in ("SKIP_", "跳过买入", "核心明细", "板块关联"):
            self.assertNotIn(wrong, text)

    def test_quote_diagnosis_keeps_original_decision(self):
        from modules.strategy_hermes.ratchet_v22 import weak_confirmation
        for paused, issue in [(True, "PAUSED"), (False, "MISSING")]:
            diagnostics = {}
            result = weak_confirmation(None, fixture()["at"], paused=paused, diagnostics=diagnostics)
            self.assertEqual(result, "SKIP_WEAK_QUOTE_UNAVAILABLE")
            self.assertEqual(diagnostics["quote_issue"], issue)
