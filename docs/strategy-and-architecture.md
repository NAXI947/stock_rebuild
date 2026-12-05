# Stock V4 现行策略与系统架构

隔离 QMT 演练沿用 v2.2 准入，独立持久化意图、预占和最终回执。执行方式开关、作用域和历史数据验收见[QMT 开发主文档](hermes_qmt_sftp.md)及[运行记录](qmt-development-log.md)。

基准日期 **2026-11-28（北京时间）**。执行服务器的 Stock API、worker 与 Web 镜像源码均为 `6abdfc62e352c03d5407f012ac16f3e0ec1ea230`。模拟盘阶段 3 已发布，当前账户启用 `hermes_signal_cycle_v2_2`、`v22-freeze-20261127`。现行参数取自执行容器及 PostgreSQL 账户快照，公式取自该提交。文档变更见[策略与架构变更记录](strategy-architecture-changelog.md)。

## 1. 策略版本与时间口径

| 项目 | 现行值或行为 |
| --- | --- |
| 自动模拟账户 | `MODEL_EVALUATION_RULE=hermes_signal_cycle_v2_2`，参考本金 `C=50,000.00` 元，多个 ETF 共用一个现金账本。 |
| 现行修订 | `MODEL_STRATEGY_REVISION_CONFIG.id = v22-freeze-20261127`，开仓订单绑定修订、费用规则和来源证据。 |
| 市场与 ETF | `REGIME_MODE=DUAL`，`ETF_REPRESENTATIVENESS_MODE=V3_ENFORCE`。五轮使用 OCTOP，研判事实协议 `scoped-facts-v2`。 |
| 新单成本 | `fee_rate=0.0001`，`minimum_fee=5.00`，`slippage_bps=1`。本次切换前已建立的周期沿用其 `GROSS` 费用快照。 |
| 时钟 | 交易日按沪深日历和 `Asia/Shanghai`。分别保留轮次计划时刻、事实观测时刻、实际可用时刻、报告发布时间、报价/盘口源时刻与处理时刻。回放的输入按当时已知事实冻结。 |
| 单位 | 金额为人民币元，数量为份，买入交易单位 100 份。公式中的涨跌幅、ATR、费率均为小数比例，例如 `0.025 = 2.5%`；1 bp 为 `0.0001`。 |

切换记录可通过 11 月 27 日的[构建](https://github.com/NAXI947/stock_rebuild/actions/runs/45997641174)和[审批](https://github.com/NAXI947/stock_rebuild/actions/runs/45999464731)追溯。历史 v2/v2.1 见[旧版退出规则](archive/hermes_signal_cycle_v2.md)。

## 2. 五轮研判与板块状态

### 2.1 冻结输入与发现顺序

1. OCTOP 在交易日 09:35、10:35、13:05、14:05、14:30 触发。调用 `stock_hermes_prepare` → `stock_hermes_status` → `stock_hermes_submit`，由应用冻结交易日、轮次、映射、快照和证据。计划时刻与报告实际发布时间各自保存。
2. 仅用观测时间为当日且不晚于截点、板块 ID 有效且涨跌幅可用的板块发现新方向。依次取涨幅前 4、强度前 4、再按涨幅排序补位，按首次出现去重，最多 8 个新方向。涨幅降序同分按板块 ID，强度降序同分先按涨幅、再按 ID。另合并活动方向和须跟踪方向。
3. 证据包含市场背景、板块涨跌及与前轮差异、上涨占比与涨幅中位数、成员覆盖、核心股、行情观测时间、催化及其反证。同期可比证据决定加强或减弱。普跌环境下优先看核心权重和广度的变化。单轮普跌仍可保留为减弱，明确主线结束才退潮。缺当轮行情用 `NOT_COVERED`，只有事件先行用 `EVENT_ONLY`，证据不足或冲突用 `UNKNOWN`。
4. 每个输入板块提交一个基础状态，引用该板块本轮 `evidence_refs` 和 `fact_refs`。数字及 ETF 事实由程序从冻结输入渲染。最多选 3 只当轮允许且关联该板块的 ETF，选了 ETF 的板块提交全轮唯一的正整数 `buy_priority`。先判断方向，再选择载体。`held_etfs` 用于持仓跟踪，已有仓位不进入新增开仓排位。非法或重复顺位排在有效顺位后，按已有提交顺序保留并写审计原因。顺位只决定买入先后，不决定能否买入；`priority-demotion-v1` 起，发布前的一致性复核会把未给顺位、缺研判理由、理由与结论矛盾或所选 ETF 载体全部偏弱的板块降到队尾，仍按原资格进入账户（见文末 2026-12-04 条目）。

入口为 [discovery.select_directions](../modules/strategy_hermes/stage2/discovery.py)、[OCTOP 轮次](../modules/strategy_hermes/stage2/native_rounds.py)、[冻结与排序](../modules/strategy_hermes/stage2/compact_research.py)及[现行 Skill](../skills/a-share-hotspot-scout/SKILL.md)。

### 2.2 状态如何进入账户

| 研判状态 | 账户方向 | 新开仓与主板块持仓 |
| --- | --- | --- |
| `NEW` / `STRENGTHEN` | `UP` | 显式 ETF 选择才可进入准入检查。非重复 `UP` 清空该主板块持仓的减弱日。 |
| `MAINTAIN` 或重复证据沿用 | `HOLD` 或沿用的有效方向 | 无新买入授权时继续等待。重复证据不产生新的加强次数，也不清空减弱日。 |
| `WEAKEN` | `WEAK` | 撤销该板块待买。首个不同减弱交易日且未减仓，申请减半。第二个不同减弱交易日申请清仓。 |
| `RETREAT` | `EXIT` | 从活动轮动链移除，撤销该板块待买，对关联持仓申请清仓。 |
| 缺席、未覆盖、事件先行或待核实 | 无新有效方向 | 保留可追溯的最后有效方向、持仓与弱日计数，价格风控仍独立判断。 |

连续观察次数与账户的不同减弱交易日分别计数。卖出只看持仓绑定的主板块，价位条件仍由程序独立执行。[轮动链](../modules/strategy_hermes/rotation_chain.py) · [报告到账户](../modules/strategy_hermes/stage2/v22_inputs.py) · [账户 report](../modules/strategy_hermes/account_v22.py)

## 3. ETF 代表性与准入公式

冻结策略 `etf-representativeness-v4` 和候选池 `candidate-pool-d4-v1`。冻结内容含映射/归属版本、参数摘要、板块成员、指数权重及资料截点。设 `S` 为冻结板块成员，`W` 为已核验的权重表，`w_i` 为小数权重：

```text
I = S ∩ keys(W)
E_known = Σ(i∈I) w_i
reverse_coverage = |I| / |S|                     # 完整口径且 S 非空
E_upper = E_known + (1 − Σ(i∈W) w_i)             # 部分权重、已证总量且成员完整
ADV_observed = Σ有效交易日最后一条累计成交额 / 有效日数
```

| 检查 | 生效边界及数据口径 |
| --- | --- |
| 权重完整 | 成员和权重均已核验完整时用实际暴露。`E=0` 确认不重合，`E<3%` 拒绝。`3%≤E<10%`、板块至少 10 个成员且只有 1 个正权重交集时拒绝单股跨界。 |
| 权重不全 | 用 `KNOWN_LOWER_BOUND` 标记已知下限。仅具备来源证明且已知总权重在 `(0,1]` 时计算上界；已证上界 `<3%` 时拒绝。 |
| 大板块 | `|S|≥300` 时须有已生效的产业归属或显式板块—指数关系。 |
| 入场暴露 | `E_known≥15%` 才可进入新开仓候选，恰好 15% 通过。低于门槛的观察资料继续保存。未激活候选池记 `CANDIDATE_POOL_NOT_ACTIVATED`。 |
| 活跃度 | 取交易日 T 之前最近 5 个已完成交易日。当日采集覆盖须达到 14:00，按产品取该日最后一条已存累计成交额。有效日数 `≥3` 且算术均值 `≥5,000,000` 元。日数不足 `TURNOVER_UNAVAILABLE`，均值不足 `LOW_TURNOVER_REJECTED`。基金规模、供应商历史 ADV 另存。 |
| 产品与价格 | 已核验的境内被动行业或主题 ETF，100 份交易单位，有已确认涨跌幅规则和有效参考价格。发布事务及待买成交再查现行准入，资料复核可暂停相应待买。退出继续依本周期规则。 |

例：已知权重合计 80%，交集已知权重 14%，证据允许时上界为 34%。入场用已知的 14%，所以该配对保留观察。成交额样本 `[400,500,600]` 万元均值为 500 万，其他条件满足时通过。

改暴露门槛时需同时核对候选池激活结构、冻结配对参数、发布投影和账户防线。改成交额需核对取样窗口、配对门禁、`published_event` 的有效日过滤和 `account_v22.report` 的数值检查。[配对门禁](../modules/strategy_hermes/stage2/etf_representativeness.py) · [采样与 ATR](../modules/strategy_hermes/stage2/etf_statistics.py) · [资料复核](../modules/strategy_hermes/stage2/entry_admission.py) · [ETF 专项说明](etf-v3.2.md)

## 4. 大盘档位与 ATR20

### 4.1 大盘档位 `DUAL`

使用开盘啦 107 已存的沪深 300 `SH000300` 与中证 1000 `SH000852` 日线，在交易日 T 使用上一交易日 T−1 结束的窗口。设每个指数最近 25 个收盘从旧到新为 `c[1..25]`，单日合计成交额为 `M[d]`：

```text
MA20_0 = mean(c[6..25])
MA20_5 = mean(c[1..20])
volume_ratio = mean(M[21..25]) / mean(M[6..25])
```

| 档位 | 条件 | 同时持仓与待买总数上限 L | 本金占用上限 r |
| --- | --- | ---: | ---: |
| `BULL_OFFENSE` | 双指数收盘均严格大于各自 `MA20_0`，双均线均严格大于各自 `MA20_5`，且量比 `≥1.10` | 5 | 90% |
| `BEAR_DEFENSE` | 双指数收盘均严格小于各自 `MA20_0`，且至少一条均线严格下行 **或** 量比 `≤0.90` | 2 | 40% |
| `RANGE_ROTATION` | 其余情况。任一指数缺最近交易日、少于 25 根有效日线或 20 日金额均值非正时也落入此档，并记录 `REGIME_FALLBACK_RANGE` | 3 | 70% |

`SH000001` 可被采集用于其他展示。档位公式只取上述两只指数。该档位在盘前用于持仓重算，也作为报告对应的分配档位。[market_regime.classify](../modules/strategy_hermes/stage2/market_regime.py) · [account_v22.CAPS](../modules/strategy_hermes/account_v22.py)

### 4.2 实测波动率与回退

设 `H_d,L_d,P_d` 分别为 ETF 日最高、最低和前收。每个交易日先把真实波幅除以前收，再平均：

```text
TR_ratio[d] = max(H_d − L_d, abs(H_d − P_d), abs(L_d − P_d)) / P_d
ATR20 = mean(TR_ratio[d] for d in 20 consecutive trading sessions)
```

只用报告交易日前已结束日线，行情需在该日 15:00 之后可用，且实际可用时刻不晚于所选 `known_at`。先尝试截至 T−1 的连续 20 日，再依次向前移 1、2 个交易日。任一窗口缺有效日则换窗，三窗均缺时 `atr20=null`，并记录覆盖和原因。每值保存至 6 位小数，并保存窗口、滞后、批次及可用时间。需检验历史报告时，后补数据的可用时点保留原值。

| 现行回退 A | 10% 涨跌幅 ETF | 20% 涨跌幅 ETF |
| --- | ---: | ---: |
| `BEAR_DEFENSE` | 0.0290 | 0.0406 |
| `RANGE_ROTATION` | 0.0350 | 0.0490 |
| `BULL_OFFENSE` | 0.0375 | 0.0525 |

入场偏价和四条退出率使用 `A=实测 ATR20`，缺失时使用当前档位与基金涨跌幅对应的上表。`atr` 保留实测值或空值，`effective_atr` 与 `atr_source=MEASURED/REGIME_DEFAULT` 保存实际使用口径。现行修订遇到缺实测且风险幅度超出 10%/20% 配置范围时，以 `SKIP_UNCONFIGURED_ATR_FALLBACK` 跳过。时间持有上限的 ATR 豁免用持仓绑定的实测 ATR 或 `time_exit_atr` 快照。已切换的旧持仓保持原入场快照口径。[atr_evidence](../modules/strategy_hermes/stage2/etf_statistics.py) · [effective_atr](../modules/strategy_hermes/ratchet_v22.py) · [切换维护入口](../tools/v22_cutover.py)

## 5. 买入资金、报价与成本

### 5.1 排队和预占

按报告有效 `buy_priority` 分配，同板块保留显式选择顺序。无效、缺失或被降级的顺位排在有效顺位之后，仍可在账户容量内买入。同一 ETF 按代码去重，取首次通过检查的配对。一个 ETF 同一时刻只允许一份活跃仓位或待买，既有持仓的退出单依其仓位。新报告取代未出单的旧排队候选，已预占的买单仍接受方向、资料和超时复核。

```text
U = Σ当前持仓 FIFO 批次剩余成本（含该周期适用的买入费）
R = Σ未完成待买预算
room = C × r − U − R
budget_raw = min(C × r / L, C × 0.25, room, cash − R)
budget = floor_to_cent(budget_raw)
```

当持仓数加待买数达到 `L`，或 `room<C×0.10`，或预算非正时停止分配。若已有待买可能释放额度，候补继续等；否则记 `SKIP_ACCOUNT_LIMIT`。空账户 50,000 元时三档单笔理论预算分别为弱势 10,000 元、震荡 11,666.66 元、强势 9,000 元，强势档把资金分到更多标的。取消或成交后重新分配。[account_v22.allocate/report](../modules/strategy_hermes/account_v22.py)

### 5.2 买入偏价和盘口

使用同轮冻结参考价 `P_ref`、本次判断有效 ATR `A` 与报价最新价 `P_last`：

```text
low  = P_ref × (1 − 0.25 × A)
high = P_ref × (1 + 0.35 × A)
通过当且仅当 low ≤ P_last ≤ high
spread = (ask1 − bid1) / ((ask1 + bid1) / 2)
```

价格带端点包含在内。偏价立即撤单 `SKIP_PRICE_DEVIATION`。例：`P_ref=10` 元，弱势 10% 产品缺 ATR 时 `A=0.0290`，区间为 `[9.9275,10.1015]`。实时波动率和盘口最好分开检验，防止把现价门槛当作成交价门槛。

必须是当日有效报价，报价观测时刻不早于下单时刻，成交需由覆盖该待单的盘口计划支持。`bid1>0`、`ask1>0`、`bid1≤ask1`、`spread≤0.0025`、`ask1_depth_cny≥20,000` 元且可交易。可交易但卖一为空且买一有效时取消 `SKIP_LIMIT_UP`。停牌、缺盘口、交叉盘、价差过大、卖一深度不足按 5 秒节拍，首次检查加 3 次，仍失败时 `SKIP_THIN_BOOK`。资料复核期间暂停撮合，14:55 起停止买入并释放预占。[账户 buy_quote](../modules/strategy_hermes/account_v22.py) · [行情监控](../modules/strategy_hermes/stage2/v22_monitor.py)

### 5.3 成交、手续费与损益

新 `NET` 单以卖一买、以买一卖。设 `s=0.0001`、`u=100`，`round_cent` 为人民币分四舍五入：

```text
P_buy = ask1 × (1 + s)              P_sell = bid1 × (1 − s)
amount = round_cent(shares × P_exec)
fee_for(total) = round_cent(max(total × 0.0001, 5.00))
buy_qty = 最大的 u 的非负整数倍，使 amount + fee_for(amount) ≤ budget
sell_fee_fill = fee_for(此前同单金额 + 本笔金额) − 此前同单已收费用
buy_cash_delta = −(amount + fee)
sell_cash_delta = amount − fee
realized_pnl_fill = amount − fee − allocated_FIFO_cost
```

买入费用计入批次成本。卖出按最早可卖批次扣减；部分批次按 `round_cent(剩余批次成本×本次取出份额/原剩余份额)`，吃完整批扣余下全部成本。单笔卖单分次成交只补累计费差，独立减仓单和清仓单分别计费。规则的风控成本 `pos.cost` 在买入时以卖一建档；账本经济成本使用含滑点及费用的 FIFO。历史 `GROSS` 周期沿用毛额和原费用绑定。提交写明费率版本及成交、触发时点。[共享模拟器](../modules/strategy_hermes/simulator.py) · [费用版本绑定与成交](../modules/strategy_hermes/account_v22.py)

## 6. 持仓风控、减仓和退出

### 6.1 可调退出参数

每组三元组依次为 `(ATR 倍数 m，下限 f，上限 c)`，公式 `line = min(c_eff, max(f, m×A))`。普通幅度 `c_eff=c`，仅实际涨跌幅规则为 20% 时 `c_eff=1.4×c`，下限和倍数沿用三元组。比率存储最多 12 位小数。

| 档位 | 硬止损 `stop` | 保本启动 `arm` | 目标减半 `target` | 移动回撤 `drawdown` | 高浮盈门槛 | 滞涨天数与收益线 | 持有上限 |
| --- | --- | --- | --- | --- | ---: | --- | ---: |
| 弱势 | (0.80, 2.0%, 3.8%) | (0.50, 1.8%, 2.8%) | (0.70, 2.2%, 3.5%) | (0.38, 1.2%, 2.0%) | 6% | 2 日且低于 1.0% | 3 日 |
| 震荡 | (0.90, 2.5%, 4.5%) | (0.55, 2.0%, 3.2%) | (0.80, 2.8%, 4.2%) | (0.45, 1.5%, 2.4%) | 8% | 3 日且低于 1.0% | 5 日 |
| 强势 | (1.00, 2.5%, 5.0%) | (0.65, 2.5%, 3.8%) | (1.00, 3.5%, 5.2%) | (0.55, 1.8%, 2.8%) | 10% | 4 日且低于 1.5% | 7 日 |

弱势 10% ETF 缺实测时用 `A=.0290`，四线为 `2.320% / 1.800% / 2.200% / 1.200%`。若 `cost=10`，初始硬止损为 `9.7680`。震荡 20% ETF 使用 `A=.0490` 时四线为 `4.410% / 2.695% / 3.920% / 2.205%`。六格和买价上下沿均有隔离测试。[ratchet_v22 参数与计算](../modules/strategy_hermes/ratchet_v22.py) · [六格边界测试](../tests/test_v22_fallback_table.py)

### 6.2 保护价的更新及触发优先级

```text
gain = last_price / cost − 1
stop_price = cost × (1 − stop)
peak = max(previous_peak, last_price)                              # 09:35 起
BE = max(previous_BE, cost × buffer)                              # gain ≥ arm
trail = max(previous_trail, peak × (1 − effective_drawdown))       # gain ≥ target 首次启用
effective_drawdown = drawdown × 0.75 if peak ≥ cost × (1 + high) else drawdown
```

普通 ETF 保本系数为 `1.005`，目标减半实际成交后至少 `1.006`；20% ETF 两处均用 `1.010`。移动保护启用后持续跟踪峰值。盘前新档位以持仓绑定的参数重算，`stop/arm/target/drawdown/high` 分别取新旧较小值，滞涨天数取较短、滞涨收益线取较大，持有上限取新档位值；硬止损价与已启用移动价取新旧较高值，同一交易日不重复重算。盘前保本价沿用，前后快照存入 `daily`。

| 时点 | 顺序与边界 |
| --- | --- |
| 开盘至 09:35 前 | 仅在 `last≤stop_price` 时触发 `STOP_LOSS_HIT`。 |
| 09:35 起 | 先更新峰值及保护，按 `BREAKEVEN_PROTECT` → `STOP_LOSS_HIT` → `TRAILING_TAKE_PROFIT` → 时间退出 → `TARGET_PROFIT_REDUCE` 比较。价位线以 `≤` 命中，目标触发以 `gain≥target`。 |
| 14:05 起 | `held_days` 为 `买入交易日 < d ≤ 当前交易日` 的交易日数。`held_days≥max_days` 时，若当日最近有效判断为非重复 `UP`，或浮盈达到持仓绑定的实测 ATR，则豁免该次持有上限；这一分支优先于滞涨。未到上限且达到滞涨天数、`gain < stagnant_return` 时退出。 |
| 报告触发 | 退潮 `AI_RETREAT` 全清，首弱 `AI_FIRST_WEAK_REDUCE` 减半，第二个弱交易日 `AI_WEAK_CROSS_DAY_2` 全清。已有待清仓单优先，新增全清可替换待减仓。 |

减仓量 `floor((全部剩余份额 / 2)/100)×100`，少于 100 份记录 `BELOW_TRADING_UNIT`。清仓使用全部余量，撮合取 `min(剩余目标,可卖批次数量)`。买入批次从下一交易日起可卖，T+1 等待保留 `WAIT_T1`，停牌或缺可用买一时保留等待。14:56:30 起不新建卖单，14:57 起不进行当日卖出撮合。[持仓 `on_price` 和重算](../modules/strategy_hermes/ratchet_v22.py) · [订单优先级与撮合](../modules/strategy_hermes/account_v22.py)

### 6.3 隔夜复核与禁买豁免

1. 隔夜全清先检查紧急跌幅：`last < prev_close×0.985` 或 `last < trigger_price×0.990` 直接放行卖出，继续检查 T+1、盘口及时间。隔夜目标减半从 09:40 看 `gain≥target×0.60`，达到才继续，否则撤单并取消移动保护线。
2. 现行修订的硬止损撤单条件须全部成立：报价观测不早于 09:35，处理时刻不晚于 09:40，09:35 轮已发布且有效方向为 `UP` 或 `HOLD`，`last≥cost`、`last≥trigger_price×1.02`，且 `last>VWAP`。`VWAP=累计成交额/累计成交份额`，需要五个正值字段并通过前收 `0.5–1.5` 倍及当日高低区间校验。未满足条件且处理时刻早于 09:40 继续等，09:40 整仍可撤单，逾时或已经撤过一次就放行。撤单后保护抬至 `max(原止损价,cost×0.995)`。
3. 发布前已建的旧周期使用原分支：09:35 起复核，缺早盘方向等到 09:50；止损撤单要求 `last≥cost×1.005`，同时满足触发价、VWAP 和方向条件。持仓周期通过自己的 `strategy_revision` 及费用快照决定运算。
4. 现行修订在触发硬止损即记录当日禁买。全清后禁买日更新为成交日。仅当前一交易日触发、当日全清、完整周期按绑定 `NET` 费用口径实现净损益 `≥0`、同一主板块之后出现新的非重复 `NEW` 或 `STRENGTHEN`、该报告显式选中同一 ETF、证据键与历史不同且 `清仓处理时刻 < 新证据时刻 ≤ 报告数据截点 ≤ 发布时间`，才允许豁免一次证据触发。常规队列、准入和盘口继续适用。阶段 3 前的 GROSS 持仓不具备这项 NET 豁免资格。[overnight/VWAP](../modules/strategy_hermes/ratchet_v22.py) · [禁买和豁免](../modules/strategy_hermes/account_v22.py) · [冻结规则测试](../tests/test_v22_freeze_rules.py)

### 6.4 风险异常与权益事件

- 行情连续失败达到环境配置 `HERMES_V22_FAILURE_THRESHOLD` 时暂停新开仓，当前使用默认 6，取消待买并清空候补，恢复后清零计数。14:45 后检查 14:30 轮是否失败，若单一弱日且当日报价低于成本，生成去重的复核提醒。
- 权益登记按股数冻结现金权益，实际到账计入现金。除息对价格基准减每份分红，拆分以份额乘比例、价格除比例调整持仓和待单；有小数份额需要有来源的结算数据。旧账从已保存回执重放或按批准的迁移流程处理。[risk_v22](../modules/strategy_hermes/risk_v22.py) · [切换工具](../tools/v22_cutover.py)

## 7. 手动回测、三日触达和盘后评分

| 模块 | 算法与公式入口 |
| --- | --- |
| 手动节点回测 | `stock-v4-manual-v1` 私有场景导入或已保存报价。独立资金、策略节点、交易日历、手数、T+1、费用和版本，历史修订可以重放。通用模块及节点算法见 [manual_portfolio](../modules/strategy_hermes/manual_portfolio.py) 和 [CLI](../modules/strategy_hermes/manual_backtest.py)。 |
| 三日触达 | `R=报告后第一个交易日开盘价`，用三个交易日非复权最高价。任一日 `high>R` 计触达（严格大于），百分比为 `100×触达/有效样本`。窗口未完成、缺交易日和缺价另计。实现 [three_day_touch.evaluate](../modules/strategy_hermes/three_day_touch.py)。 |
| LEFT/RIGHT | `left_v3.1.2_adj` / `right_v3.1.2_adj` 的特征使用复权价格。映射 `R(x,a,b)=100×clamp((x−a)/(b−a),0,1)`，条件项为 0 或 100，缺值沿链路保留空。LEFT 权重按洗盘、收敛、安全、阻力、均线状态、周线、相对强度为 `20/15/15/15/10/10/15%`。RIGHT 权重按趋势、斜率、阻力、安全、记忆、效率为 `20/15/20/15/15/15%`。结构筛选 `structure_watch_v2` 按自身条件和结构分排序。两侧评分只用于盘后参考。细项公式见 [v3.1.2 特征输入](../modules/strategy_hermes/stage2/left_right_features/model_inputs_v312.py)、[评分合成](../modules/strategy_hermes/stage2/left_right_features/scores.py) 与 [结构筛选](../modules/strategy_hermes/structure_screen.py)。 |
| 人工真实成交 | 已发生的人工登记与对账，使用独立账本和鉴权入口。[actual_trades](../modules/strategy_hermes/actual_trades.py) |

`structure_watch_v2` 两类观察共用以下门禁：六日双分均可用且质量 `≥0.60`，最新 RIGHT 趋势分 `≥80`、双侧安全分 `≥60`，RIGHT 两日净增默认 `≥3` 分且当日上升，趋势与斜率的两日加权贡献净改善。价格用完整的 20 日日线，20 日成交额中位 `≥2,000` 万元、当日 `≥3,000` 万元，最近 10 日复权因子相同，当日复权收盘上涨且在 MA20 上方、默认偏离最多 10%。整理后刚转强另需前 5 日高低比减一 `≤12%`、当日收盘处于前 5 日高价的 `98%–105%`。回踩后再转强另需前段 6 日高点至随后 4 日低点回撤 `2%–12%`，最近 5 日低点 `≥MA20×95%`。LEFT 参考分默认 70，用于软确认，其他软项包括成交量和波幅收敛。[结构筛选实现](../modules/strategy_hermes/structure_screen.py) · [评分特征公式](../modules/strategy_hermes/stage2/left_right_features/model_inputs.py)

## 8. 系统架构与数据流

```mermaid
flowchart LR
    Sources[TickFlow / 开盘啦 / Tushare / Findesk] --> Worker[Stock worker 与有界后台任务]
    OCTOP[OCTOP 五轮专家 / 新闻专家] <-->|准备 / 状态 / 提交| API[Stock API 与原生 MCP]
    Worker <-->|快照 / 轮次 / 模拟账本| PG[(PostgreSQL)]
    API <-->|冻结输入 / 报告查询| PG
    PG --> Outbox[Outbox 投递子进程]
    Outbox --> Redis[(Redis 投影)]
    Outbox --> Bridge[OCTOP/QQ 桥接]
    Redis --> API
    API <-->|保存结果 / WebSocket| Web[Nginx 与工作台]
```

| 组件 | 职责与故障边界 |
| --- | --- |
| Nginx / 工作台 | 提供静态资源并代理 API。大盘、轮动、回测、持仓、模拟订单和收益读已保存记录。页面刷新、GET、WebSocket 重连和历史回放复用结果。 |
| Stock API / 原生 MCP | `python -m modules.strategy_hermes.runtime api`。鉴权、OCTOP 轮次协议、工作台查询与队列提交。采集/QQ/调度在 API 容器关闭，由唯一 worker 处理。 |
| Stock worker | `python -m modules.strategy_hermes.runtime worker`。负责行情、调度、研判发布、自动模拟、维护和队列。复核报告只在工作台点击「生成报告」（`POST /api/v2/workspace/review-report`）后生成：API 在 `snapshot_state` 登记 `review_report_request`，worker 每 5 秒检查一次，把当时最新一份已发布报告写成 `runtime/tmp/worker/reports/latest-report.json`，不再按周一 16:00 定时生成。新闻窗口在独立的新闻线程里采集（自己的桥接连接和数据库锁），见[新闻窗口](news-pipeline.md)。正式 ETF 行情在交易时段按 5 秒节拍，深度计划只覆盖当时需要撮合的订单并冻结订单 ID，盘口单批最多 100 只。夜间、盘后、回测及供应商请求使用各自的任务容量和预算。 |
| PostgreSQL | 正式使用 `stock_v4_stage2` schema。`round_tasks` 管理轮次、任务状态与租约；`v22_accounts` 保存账户配置和账本，`v22_receipts` 保存事件 ID 和摘要，`v22_quotes` 保存有价证据。报告与关联账户变更、回执及待投递事件事务提交；市场快照和对应 Outbox 也事务保存。 |
| Outbox / Redis / QQ | Redis 投影由专门子进程消费已提交 Outbox，多次投递按幂等键及版本处理，保留投递/积压状态。QQ 通过受控 OCTOP 桥接投递，重试使用原通知。全市场行情读取和长维护任务与前台查询容量分离。 |
| 供应商 | TickFlow 提供 ETF 行情与盘口，开盘啦提供市场/板块快照及指数 K 线，Tushare 提供盘后和 ETF 日线、成分权重等资料，Findesk 补 IOPV。保留源时钟、原始回执和规范化快照，单项延迟及缺覆盖影响相应判断。共享传输默认请求 gzip 并在解压后按同一 4 MiB 上限校验；TickFlow 5 秒 ETF 行情与盘口由唯一 worker 复用一条空闲不超过 20 秒的连接，每次调用仍是一次物理请求，失败即丢弃连接、不隐式重试。 |
| 运行与发布 | 执行机通过 1Panel 的 `stock-system` 运行独立 Web/API/worker，OCTOP 独立运行。源码与文档在独立 Git 工作树，运行容器使用批准的镜像摘要。测试与生产分别持有自己的数据库、Redis、运行空间和通知配置。生产迁移当前为 `0027`。 |

一次轮次按 `round_tasks` 的日期、slot 和 `report_id` 定位，查报告中的映射版本、快照 ID、事实截点和候选，沿同 ID 的账户事件和接续订单核对盘口时钟、成交、FIFO 与等待原因。Redis 与 QQ 回执通过 `outbox.event_key` 及投影修订复核。事件同 ID 同摘要可重试，冲突要回滚。实体状态以 PostgreSQL 为准，Redis 补投读取已经提交的回执。[调度](octop-native-automation.md) · [写入事务](../modules/strategy_hermes/stage2/postgres.py) · [账本与重放](../modules/strategy_hermes/stage2/v22_replay.py) · [Outbox](../modules/strategy_hermes/stage2/outbox.py) · [Compose](../deploy/docker-compose.prod.yml)

## 9. 修改公式时的入口与验收

| 改动位置 | 同步核对的公式、行为与测试 |
| --- | --- |
| 板块判定、核心股与候选顺位 | Skill、`discovery.py`、`compact_research.py`、`rotation_chain.py`、报告投影。检查同分、无资料、重复证据、缺失/重复顺位和持仓排除。 |
| ETF 暴露、成交额和日线 | 配对冻结参数、激活版本、资料复核、`published_event` 与账户门槛。用缺资料及正好卡阈值的样本比较。 |
| 档位、入场及资金 | `market_regime.py`、`account_v22.py`、盘口适配和影子回放。覆盖两条价格带端点、深度、滑点、100 份取整及候补释放。 |
| ATR、退出和费用 | `ratchet_v22.py`、`etf_statistics.py`、`account_v22.py`、`simulator.py`、`tools/v22_cutover.py`。覆盖六格、T+1、09:35/09:40/14:05/14:55/14:56:30/14:57、已激活保护、历史 GROSS 和新 NET 的跨日退出。 |
| 文档与版本 | 先以相同冻结输入跑基线，再改参数并逐订单、成交、批次、现金、费用和原因码定位第一处分歧。报告期若历史输入缺盘口，记录缺口。用新版本保存规则快照及适用范围，并同步本说明、受影响的专项文档和[变更记录](strategy-architecture-changelog.md)。 |

从仓库根目录运行，详细依赖和隔离数据库见 [GitHub 验收工作流](../.github/workflows/verify-build.yml)：

```sh
python -B -m unittest discover -s tests -p 'test_engine_v22.py' -q
python -B -m unittest discover -s tests -p 'test_v22_*.py' -q
python -B -m unittest discover -s tests -p 'test_etf_representativeness.py' -q
python -B -m unittest discover -s tests -p 'test_market_regime.py' -q
python -B -m modules.strategy_hermes.runtime smoke --offline
python -B -m modules.strategy_hermes.stage2.v22_replay --env-file "$PRIVATE_TEST_ENV" --namespace "stock-v4:test:v22:formula-review" "$FROZEN_BUNDLE"
```

验收数据分为正式库只读复核、真实资料冻结回放、构造边界三类。11 月 28 日执行机复读确认账户使用已发布修订和费用，11 月 27 日五轮均为 `PUBLISHED`，账本 14 张订单、7 笔成交、2 个活仓，已登记配置迁移和持仓补刷回执。阶段 3 生效后的首个交易日新订单、次日复核和新 NET 周期仍待真实盘中事件验证。

### QMT 客户端演练接入

冻结 worker 将授权交给受限 SFTP。Windows 使用 SQLite 接管，独立测试账本可在注册时要求 QMT 内置模型先确认同一指令摘要，再由 Windows 按当前时钟执行纸面撮合。内置模型缺席时限制新增风险并按期收尾。2026-11-28 在客户端实测本地绑定文件读权限受限。[接口与验收入口](hermes_qmt_sftp.md)

Windows 操作员通过本机控制台开启、暂停或停止请求，当前 dry-run 在唯一纸面发送入口再次核验；后台独立跟踪在途子单。受管账户的服务端新授权按心跳中的 request_link_state 判断。[状态与并发边界](hermes_qmt_sftp.md#10-本地-pc-交易链路控制台)

调测桥接收到从减仓升级为清仓的信号时，先记录触发原因、事件时间和价格，并等原委托终态。收到终态后按该策略周期实际剩仓登记退出；晚到回报继续经过交易时段、次日复核和新盘口检查。启动恢复只处理同一持仓周期尚无后续退出的记录。对账窗口从独立纸面执行器读取委托与成交，与服务端已应用回执逐笔比较。差异锁定新开仓，并随对账序号保存。[调测修复与验收](hermes_qmt_sftp.md#12-清仓接续与委托对账)

### QMT 本地面板与执行机告警（2026-11-29）

本机账本对买入和持仓卖出分别保存开启时间。EXIT_ONLY 保留持仓退出；PAUSED 和 STOPPED 阻止新买卖。Windows 托盘和退出确认继续续租，确认退出后后台跟踪在途。只读的执行机观察进程按账户和转移序号记录心跳，经所选 QQ 通道报告状态回退和交易时段心跳中断。部署范围为隔离演练。详见[开发文档第 14 节](hermes_qmt_sftp.md)。

隔离 QMT dry-run 可使用 Windows SQLite 持久收件、本机 HTTP 模型读单和 SFTP 观察回执。实现与实测见 [开发文档第 18 节](hermes_qmt_sftp.md#184-收件演练开发与执行记录)。

收件演练账户可按 Windows 回执可见的心跳序号对账。适用范围为显式启用连续观察的独立 test/dry_run 账户，模型回执、终态检查及批量测量详见[开发文档第 18.6 节](hermes_qmt_sftp.md#186-连续快照消费与多笔买卖-dry-run2026-11-30)。

常驻模型可在一次放行的会话中自动领取隔离买卖指令。Windows SQLite 先记发送授权，QMT 定时器调用内置接口，回报经 SFTP 回执行机。正式策略使用原模拟后端，柜台单笔放行和验收进度见[开发文档第 18.8 节](hermes_qmt_sftp.md#188-常驻模型自动处理买卖2026-11-30)。

## 2026-11-30 首次实盘单笔验收入口

新增独立、默认未登记的首笔验收账本和执行机入口，Windows 在模型交易会话中先做鉴权只读采集。人工审核的同一份单笔条款绑定到两端，沿用原 SFTP、面板门禁、成交核对与本地持久化。本次只开通独立传输权限。12 月 1 日操作清单、运行命令和实测范围见[第 18.9 节](hermes_qmt_sftp.md#189-首笔实盘验证准备2026-11-30)。

首单可显式登记为按实时卖一限价买入，并绑定人工批准的价格上限、整手数量与单笔次数。若佣金待交割，登记独立的费用缓冲，成交回执标注估算，执行机按交割凭证校正。[首单约定与验收](hermes_qmt_sftp.md#1814-限价内按实时卖一验收费用待交割单2026-12-01北京时间)


## 2026-12-02 QMT 只读实盘持仓同步与三方对账

- **职责与隔离**：新增服务端只读持仓同步模块 `modules/strategy_hermes/qmt_position_sync.py` 与迁移 `modules/strategy_hermes/stage2/migrations/0022.sql`（表 `qmt_live_snapshots`），用于持久化标准格式实盘持仓快照、幂等回写策略白名单 ETF 实盘成交至 `actual_trades`，并在 Web「实盘记账」页提供「策略目标持仓 vs QMT 实盘持仓 vs 实盘账本」三方只读对账。生产自动策略继续使用 `sim` 模拟账户，`qmt_bridge/signal_bridge.py` 保持 `dry_run`（零自动下单）。
- **非策略持仓口径**：不在 `allowed_etfs` 白名单内的实盘持仓（如手工股票持仓）在 `qmt_position_sync.py` 与 `signal_bridge.py` 中统一归入 `non_strategy_positions`：仅只读展示、不参与策略差分化、不写入 `actual_trades`，且其市值从 `total_asset` 中扣除得到策略可用仓位基数 `strategy_asset_base = max(0, total_asset - non_strategy_market_value)`。
- **接口与只读约束**：`workspace_web.py` 提供 `GET/POST /api/v2/workspace/qmt-sync`、`GET/POST /api/v2/workspace/trades/fee-rules`、`POST /api/v2/workspace/trades/fee-adjust`，并在 `/api/v2/workspace/overview` 返回轻量 `qmt_summary`（仅读数据库持久化的 `qmt_live_snapshots`、`actual_trades`、`actual_fee_rules` 与策略周期快照，不直连外部，受暂停保护且单调时间戳写入）；同步 CLI 入口为 `python -m modules.strategy_hermes.qmt_position_sync`。
- **费率与对账核销（迁移 `0023.sql`）**：新增独立表 `actual_fee_rules` 存储各命名空间实盘 ETF 费率规则（默认佣金 `0.00025`、最低佣金 `0`、过户费率 `0`、ETF 卖出印花税率 `0`）。`qmt_position_sync` 通过 `actual_trades.record_from_sync` 对 `QMT_SYNC` 成交优先采信券商实扣佣金（`BROKER_ACTUAL`），否则按 `actual_fee_rules` 自动估算（`ESTIMATED`）；人工通过 `fee-adjust` 核销的费用标记为 `MANUAL_CONFIRMED`，后续同成交重复同步不会覆盖已核实费用。缺失历史买入导致的 FIFO 断链会标明 `MISSING_PRIOR_BUY` 并提供一键预填补录；休市时段按交易日历识别为 `MARKET_CLOSED`（而非“已过期”）。


## 2026-12-02 首页与回测工作台读取路径优化

- **报告轻量摘要投影（迁移 `0024.sql`）**：`events` 表存储的单条 `kind='report'` 完整载荷中，`input_meta`（约 90 MB）占 99.9% 以上，而工作台 `/api/v2/workspace/overview` 仅展示报告正文与 `rotation_window`（约 60 kB）。新增 `report_summaries` 独立表及 `events` 行级触发器 `sync_report_summary()`，在写入/更新/删除报告时自动同步剥离 `input_meta` 后的轻量 `body` 与 `rotation_window`，并按 `(ns, at DESC, id DESC)` 建索引；`workspace_web._report_rows` 优先读取 `report_summaries`，完全避开大字段 TOAST 解压和全表排序。
- **同事务连接与快照复用**：`workspace_archive.snapshot()` 在遍历活跃轮动方向时改为复用当前只读事务的 `BoundConnection(conn)`，消除 29 次额外数据库连接建立开销；`workspace_web._overview()` 将已生成的 `snapshot` 视图透传给 `qmt_position_sync.read_sync_summary(..., snapshot_view=view)`，避免在同一请求内重复计算一遍策略持仓投影。
- **前端请求去重**：`web/app.js` 在登录表单验证通过后调用 `navigate("overview", {reuseView: true})` 直接渲染已有视图；在 `OVERVIEW_REUSE_MS`（15 秒）窗口内切换至「回测工作台」及在「自动周期 / 手动组合」子标签和草稿编辑间切换时复用已获取的 `state.view`，仅保留「刷新账本」按钮强制拉取最新数据；WebSocket 连接建链收到的首个初始 `snapshot`（非 `reset` 且未跳过游标）不再额外重复触发 `/overview`。

## 2026-12-03 盘中研判前序读取优化与报告载荷去重瘦身

- **扩展 `report_summaries` 摘要表（迁移 `0025.sql`）**：`OctopAnalyst._prior()`、`entry_observation.read()` 与 `etf_statistics` 此前仍直接读取 `events.payload`；随着单条已发布报告的 `input_meta` 膨胀至约 90 MB（TOAST 压缩约 30 MB），`_prior()` 拉取最近 8 条报告在 PostgreSQL 20 秒 `statement_timeout` 下触发 `QueryCanceled`。迁移 `0025.sql` 在 `report_summaries` 新增 `market_evidence`、`market_scope`、`source_observed_at`、`recommended_etfs` 四个轻量投影字段，并同步更新 `sync_report_summary()` 触发器及历史回填；上述读取路径与 `outbox.py` 回退查询优先读取 `report_summaries`，彻底避开 `events` 大字段 TOAST 解压。
- **报告 `input_meta` 去重与观察类产品精简**：`worker.publish_round()` 不再将同一份 `etf_recommendations` 重复写入 `penetration` 键（`outbox.py` 与 `execution_units.py` 保留对历史 `penetration` 字段的兼容兜底）；同时通过 `compact_recommendations_for_storage()` 对 `entry_allowed=False` 且未入选、非 `CONFIRMED/PENDING/REJECTED` 的 `OBSERVE` 关联观察 ETF 剥离冗余的 `checks`、`execution_checks`、`matched`、`quality`、`reference_reasons`、`coverage` 等大字段，保留准入/已选/非观察项的完整逐项核验数据与回放必需字段。`web/app.js` 在 `product.checks` 为空时跳过空 `<details>` 节点渲染。

## 2026-12-03 TickFlow 行情传输压缩与连接复用

- **背景**：上游采集仍是唯一 worker 每 5 秒 `POST /v1/quotes`（`universes=["CN_ETF"]`，约 1648 只）批量拉取，结果写入共享 ETF 快照和 Redis `market:stream`，工作台经 `/api/v2/market/ws` 推送，其他模块只读共享快照。TickFlow 当前套餐 WebSocket 返回 `403 NO_WS_PERMISSION`，上游只能 REST 轮询。`api.tickflow.org` 经 Cloudflare 接入，执行机实测落在 HKG/SJC 节点；未压缩响应约 595 KB，传输 0.5–12 秒波动，超出 10 秒请求期限即记为 `CONNECTION_FAILED`（12-02 89 次、12-03 上午 90 次）。期间无 429。
- **压缩**：`stage2/http_json.py` 默认发送 `Accept-Encoding: gzip`，调用方可覆盖；`gzip`/`x-gzip` 在解压后仍按 `MAX_BYTES`（4 MiB）校验，截断、非法 gzip、未知编码分别返回 `INCOMPLETE_RESPONSE`、`INVALID_JSON`、`FIELD_MISMATCH`。TickFlow 全量 ETF 响应压缩后约 172 KB。
- **连接复用**：新增 `ProviderSession`，`v22_worker.TICKFLOW_SESSION` 供 5 秒 ETF 行情和按需盘口共用。会话加锁串行；连接空闲超过 20 秒、服务端要求关闭、请求失败或超时都会丢弃连接；不增加重试，一次调用仍只发一次请求。其余采集（Tushare、开盘啦、研判轮次批量）保持每次新建连接。
- **影响范围**：不改变行情字段、采样节拍、失败阈值、退避、预算计数和策略判定；仅降低传输耗时和失败率。

## 2026-12-04 开仓顺位一致性降级与研判输入精简（P0）

- **生效版本**：`priority-demotion-v1`，记录在报告 `input_meta.octop.buy_priority_guard_version`。之前冻结的报告不带此字段，按原顺位回放。
- **规则**：只对「新增」「加强」且有已选 ETF 的板块复核，结果只调整先后：
  - 板块级降级：未给 `buy_priority`（`PRIORITY_NOT_GIVEN`）；没有被采纳的 AI 研判理由（`RESEARCH_MISSING`）；理由陈述了修复性反弹、而非主线、中军回落、载体未同步、纯度偏低、执行资料未齐、明显领先、透支、分化等结论，前面带“未见”“没有”等否定词的除外（`RATIONALE_CONTRADICTION:<词>`）。
  - 载体提示：所选 ETF 的 `matched_weighted_ret` 与板块涨跌反向（`CARRIER_DIVERGENT`），或 `rising_exposure_share` 低于 0.5（`CARRIER_BREADTH_LOW`）。所选 ETF 全部有提示时，整个板块降级；只有部分有提示时只记录，不改顺位。事实缺失不提示。
  - 降级的板块按提交顺序排在有效顺位之后，`buy_priority_warnings` 记 `PRIORITY_DEMOTED:<原因>`，`buy_priority_demoted` 和 `buy_priority_carrier_notes` 保存明细。账户的准入、去重、容量和资金规则不变，降级板块仍可能买入。
- **研判输入**：
  - `research_sector_ids` 上限从 6 改为 10，排序依次为持仓、待买、有 `READY` ETF 的板块、活动方向。
  - READY 的 `instructions` 只发契约和技能 SHA-256，不再重复全文；全文是专家的系统提示，由 `tools/configure_octop_native.py` 安装并读回核验。
  - 轮次 prepare 默认不再查妙想（`HERMES_ROUND_MX_QUERY` 默认 `off`，设为 `on` 恢复旧行为），催化检索移到新闻窗口（P2）。
- **技能**：`skills/a-share-hotspot-scout/SKILL.md` 更新为整改版 r1.1，内容包括结论一致性、加强的三项条件、载体同步的四项条件，以及无新闻时不判退潮和事件先行；并写明“顺位只决定先后”。
- **影响**：已有订单、持仓、退出规则和历史回放不变。用 11-30 至 12-04 共 18 轮真实报告离线回放：41 个进入买入队列的板块全部保留；35 个会被降级，其中缺研判理由 29 个、理由矛盾 5 个、载体偏弱 1 个。由于同轮板块多数一并降级，只有 3 轮（均在 12-02）的前 3 名顺序发生变化。缺理由的板块以前大多不在 6 个研判名单内，r1.1 和扩到 10 个的名单上线后，这类降级预计减少。
- **代码**：`stage2/priority_guard.py`、`stage2/octop_analyst.py`、`stage2/compact_research.py`、`stage2/research_contract.py`、`stage2/native_rounds.py`、`web/app.js`；测试见 `tests/test_priority_guard.py`、`tests/test_native_configuration.py`、`tests/test_stage2_postgres.py`。

## 2026-12-04 候选记录与 T+1 校验（新闻驱动改造 P1）

- **目的**：验证 AI 的选择和买入顺位能否提高胜率，为 P3 的规则打分提供校准数据。
- **数据流**：
  - 收盘后，worker 维护线程把已发布报告投影到 `candidate_rounds` 和 `candidate_scores`，内容为「新增」「加强」板块中被选中、进入队列或可执行的 ETF。
  - 用 Tushare `fund_daily` 按交易日补齐日线，存入 `supplier_market_batches`。
  - 按 `touch-2.2-2.0-3d` 写入 `candidate_outcomes`。
- **口径**：参考价为报告冻结时的报价；T+1 起看 3 个交易日；先触达 +2.2% 或 −2.0% 的一边；同一根日线两边都触达，单列为同日双触。
- **影响范围**：不改变研判、下单、退出和发布路径；交易日只在 15:10 后运行。每个交易日新增 2 次 Tushare 请求。
- **说明**：[研判对比口径](candidate-validation.md)。代码见 `stage2/candidate_outcomes.py`、迁移 `0026.sql`、`workspace_web.py`、`runtime.py`、`web/app.js`、`web/index.html`。

## 2026-12-04 新闻窗口与板块新闻热度（新闻驱动改造 P2）

- **目的**：把新闻放回“选赛道”环节。先只记录和展示，用候选 ETF 的 T+1 结果验证新闻热度是否有用，再决定 P3 的权重。
- **数据流**：OCTOP 专家「热点新闻研判」在 08:50、09:28、10:28、12:58、13:58、14:23 调用 `stock_news_prepare(window)`；worker 新闻线程抓开盘啦 096（翻页）、095、097，按每日上限查妙想，预筛并按板块代码或 046 成员对应板块，冻结为 READY；专家按 `news-score-v1` 打分后 `stock_news_submit`；API 校验落库并按 `news-heat-v1` 计算 `sector_news_heat`。
- **公式**：`heat_pos = Σ w_rel × s × w_nov × 0.5^(交易分钟/120)`，`w_rel` 为 DIRECT 1.0 / STOCK 0.6 / QUERY 0.6 / AI 0.4，`w_nov` 为 F 1.0 / U 0.6 / S 0.1，隔夜新闻按 09:30 计时，午间按 13:00 计时。
- **影响范围**：研判、开仓顺位、下单和卖出均不读取新闻热度；不改变已有订单、持仓和历史回放。新增迁移 `0027.sql`；新闻数据保留 180 天。妙想系统自用每日硬上限 40 次。
- **说明**：[新闻窗口与板块新闻热度](news-pipeline.md)。

## 2026-12-04 规则引擎影子对照（新闻驱动改造 P3）

- 收盘后用每轮冻结输入和报告发布前最近一次新闻热度，按 `rule-engine-v1` 重算顺位草案，作为引擎 `RULE` 存入 `candidate_scores`，与 AI 候选同口径打标签。只用于「研判对比」页对照，不进入发布、下单和卖出。公式与阈值见[研判对比](candidate-validation.md)。

## 2026-12-04 新闻发现板块与时效指标（新闻驱动改造 F3 / P2 观察）

- 轮次准备时按当天最近一次已发布的新闻热度，记录至多 4 个价格发现未选中的新闻热点板块。默认 `shadow` 只记录；`STOCK_NEWS_DISCOVERY=on` 时加入研判板块（`market-discovery-v3`），改变 AI 和规则引擎看到的板块集合，但不改变准入、顺位规则、下单和卖出。
- 「研判对比」页计算新闻领先价格比例和盘前批价值。口径见[新闻窗口](news-pipeline.md)。
