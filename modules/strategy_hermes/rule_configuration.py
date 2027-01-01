"""Shared navigation contract for research, management and offline reconciliation.

No account mutation or supplier access. Editors keep their existing versioned APIs.
Every tracked rule must have an explicit owner, including immutable research rules.
"""
from copy import deepcopy


def target(editor="fixed", group=None, note=None, fields=()):
    return dict(editor=editor, group=group, note=note, fields=list(fields))


FIXED = "固定执行规则，调整需发布策略版本；历史订单与研究样本保留原规则。"
RESEARCH = "v1.4 冻结研究指标，调整需发布新的研究版本。流水线开关控制整个阶段。"
ETF = {
    "RED_EARLY_BLOCK": target(note="全五轮红灯禁买，采用共享风险灯规则。"),
    "RED_LATE_LIVE_SKIP": target(note="v224 及以前的历史对照；v225 起并入全五轮红灯禁买。"),
    "RED_OVERLAY_SELL": target("policy", "red_overlay"),
    "LIMIT_RANGE_ROTATION": target("policy", "caps.RANGE_ROTATION"),
    "LIMIT_BEAR_DEFENSE": target("policy", "caps.BEAR_DEFENSE"),
    "LIMIT_BULL_OFFENSE": target("policy", "caps.BULL_OFFENSE"),
    "RANGE_NON_BULLISH_DAILY": target("policy", "range_ma20"),
    "CHASE_DAY_GAIN": target("policy", "chase_guard.max_day_gain"),
    "CHASE_DAY_HIGH": target("policy", "chase_guard.max_day_high_gain"),
    "PRE_ADMISSION_UNREADY": target(note="产品准入固定；配对与产品资料在 ETF 映射与白名单维护。"),
    "PRIORITY_DEMOTION_UNFILLED": target(note="历史顺位降级诊断；现行硬拦截见顺位一致性硬拦截规则。"),
    "PRIORITY_DEMOTION_BLOCK": target("policy", "priority_guard", fields=(
        "enabled", "hard_block_reasons", "strict_block_regimes", "strict_block_slots")),
    "SKIP_ADD_EXTREME_PANIC": target("policy", "staged_entry", fields=(
        "dip_exempt_normal_red", "extreme_panic_up_ratio", "extreme_panic_limit_down")),
    "T0_CLOSE_RECOVERED_CANCELLED": target("policy", "stop_recovery", fields=(
        "t0_close_unlock", "close_unlock_require_vwap", "close_unlock_buffer")),
    "SUPERSEDED_BY_STAGED_ADD": target("policy", "staged_entry",
        "摊薄后按重算止损线自动撤单。这里可调整触发该流程的分批建仓条件。"),
    "SECTOR_LOWER_RANK": target(),
    "SKIP_ACTIVE_OR_SECTOR": target(),
    "STOP_COOLDOWN_TODAY": target("policy", "cooldown"),
    "DATA_AND_FEED_SAFETY": target(),
    "PRICE_DEVIATION_CANCEL": target("policy", "band"),
    "THIN_BOOK_CANCEL": target(),
    "LIMIT_UP_OR_CUTOFF_CANCEL": target(),
    "WEAK_CONFIRMATION_HOLD": target("policy", "weak"),
    "T0_LOCK_WEAK_HOLD": target(note="T+1 交收约束由执行规则校验。"),
    "LIVE_LINK_AND_FUSE_SKIP": target(note="链路连接、急停和本地保险丝在 Windows QMT 控制台管理。"),
    "ENTRY_ANCHOR_CAP": target("policy", "entry_guard", note="早盘与盘中封顶独立配置，禁止自动随延迟切档；封顶与等待须配套。", fields=("anchor_cap",)),
    "ENTRY_WAIT_RECOVERY": target("policy", "entry_guard", note="超价等待绝对截止与独立新盘口确认帧数，与首仓封顶配套。", fields=("wait_recovery",)),
    "ENTRY_HIGH_VWAP": target("policy", "entry_guard", note="首期仅允许观察（SHADOW），禁止服务端开启执行模式。", fields=("high_vwap",)),
    "ENTRY_PULSE_SUPPORT": target("policy", "entry_guard", note="首期仅允许观察（SHADOW），数值门限待校准。", fields=("pulse_support",)),
    "FOLLOW_BASE_POSITION": target("fixed", note="由实盘跟单版本控制，禁止通过买点开关、历史参数或影子配置关闭底仓与数量保护。"),
    "FOLLOW_TRANCHE_LIMIT": target("fixed", note="由实盘跟单版本控制，独立第二笔授权上限，不结转首仓部分成交缺口。"),
    "FOLLOW_CANCEL_PENDING": target("fixed", note="由实盘跟单版本控制，撤单在途持久化挂起并等待终态回执重审。"),
}
STOCK = {
    "STK_OUT_OF_SCOPE": target(),
    "STK_ST_OR_HALTED": target(),
    "STK_STATUS_OR_PRICE_LIMIT_GAP": target(),
    "STK_ADV5_LIQUIDITY": target(fields=("adv5_min_cny",)),
    "STK_CHASE_GAIN_HARD": target(fields=("mainboard_chase_gain", "growth_chase_gain")),
    "STK_AT_LIMIT_UP_FROZEN": target(),
    "STK_QUOTE_STALE_OR_INVALID": target(fields=("max_quote_age_seconds", "max_stock_etf_skew_seconds")),
    "STK_CHASE_SOFT_PENALTY": target(fields=("mainboard_soft_pen_gain", "growth_soft_pen_gain", "soft_penalty_points")),
    "STK_P2_LIMIT_LOCKED_OR_POLICY": target(),
    "STK_P2_CHASE_GUARD": target(fields=("mainboard_chase_gain", "growth_chase_gain")),
    "STK_P2_THIN_OR_NO_ASK": target(),
    "STK_P2_DATA_OR_TIMING_FAULT": target(fields=("sampling_window_seconds", "max_receive_latency_seconds", "max_quote_book_skew_seconds", "max_pair_source_skew_seconds")),
    "STK_R2_FALLBACK_SWITCH": target(fields=("r2_reasons",)),
    "STK_EXIT_STOP_AND_TRAIL": target("stock-exit"),
    "STK_EXIT_LIMIT_DOWN_BLOCK": target(note="跌停不可成交、T+3 截断属于固定成交与评估规则。止盈止损数值在个股动态退出规则修改。"),
}


def catalog(scope):
    if scope == "etf":
        from .restriction_impacts import CATALOG
        from .stage2 import rule_engine
        mapping = ETF
    elif scope == "stock":
        from modules.stock_penetration.rule_tracking import CATALOG
        from modules.stock_penetration.dual_rank import entry_policy
        entry = entry_policy()
        mapping = STOCK
    else:
        raise ValueError("INVALID_RULE_SCOPE")
    rows = []
    for rule in CATALOG:
        config = deepcopy(mapping[rule["rule_id"]])
        if config["editor"] == "fixed" and not config["note"]:
            config["note"] = RESEARCH if scope == "stock" else FIXED
        rows.append(dict(rule, scope=scope, config=config, tracked=True))
    extra = (
        [("ETF_EXIT_THRESHOLDS", "止盈止损与持有期限", "退出门限", "按大盘三档设置 ATR 倍数、上下限、滞涨与持有天数。", target("etf-exit")),
         ("ETF_STAGED_ENTRY", "两批建仓与低位企稳加仓", "入场与恢复", "首批比例、第二批确认、企稳窗口及恐慌门禁。", target("policy", "staged_entry")),
         ("ETF_MORNING_GATE", "早盘成交时间门控", "入场与恢复", "开关与最早成交时间。", target("policy", "priority_guard", fields=(
             "morning_enabled", "morning_fill_after"))),
         ("ETF_OVERNIGHT_REVIEW", "隔夜止损复核与保护线", "入场与恢复", "隔夜复核模式、截止时间、撤单缓冲和保护线。", target("policy", "stop_recovery", fields=(
             "overnight_review_mode", "overnight_review_deadline", "overnight_cancel_buffer",
             "overnight_floor_cost_ratio", "overnight_floor_stop_buffer"))),
         ("ETF_AI_RESEARCH", "旧规则 · AI 研判（实盘现行）", "研究策略", "OCTOP 五轮研判，按冻结事实选择板块方向及 ETF；交易风控见本目录各规则。", target(note="研判逻辑由 OCTOP 技能版本管理。交易参数在本目录对应规则调整。")),
         ("ETF_RULE_RESEARCH", "新规则 · 规则打分（影子）", "研究策略", "使用旧规则同轮冻结事实进行收盘后打分对照。", target(note="影子打分算法按代码版本发布，指标权重保持冻结。")),
         ("ETF_FULL_POLICY", "全部 ETF 交易参数", "联合调整", "跨规则编辑与组合重放，可同时调整多组指标。", target("policy")),
         ("NEWS_DISCOVERY", "新闻驱动方向发现", "运行模块", "控制新闻方向发现关闭、影子或纳入方向池。", target("module", "news_discovery"))]
        if scope == "etf" else
        [("STK_ENTRY_THRESHOLDS", "个股准入门限", "个股交易规则",
          f"熊市防守档独立检查母基截点涨幅、截至截点最高涨幅、决策实时涨幅。任一达到 {entry['main']}% 即拦截，"
          f"{' 和 '.join(cap+'%' for cap in entry['observers'])} 仅作模拟对照。无需母基成交。",
          target(note=f"准入版本 {entry['version']} 随代码发布。对照账户独立记账，不修改 ETF 参数。")),
         ("STK_TRACK_PURE", "纯穿透首选", "个股交易规则", "按连续两帧较低的 E 排序，动态退出使用个股门限。", target(fields=("weights", "top_n"))),
         ("STK_TRACK_FUSED", "融合榜首选", "个股交易规则", "E 同样须达标，按连续两帧较低的 70% E + 30% RIGHT 排序。", target(fields=("weights", "top_n"))),
         ("STK_PIPELINE", "个股穿透流水线", "运行模块", "P1 候选门禁、P2 盘口采样、P3 固定评估及退出回放。", target("module", "stock_penetration")),
         ("STK_DUAL", "双账户实验", "运行模块", "实验批次、观察、模拟交易与清退；保留持仓和在途约束。", target("module", "stock_dual"))]
    )
    for rule_id, name, category, condition, config in extra:
        if config["editor"] == "fixed" and not config["note"]:
            config["note"] = RESEARCH
        rows.append(dict(rule_id=rule_id, name=name, category="CONFIG_"+category,
                         category_label=category, condition=condition, scope=scope, config=config, tracked=False))
    if scope == "etf":
        shadow = next(row for row in rows if row["rule_id"] == "ETF_RULE_RESEARCH")
        shadow["metrics"] = dict(version=rule_engine.VERSION, **deepcopy(rule_engine.PARAMS))
    return dict(scope=scope, rules=rows, version="rule-configuration-1")


def workbook_rows():
    editors = {"policy": "可调参数", "etf-exit": "ETF 门限", "stock-exit": "个股门限",
               "module": "模块开关", "fixed": "固定规则"}
    return [["ETF" if scope == "etf" else "个股", r["rule_id"], r["name"], r["category_label"], editors[r["config"]["editor"]],
             r["config"]["group"], r["config"]["note"],
             "#rules/"+scope+"/"+r["rule_id"]]
            for scope in ("etf", "stock") for r in catalog(scope)["rules"]]
