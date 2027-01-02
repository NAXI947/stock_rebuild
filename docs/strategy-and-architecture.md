# 板块穿透 ETF 实盘策略 v1.4（现行策略与系统架构）

**实盘 v1.4** 基于 `feature/strategy-policy-v11`（`0f2c631`，迁移 `0034`）演进，引入策略修订 **`v226-20261229`**：
1. **顺位硬拦截与早盘门控**：全局硬拦 `PRIORITY_NOT_GIVEN`、`RATIONALE_CONTRADICTION`、`CARRIER_DIVERGENT`；`BEAR_DEFENSE` 与 `09:35` 轮次严格拦截所有 `PRIORITY_DEMOTED:*` 及 `BUY_PRIORITY_FALLBACK`；`09:35` 买单成交延迟至 `09:41:15`（完整保留 `09:30–09:40` 红灯 B 条件盲区）；弱势档禁追高收紧至涨幅 `1.8%` / 日内最高 `2.0%`。
2. **弱势档两批分批建仓（`50% + 50%`）**：`BEAR_DEFENSE` 将单笔预算拆分为首仓 `50%` + 加仓预占 `50%`（`pos.add_budget` 不重复占席位）。路径①低位企稳加仓豁免普通红灯（仅在 `up_ratio < 0.15` 或 `limit_down_count >= 50` 极端恐慌时拦截/撤单），需距首仓 `>=1800` 交易秒、回撤达 `clamp(0.45*ATR, 1.0%, 1.8%)`、自 `post_entry_low` 反弹 `>=0.35%` 并企稳 `>=180` 交易秒、板块未转弱/退潮；路径②确认加仓于后续轮次在 `NORMAL` 且 `UP/HOLD`、`>=VWAP`、`<=first_cost*(1+0.50*ATR)` 且未触禁追高时触发。成交后按累计手续费重算均价与止损线；若现价高于新止损线则撤销在途 T+0 `WAIT_T1` 硬止损单（`SUPERSEDED_BY_STAGED_ADD`）。
3. **T+0 硬止损收盘解锁与隔夜复核升级**：T+0 `14:55` 截止时若现价 `> stop_loss_price * 1.005` 且 `>= VWAP`，撤销当日硬止损挂单（`T0_CLOSE_RECOVERED_CANCELLED`）并恢复 `peak`；T+1 早盘复核由账户级 `v226` 修订接管存量持仓（含切换前 `v225` 遗留的 `515700.SH`），保留 `09:30` 急跌即卖，报告延迟时等待至 `09:45:00`，满足 `price > stop_loss_price * 1.005`、`price > VWAP` 且早盘方向 `UP/HOLD` 时撤单并上移锁死止损地板（不高于撤单价以免次帧误触）。

历史 **实盘 v1.3**（`v225-20261225`）继续在冻结回放中按原语义执行。镜像提交号、发布时间和修订实际生效时刻见[变更记录](strategy-architecture-changelog.md)。本文只描述现行实现，历次变更见[策略与架构变更记录](strategy-architecture-changelog.md)。

## 1. 版本与口径

**规则配置入口（rule-configuration-1）**：两类规则追踪与系统管理共用规则编号及名称，研究页逐条链接到目录中的指标编辑区。ETF 容量、追高、价格带、转弱、顺位、分批、恢复按参数组编辑；门限和模块复用原版本接口。固定执行约束和冻结研究指标提供对应说明。接口、版本边界与回退见[规则目录与精准编辑](strategy-policy.md#规则目录与精准编辑)。本次调整界面和配置导航，现行策略公式、默认值和历史账本保持原有版本。

**个股研究门限与 ETF 独立存储。** 工作台两个入口分别使用 `stk_pen_exit_parameter_sets` 和 `exit_parameter_sets`。个股配置按运行空间、板别和档位管理。前向 worker 在交易日 09:00 后检查预约，实际应用时间决定新入场版本。个股按决策时可见的上一交易日指数序列计算档位。门限与分钟退出变更写入同事务 Outbox。个股页面消费共享广播，没有独立行情连接。见[个股研究门限](stock-exit-thresholds.md)和[采集约束](data-updates.md#个股行情复用)。

**个股交易规则追踪的读取路径**。工作台按日期读取 PURE、FUSED 个股模拟成交，按卖出日累加含费已实现净额。无成交或只有买入时显示状态。规则诊断仅以股票为事件主体。API 在数据库读取结束后按运行空间、查询条件和实际输入摘要复用个股研究归因结果。同一进程中相同输入的并发请求共用一次计算。进程内最多保存 8 份结果，单份序列化后超过 4 MiB 时仅返回给当次请求及并发等待者。失败后允许重试。页面和导出共享结果，当前参数和观察时间逐次生成。实现见 [rule_tracking.py](../modules/stock_penetration/rule_tracking.py)，更新条件见[刷新方式](candidate-validation.md#个股交易规则追踪的刷新方式)。

**独立研究模块（不参与实盘交易）**：`modules/stock_penetration/` 实现 ETF 穿透个股与 T+1 选股验证系统（`strategy_version='v1.4'`，数据库迁移 `0031.sql`、`0032.sql`，物理表前缀 `stk_pen_`）。研究模块严格只读主链路已提交数据，零直接供应商请求；通过公共采集层（`stage2/penetration_collect.py`、`market_bootstrap.normalize_tickflow_depth_five`）按需求合并采集五档盘口与日级/盘中状态源，经独立 `stk_pen_outbox` 向 `<ns>:market:stream` 投递 `topic=datasets / dataset=stock-penetration` 更新通知，并由只读接口 `/api/v2/workspace/stock-penetration/*`（含 `/rule-tracking` 与 `/rule-tracking/export`）与工作台「个股穿透验证」「个股交易规则追踪」页展示。`consumer.py` 在 `STK_PEN_FIXED=true` 时每轮自动回放补齐近 30 日未处理历史报告（`mode='REPLAY'`），仅使用截点前已可用的 ST 与停复牌资料。四项阶段开关 `STK_PEN_ENABLED`、`STK_PEN_SAMPLING`、`STK_PEN_FIXED`、`STK_PEN_EXIT_REPLAY` 默认全部 `false`。工作台研究导航按「市场与板块」「基础信息」「大盘-板块-ETF穿透-个股穿透」三组归类，原「研判对比」「实盘记账」更名为「ETF交易规则追踪」「ETF穿透实盘记账」。原 ETF 模拟账户、实盘跟单、QMT 桥接和 `v225-20261225` 策略规则保持不变。

| 项目 | 现行值或行为 |
| --- | --- |
| 实盘策略版本 | **v1.4**：策略修订 `v226-20261229`（基于 `feature/strategy-policy-v11` `0f2c631`，迁移 `0034`，切换后的首个交易日 09:00 盘前生效），ETF止盈止损门限版本 1（2026-12-09 生效）。v1.3 为 `v225-20261225`，v1.2 为 `v224-20261217`，v1.1 为 `v223-20261216`，v1.0 为 `v222-20261214`。新修订下存量持仓的 T+1 隔夜止损复核按账户级 `v226` 规则执行。 |
| 模拟账户 | `stock-v4:prod:baseline`，`MODEL_EVALUATION_RULE=hermes_signal_cycle_v2_2`，参考本金 `C=50,000.00` 元，多个 ETF 共用一个现金账本。准入、档位、预算和止盈止损都在这里计算。 |
| 实盘 | `hermes-live-follow` 以 `full_auto` 跟随 2026-12-07 09:00 之后开仓的模拟周期，按资金比例换算份额下单，不另算止盈止损，见第 7 节。QMT 下单模型 `HSHM-2.0.4`。 |
| 市场与 ETF | `REGIME_MODE=DUAL`，`ETF_REPRESENTATIVENESS_MODE=V3_ENFORCE`。五轮使用 OCTOP，研判事实协议 `scoped-facts-v2`。 |
| 成本 | `fee_rate=0.0001`，`minimum_fee=5.00`，`slippage_bps=1`。 |
| ETF 日线 | TickFlow 不复权日 K 线与除权因子（`etf-history-v2`，2026-12-15 收盘后生效），每轮覆盖全部目录产品。ATR20、日线多头过滤、成交额统计和研判对比的 T+1 结果都读这一份；此前的 Tushare 逐只日线批次保留但不再读取。 |
| 时钟 | 交易日按沪深日历和 `Asia/Shanghai`。分别保留轮次计划时刻、事实观测时刻、实际可用时刻、报告发布时间、报价/盘口源时刻与处理时刻。回放的输入按当时已知事实冻结。 |
| 单位 | 金额为人民币元，数量为份，买入交易单位 100 份。公式中的涨跌幅、ATR、费率均为小数比例，例如 `0.025 = 2.5%`；1 bp 为 `0.0001`。开盘啦 `041` 原始涨跌幅与涨速为百分点，D5 分钟扫描统一除以 `100` 转为比例，并按 `cutoff` / `as_of` 有界读取。 |

一笔交易依次经过以下环节：

1. **研判**：交易日五轮，模型给出每个板块的状态并选出关联 ETF（第 2 节）。
2. **选基**：程序按指数权重、成交额和产品资料判定 ETF 能否代表板块、能否开仓（第 3 节）。
3. **入场**：大盘档位决定持仓数量和资金上限；候选通过入场条件后预占资金，在价格带内以卖一买入（第 4、5 节）。
4. **持仓**：硬止损全程有效；浮盈到保本激活点后启用保本；到首次止盈点减半并启用移动止盈；另有时间退出、AI 转弱与退潮、红灯期间的收紧保护（第 6 节）。
5. **卖出**：买入的下一交易日起可卖，以买一成交；隔夜未成交的卖单次日复核（6.11）。
6. **实盘**：按模拟周期的买入、减仓和清仓等比例跟随（第 7 节）。

## 2. 五轮研判与板块状态

### 2.1 冻结输入与发现顺序

1. OCTOP 在交易日 09:35、10:35、13:05、14:05、14:30 触发。调用 `stock_hermes_prepare` → `stock_hermes_status` → `stock_hermes_submit`，由应用冻结交易日、轮次、映射、快照和证据。计划时刻与报告实际发布时间各自保存。轮次总时限 600 秒。READY 后单次研判最多 360 秒，按剩余时间为发布预留 170 秒。当前 CommandCode DeepSeek 模型在这个阶段使用低强度推理，10 至 14 个板块分两批、15 个及以上分三批并发研判。多批有顺位时对提名候选统一排序，按原板块顺序合并后提交，详见 [OCTOP 自动化](octop-native-automation.md#配置与验收)。
2. 仅用观测时间为当日且不晚于截点、板块 ID 有效且涨跌幅可用的板块发现新方向。依次取涨幅前 4、强度前 4、再按涨幅排序补位，按首次出现去重，最多 8 个新方向。涨幅降序同分按板块 ID，强度降序同分先按涨幅、再按 ID。另合并活动方向和须跟踪方向。ETF 白名单板块（正式 `etf_taxonomy` 中的板块）当轮涨幅强于全市场板块涨幅中位数时也加入，记在 `discovery.etf_strong_added`。
3. 证据包含市场背景、板块涨跌及与前轮差异、上涨占比与涨幅中位数、成员覆盖、核心股、行情观测时间、催化及其反证。同期可比证据决定加强或减弱。普跌环境下优先看核心权重和广度的变化。单轮普跌仍可保留为减弱，明确主线结束才退潮。缺当轮行情用 `NOT_COVERED`，只有事件先行用 `EVENT_ONLY`，证据不足或冲突用 `UNKNOWN`。
3a. 方向保留（`strength-retention-v1`，`HERMES_DIRECTION_RETENTION=on`，默认开启）。原生轮次计算完 ETF 事实后只保留以下板块：持仓或待买、当轮新发现、上轮「新增」「加强」、当轮涨幅强于全市场板块涨幅中位数、当轮上涨且有 `READY` ETF。最多 30 个，持仓和待买始终保留，其余按有 `READY` ETF、有 ETF 映射或候选、当轮涨幅依次排序。未入选且当轮有观测的活动方向在本轮报告发布时由程序移出轮动链（`AUTO_RETIRED_NOT_STRONG`，因容量截掉的记 `AUTO_RETIRED_CAPACITY`），与模型「退潮」分开记录；它以后再走强时按「新增」重新进入。没有当轮观测的板块只跳过本轮，不移出；拿不到市场中位数时整轮不筛选。保留原因、移出名单和中位数记在报告 `input_meta.octop.discovery.retention`，回放按报告重建。设为 `off` 时恢复带入全部活动方向。[保留规则](../modules/strategy_hermes/stage2/discovery.py) · [移出轮动链](../modules/strategy_hermes/ledger.py)
4. 每个输入板块提交一个基础状态，引用该板块本轮 `evidence_refs` 和 `fact_refs`。数字及 ETF 事实由程序从冻结输入渲染。最多选 3 只当轮允许且关联该板块的 ETF。`eligible-entries-v1` 下，只有「新增」「加强」且选了载体同步、可执行 ETF 的板块提交全轮唯一的正整数 `buy_priority`；其他选了 ETF 的板块可省略顺位。先判断方向，再选择载体。`held_etfs` 用于持仓跟踪，已有仓位不进入新增开仓排位。非法或重复顺位排在有效顺位后，按已有提交顺序保留并写审计原因。顺位只决定买入先后，不决定能否买入；`priority-demotion-v1` 起，发布前的一致性复核会把未给顺位、缺研判理由、理由与结论矛盾或所选 ETF 载体全部偏弱的板块降到队尾，仍按原资格进入账户，规则见 2.2。

5. 研判名单 `research_sector_ids` 最多 10 个，依次取持仓、待买、有 `READY` ETF 的板块和活动方向。READY 指令只写技能名与契约版本。研判规则是 OCTOP 专家技能列表中的 `a-share-hotspot-scout`，守卫每次研判调用模型前读取全文作为系统提示，见 [OCTOP 原生研判](octop-native-automation.md#配置与验收)。轮次准备默认不查妙想（`HERMES_ROUND_MX_QUERY=off`），催化检索在[新闻窗口](news-pipeline.md)完成。新闻发现的板块默认只记录（`STOCK_NEWS_DISCOVERY=shadow`），设为 `on` 才加入研判名单。

入口为 [discovery.select_directions](../modules/strategy_hermes/stage2/discovery.py)、[OCTOP 轮次](../modules/strategy_hermes/stage2/native_rounds.py)、[冻结与排序](../modules/strategy_hermes/stage2/compact_research.py)及[现行 Skill](../skills/a-share-hotspot-scout/SKILL.md)（整改版 r1.2）。

### 2.2 开仓顺位一致性复核（`priority-demotion-v1`）

版本记录在报告 `input_meta.octop.buy_priority_guard_version`，之前的报告按原顺位回放。只复核「新增」「加强」且选了 ETF 的板块，结果只调整先后：

- 板块级降级：未给 `buy_priority`（`PRIORITY_NOT_GIVEN`）；没有被采纳的研判理由（`RESEARCH_MISSING`）；理由陈述修复性反弹、非主线、中军回落、载体未同步、纯度偏低、执行资料未齐、明显领先、透支、分化等结论，带“未见”“没有”等否定词的除外（`RATIONALE_CONTRADICTION:<词>`）。
- 载体提示：所选 ETF 的 `matched_weighted_ret` 与板块涨跌反向（`CARRIER_DIVERGENT`），或 `rising_exposure_share` 低于 0.5（`CARRIER_BREADTH_LOW`）。所选 ETF 全部有提示时整个板块降级，部分有提示只记录。事实缺失不提示。
- 降级板块按提交顺序排在有效顺位之后，`buy_priority_warnings` 记 `PRIORITY_DEMOTED:<原因>`，明细在 `buy_priority_demoted`、`buy_priority_carrier_notes`。账户准入、去重、容量和资金规则不变。[priority_guard](../modules/strategy_hermes/stage2/priority_guard.py)

### 2.3 状态如何进入账户

| 研判状态 | 账户方向 | 新开仓与主板块持仓 |
| --- | --- | --- |
| `NEW` / `STRENGTHEN` | `UP` | 显式 ETF 选择才可进入准入检查。非重复 `UP` 清空该主板块持仓的减弱日。 |
| `MAINTAIN` 或重复证据沿用 | `HOLD` 或沿用的有效方向 | 无新买入授权时继续等待。重复证据不产生新的加强次数，也不清空减弱日。 |
| `WEAKEN` | `WEAK` | 撤销该板块待买。首个不同减弱交易日且未减仓，申请减半。第二个不同减弱交易日申请清仓。转弱计数另需程序量价确认，见 6.8。 |
| `RETREAT` | `EXIT` | 从活动轮动链移除，撤销该板块待买，对关联持仓申请清仓。 |
| 缺席、未覆盖、事件先行或待核实 | 无新有效方向 | 保留可追溯的最后有效方向、持仓与弱日计数，价格风控仍独立判断。 |

连续观察次数与账户的不同减弱交易日分别计数。卖出只看持仓绑定的主板块，价位条件仍由程序独立执行。[轮动链](../modules/strategy_hermes/rotation_chain.py) · [报告到账户](../modules/strategy_hermes/stage2/v22_inputs.py) · [账户 report](../modules/strategy_hermes/account_v22.py)

## 3. ETF 代表性与准入公式

冻结策略 `etf-representativeness-v4` 和候选池 `candidate-pool-d4-v1`。冻结内容含映射/归属版本、参数摘要、板块成员、指数权重及资料截点。设 `S` 为冻结板块成员，`W` 为完整的权重表（Tushare `index_weight`，权重和为 100%），`w_i` 为小数权重：

```text
I = S ∩ keys(W)
E_known = Σ(i∈I) w_i
reverse_coverage = |I| / |S|                     # 完整口径且 S 非空
E_upper = E_known + (1 − Σ(i∈W) w_i)             # 部分权重、已证总量且成员完整
ADV_observed = Σ有效交易日最后一条累计成交额 / 有效日数
```

| 检查 | 生效边界及数据口径 |
| --- | --- |
| 权重完整 | 成员名单完整且权重和为 100% 时用实际暴露。`E=0` 确认不重合，`E<3%` 拒绝。`3%≤E<10%`、板块至少 10 个成员且只有 1 个正权重交集时拒绝单股跨界。 |
| 权重不全 | 用 `KNOWN_LOWER_BOUND` 标记已知下限。仅具备来源证明且已知总权重在 `(0,1]` 时计算上界；已证上界 `<3%` 时拒绝。 |
| 大板块 | `|S|≥300` 时须有已生效的产业归属或显式板块—指数关系。 |
| 入场暴露 | `E_known≥15%` 才可进入新开仓候选，恰好 15% 通过。低于门槛的观察资料继续保存。未激活候选池记 `CANDIDATE_POOL_NOT_ACTIVATED`。 |
| 活跃度 | 取交易日 T 之前最近 5 个已完成交易日。当日采集覆盖须达到 14:00，按产品取该日最后一条已存累计成交额。有效日数 `≥3` 且算术均值 `≥5,000,000` 元。日数不足 `TURNOVER_UNAVAILABLE`，均值不足 `LOW_TURNOVER_REJECTED`。基金规模、供应商历史 ADV 另存。 |
| 产品与价格 | 按 Tushare 目录与交易所规则表准入的境内被动行业或主题 ETF（[ETF 资料维护](etf-reference-maintenance.md)），100 份交易单位，涨跌幅按类别 10%/20%，有效参考价格。发布事务及待买成交再查现行准入。退出继续依本周期规则。 |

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

日线取自 TickFlow 不复权日 K 线。前收 `P_d` 为前一根日线的收盘价除以当日除权因子，按 0.001 元四舍五入：除权日即交易所除权参考价，其余交易日即前一日收盘价。只用报告交易日前已结束日线，行情需在该日 15:00 之后可用，且实际可用时刻不晚于所选 `known_at`。先尝试截至 T−1 的连续 20 日，再依次向前移 1、2 个交易日。任一窗口缺有效日则换窗，三窗均缺时 `atr20=null`，并记录覆盖和原因。每值保存至 6 位小数，并保存窗口、滞后、批次及可用时间。需检验历史报告时，后补数据的可用时点保留原值。

| 现行回退 A | 10% 涨跌幅 ETF | 20% 涨跌幅 ETF |
| --- | ---: | ---: |
| `BEAR_DEFENSE` | 0.0290 | 0.0406 |
| `RANGE_ROTATION` | 0.0350 | 0.0490 |
| `BULL_OFFENSE` | 0.0375 | 0.0525 |

入场偏价和四条退出率使用 `A=实测 ATR20`，缺失时使用当前档位与基金涨跌幅对应的上表。`atr` 保留实测值或空值，`effective_atr` 与 `atr_source=MEASURED/REGIME_DEFAULT` 保存实际使用口径。现行修订遇到缺实测且风险幅度超出 10%/20% 配置范围时，以 `SKIP_UNCONFIGURED_ATR_FALLBACK` 跳过。时间持有上限的 ATR 豁免用持仓绑定的实测 ATR 或 `time_exit_atr` 快照。已切换的旧持仓保持原入场快照口径。[atr_evidence](../modules/strategy_hermes/stage2/etf_statistics.py) · [effective_atr](../modules/strategy_hermes/ratchet_v22.py) · [切换维护入口](../tools/v22_cutover.py)

## 5. ETF 入场：条件、资金、报价与成本

### 5.1 入场条件

报告里每个板块先选出一只首选 ETF（见 5.2），再按下表顺序检查。任何一项不通过就记录原因并跳过，全部通过才进入排队。

| 顺序 | 条件 | 不通过时的原因码 |
| ---: | --- | --- |
| 1 | 所属板块本轮为「新增」或「加强」（账户方向 `UP`），且报告显式选了这只 ETF | `SKIP_DIRECTION` |
| 2 | 产品资料已核验，涨跌幅规则有效 | `SKIP_UNVERIFIED` |
| 3 | 有实测 ATR20，或涨跌幅为 10%、20% 可用回退值（4.2） | `SKIP_UNCONFIGURED_ATR_FALLBACK` |
| 4 | 已知暴露度在 15%–100%，日均成交额不低于 500 万元，参考价为正（第 3 节） | `SKIP_ENTRY_FACTS` |
| 5 | 账户档位为震荡时通过日线多头过滤（见下） | `SKIP_NON_BULLISH_DAILY_IN_RANGE` |
| 6 | 账户档位为弱势或震荡时，ETF 当日涨幅低于禁追高上限；震荡档另要求日内最高涨幅也低于上限（见下） | `SKIP_CHASE_DAY_GAIN`、`SKIP_CHASE_DAY_HIGH` |
| 7 | 这只 ETF 没有持仓和在途订单 | `SKIP_ACTIVE` |
| 8 | 报告数据截点不早于这只 ETF 上次平仓的时刻 | `SKIP_STALE_REPORT` |
| 9 | 当日未触发硬止损，或满足 6.13 的豁免 | `SKIP_STOPPED_TODAY` |
| 10 | 行情未因连续失败而暂停（6.13） | `SKIP_FEED_PAUSED` |
| 11 | 红灯期间只有尾盘轮次可以入队，并标记 `fast_exit`（6.9） | `SKIP_INTRADAY_SYS_RISK` |

**震荡档日线多头过滤。** 只在账户档位为 `RANGE_ROTATION` 时拦截，弱势、强势档不拦截。`C1…C20` 为报告日前 20 个已收盘交易日的不复权收盘价（`etf_statistics_daily`，只用报告时刻已入库、且晚于该日 15:00 采集的行），`P` 为候选冻结参考价：

```text
MA20_prev = (C1 + … + C20) / 20
MA20_now  = (C2 + … + C20 + P) / 20
多头 = P > MA20_now 且 MA20_now − MA20_prev ≥ 0
```

- 状态为 `READY` 且非多头的候选跳过，同轮后序候选递补。
- 仅缺前一交易日（T−1）而 T−20…T−2 共 19 日已入库时，`C20` 取同日研判截点前 TickFlow 冻结报价（`supplier_etf_quote_observations`）的 `pre_close_cny`。同日多笔报价昨收不一致、当日 `etf_statistics_adj`（TickFlow 除权因子的累乘值，含当日）已知复权因子变化、昨收非正或偏离 `C19` 超过一个涨跌幅限制时不回补。
- 其余缺日线、日历缺口或 `P` 无效时状态为 `UNKNOWN`，放行并记 `DAILY_TREND_UNKNOWN`。
- 日线覆盖由 [ETF 资料维护](etf-reference-maintenance.md)保证：交易日 05:00 `eod_history` 用 TickFlow 批量接口补齐全部目录产品截至前一交易日的日线，10:00 主维护和 14:15 复核只补仍不完整或失败的产品。上市不足 20 个交易日的产品和 TickFlow 不提供日线的产品（主要是 LOF）状态仍为 `UNKNOWN`。
- 报告事件 `choices[].daily_trend` 保存 `status/above/slope_nonnegative/ma20_now/ma20_prev/price/as_of/coverage/c20_basis(STORED|PRE_CLOSE)/unknown_reason`。月报 `tools/monthly_daily.metrics()` 调用同一纯函数。

**禁追高（`v223-*` 起；日内最高涨幅上限自 `v224-*` 起）。** 上限写在修订的 `chase_guard`，按账户当时的档位取值；`null` 表示该档位不设限。`P` 为候选冻结参考价，`P_pre` 为同一笔冻结报价的昨收价（`etf_options.products[].quote.prev_close`），`H` 为该轮冻结行情快照中同一笔报价的日内最高价（`market.quotes[代码].high_cny`）：

```text
day_gain      = P / P_pre − 1
day_high_gain = max(H, P) / P_pre − 1
先判：day_gain ≥ max_day_gain[档位]           → 跳过，SKIP_CHASE_DAY_GAIN
再判：day_high_gain ≥ max_day_high_gain[档位] → 跳过，SKIP_CHASE_DAY_HIGH
```

| 档位 | `max_day_gain` | `max_day_high_gain` |
| --- | ---: | ---: |
| `BEAR_DEFENSE` | 0.025 | 不设限 |
| `RANGE_ROTATION` | 0.020 | 0.020 |
| `BULL_OFFENSE` | 不设限 | 不设限 |

第二条针对冲高回落：震荡档里日内最高涨幅到过上限的 ETF，即使研判或成交时已回落到上限以下也不买入。

- 这是一条独立的入场条件，在分配名额和资金之前逐只检查，与账户是否有空余名额无关。被跳过的候选不占名额，同轮后序候选按顺位递补；同板块不替补（5.2）。没有放行条件。
- 成交前按报价再检查一次，见 5.3。
- 昨收价缺失、非正或格式无效时无法计算，放行并记 `CHASE_GAIN_UNKNOWN`。
- 日内最高价只取与候选报价同一观测时刻、当日且不晚于研判截点的冻结行情；取不到（快照缺该产品、没有最高价字段、观测时刻不一致）或昨收价不可用时，第二条放行并记 `CHASE_HIGH_UNKNOWN`。
- 审计行除原因码外保存 `regime/day_gain/max_day_gain`，`SKIP_CHASE_DAY_HIGH` 保存 `regime/day_high/day_high_gain/max_day_high_gain/day_gain`；账户当日已有盘中广度样本（6.9）时一并保存 `sys_risk_state/up_ratio/board_up_ratio/breadth_at`，供以后评估放行条件，不参与判断。
- 当日涨幅上限只对修订为 `v223-*` 及以后的账户生效，日内最高涨幅上限只对 `v224-*` 生效；更早修订的事件不带昨收价和日内最高价，行为不变。

[入场检查 report](../modules/strategy_hermes/account_v22.py) · [daily_trend](../modules/strategy_hermes/stage2/daily_trend.py) · [chase_gain、chase_high](../modules/strategy_hermes/ratchet_v22.py) · [事件投影 published_event](../modules/strategy_hermes/stage2/v22_inputs.py) · [限制影响评估](candidate-validation.md#交易限制规则影响对比规避风险与丢失利润) · [test_v223_chase_guard](../tests/test_v223_chase_guard.py) · [test_v224_chase_high](../tests/test_v224_chase_high.py)

### 5.2 排队、同板块限制和预占

每份报告按触发板块分组，显式候选按已知暴露度降序、日均成交额降序、ETF 代码升序取第一名，其余记 `SECTOR_LOWER_RANK`。首选未通过后续检查时，本轮不替补。跨板块按报告有效 `buy_priority` 分配。无效、缺失或被降级的顺位排在有效顺位之后，仍可在账户容量内买入。同一 ETF 按代码去重，取首次通过检查的配对。一个 ETF 同一时刻只允许一份活跃仓位或待买。建买单时，已有持仓或待买的开仓板块不再新增买单（`SECTOR_OCCUPIED`），待卖和减仓未清仍占用。新报告取代未出单的旧排队候选，已预占的买单仍接受方向、资料和超时复核。

```text
U = Σ当前持仓 FIFO 批次剩余成本（含该周期适用的买入费）
R = Σ未完成待买预算
room = C × r − U − R
budget_raw = min(C × r / L, C × 0.25, room, cash − R)
budget = floor_to_cent(budget_raw)
```

当持仓数加待买数达到 `L`，或 `room<C×0.10`，或预算非正时停止分配。若已有待买可能释放额度，候补继续等；否则记 `SKIP_ACCOUNT_LIMIT`。空账户 50,000 元时三档单笔理论预算分别为弱势 10,000 元、震荡 11,666.66 元、强势 9,000 元，强势档把资金分到更多标的。取消或成交后重新分配。[account_v22.allocate/report](../modules/strategy_hermes/account_v22.py)

### 5.3 买入偏价和盘口

使用同轮冻结参考价 `P_ref`、本次判断有效 ATR `A` 与报价最新价 `P_last`：

```text
low  = P_ref × (1 − 0.25 × A)
high = P_ref × (1 + 0.35 × A)
通过当且仅当 low ≤ P_last ≤ high
spread = (ask1 − bid1) / ((ask1 + bid1) / 2)
```

价格带端点包含在内。偏价立即撤单 `SKIP_PRICE_DEVIATION`。例：`P_ref=10` 元，弱势 10% 产品缺 ATR 时 `A=0.0290`，区间为 `[9.9275,10.1015]`。实时波动率和盘口最好分开检验，防止把现价门槛当作成交价门槛。

价格带通过后，绑定 `v223-*` 修订的买单再按 5.1 的禁追高公式检查一次：`P` 取报价最新价 `P_last`，`P_pre` 取同一报价的昨收价（`prev_close`），档位取账户当前档位。`P_last / P_pre − 1 ≥ max_day_gain[档位]` 时撤单 `SKIP_CHASE_DAY_GAIN` 并释放预占，订单的 `chase_guard` 保存 `last_price/prev_close/day_gain/max_day_gain/regime` 和当时的广度样本。报价缺昨收价时不做这次检查。价格带上沿比参考价高 `0.35 × A`，这次检查防止研判后继续上涨的候选以超过上限的涨幅成交。

绑定 `v224-*` 修订的买单随后再检查日内最高涨幅：`H` 取同一报价的日内最高价（`high_cny`），`max(H, P_last) / P_pre − 1 ≥ max_day_high_gain[档位]` 时撤单 `SKIP_CHASE_DAY_HIGH` 并释放预占，订单的 `chase_guard` 保存 `last_price/prev_close/day_high/day_high_gain/max_day_high_gain/regime` 和当时的广度样本。报价缺日内最高价或昨收价时不做这次检查。

必须是当日有效报价，报价观测时刻不早于下单时刻，成交需由覆盖该待单的盘口计划支持。`bid1>0`、`ask1>0`、`bid1≤ask1`、`spread≤0.0025`、`ask1_depth_cny≥20,000` 元（交易所盘口卖一总挂单的流动性门槛，与 5.2 节档位预占预算无关）且可交易。可交易但卖一为空且买一有效时取消 `SKIP_LIMIT_UP`。停牌、缺盘口、交叉盘、价差过大、卖一深度不足按 5 秒节拍，首次检查加 3 次，仍失败时 `SKIP_THIN_BOOK`。资料复核期间暂停撮合，14:55 起停止买入并释放预占。[账户 buy_quote](../modules/strategy_hermes/account_v22.py) · [行情监控](../modules/strategy_hermes/stage2/v22_monitor.py) · [执行通知](../modules/strategy_hermes/stage2/v22_execution_notices.py)

### 5.4 成交、手续费与损益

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

持仓有七种出场方式（6.2）。价格类规则由 5 秒行情驱动，AI 类规则由五轮报告驱动，各自独立判断，先触发的先执行。本节的例子统一用 159207.SZ 的一个周期：震荡档，10% 涨跌幅，策略成本 1.236 元，实测 ATR20 为 1.2978%。

### 6.1 门限参数

四条价格线都随 ATR 变化。每组三元组为 `(ATR 倍数 m，下限 f，上限 c)`：

```text
line  = min(c_eff, max(f, m × A))
c_eff = c            # 10% 涨跌幅 ETF
      = 1.4 × c      # 20% 涨跌幅 ETF，下限和倍数不变
A     = 实测 ATR20，缺失时用 4.2 的回退值
```

现行门限（版本 1，2026-12-09 生效）：

| 档位 | 硬止损 `stop` | 保本激活 `arm` | 首次止盈 `target` | 移动回撤 `drawdown` | 高浮盈门槛 `high` | 滞涨天数与收益线 | 持有上限 |
| --- | --- | --- | --- | --- | ---: | --- | ---: |
| 弱势 | (0.80, 2.0%, 3.8%) | (0.45, 1.3%, 2.2%) | (0.60, 1.8%, 2.8%) | (0.35, 0.9%, 1.6%) | 3.5% | 2 日且低于 1.0% | 3 日 |
| 震荡 | (0.90, 2.5%, 4.5%) | (0.50, 1.5%, 2.6%) | (0.70, 2.1%, 3.4%) | (0.40, 1.1%, 1.9%) | 4.5% | 3 日且低于 1.0% | 5 日 |
| 强势 | (1.00, 2.5%, 5.0%) | (0.65, 2.5%, 3.8%) | (1.00, 3.5%, 5.2%) | (0.55, 1.8%, 2.8%) | 6.5% | 4 日且低于 1.5% | 7 日 |

震荡档 10% 涨跌幅 ETF 在三种波动率下的四条线：

| ATR20 | `stop` | `arm` | `target` | `drawdown` | 说明 |
| ---: | ---: | ---: | ---: | ---: | --- |
| 1.2978% | 2.50% | 1.50% | 2.10% | 1.10% | 四条线都落在下限 |
| 3.50% | 3.15% | 1.75% | 2.45% | 1.40% | 按倍数计算；缺实测时的回退值也是 3.50% |
| 6.1771% | 4.50% | 2.60% | 3.40% | 1.90% | 四条线都落在上限 |

开仓时按当日档位和该 ETF 的 `A` 算出四条线，与高浮盈门槛、滞涨和持有上限一起保存在持仓上（`pos.lines`），比率最多保存 12 位小数。代码内置的默认表（门限版本 0）只用于未配置门限的账户和[六格边界测试](../tests/test_v22_fallback_table.py)，见 `ratchet_v22.PARAMETERS`。

账户实际使用的门限保存在账户的 `parameters`，在工作台「系统管理 → ETF止盈止损门限」修改：

- **版本与生效**：每次提交一份完整的三档表，存为 `exit_parameter_sets` 中按账户命名空间编号的版本（迁移 `0029`），状态依次为待生效、生效中、已被替换或已撤销。交易日 08:55 前提交的当天生效，之后提交的在下一交易日生效；生效前可以撤销，再次提交会替换待生效版本。worker 在生效日 09:00 的盘前事件里，与当天档位一起在同一个账户事务中应用，版本号记入 `parameters_version`。
- **已有持仓直接重算**：硬止损价 = `成本 × (1 − 新 stop)`，放宽和收紧都直接采用，隔夜复核已抬到 `成本 × 0.995` 的不低于该值；已启用的移动止盈按 `峰值 × (1 − 新回撤)` 重算；已启用的保本价不变；新的保本、首次止盈门槛从开盘后的行情起判断；已经完成的减半不重复。生效当天用新表按当天档位重算，不与旧线取较小值；之后每天的盘前重算照旧只收紧（6.12）。待卖订单不受影响。
- **校验范围**：ATR 倍数 0.20–2.00；下限 0.5%–5.0%；上限不低于下限且不超过 10%；高浮盈门槛 3%–20%；滞涨收益线 0%–3%；持有上限 1–20 个交易日；滞涨天数至少 1 且小于持有上限。
- **预览与统计**：提交前按当前档位和最新报价，在账户副本上试算每个持仓的新旧价位，并标出按最新价会立即触发的卖出。已平仓周期按平仓时生效的门限版本分组统计胜率。
- **对实盘的影响**：实盘按模拟账户的减仓、清仓跟随，门限改动经模拟账户的卖出传到实盘。每个账户各有自己的门限版本。

[ratchet_v22 参数与计算](../modules/strategy_hermes/ratchet_v22.py) · [门限模块](../modules/strategy_hermes/exit_thresholds.py) · [盘前应用](../modules/strategy_hermes/risk_v22.py) · [页面](../web/exit-thresholds.js)

### 6.2 出场方式一览

| 出场方式 | 原因码 | 动作 | 触发条件 | 生效时段 |
| --- | --- | --- | --- | --- |
| 硬止损（6.3） | `STOP_LOSS_HIT` | 清仓 | 现价 ≤ 成本 × (1 − `stop`) | 开盘起 |
| 保本保护（6.4） | `BREAKEVEN_PROTECT` | 清仓 | 浮盈曾达到 `arm`，现价 ≤ 保本价 | 09:35 起 |
| 首次止盈减半（6.5） | `TARGET_PROFIT_REDUCE` | 卖出一半 | 未减过仓，浮盈 ≥ `target` | 09:35 起 |
| 移动止盈（6.6） | `TRAILING_TAKE_PROFIT` | 清仓 | 浮盈曾达到 `target`，现价 ≤ 移动线 | 09:35 起 |
| 时间退出（6.7） | `TIME_EXIT_STAGNANT`、`TIME_EXIT_MAX_DAYS` | 清仓 | 滞涨或持有到期 | 14:05 起 |
| AI 转弱（6.8） | `AI_FIRST_WEAK_REDUCE`、`AI_WEAK_CROSS_DAY_2` | 减半、清仓 | 板块研判减弱并通过量价确认 | 10:35 起的轮次 |
| AI 退潮（6.8） | `AI_RETREAT` | 清仓 | 板块研判退潮 | 任一轮次 |

红灯期间另有一层更紧的盈利保护（6.9），原因码与上表相同。各节公式共用以下量：

```text
cost = 买入时的卖一价（策略成本，不含滑点和手续费）
gain = 现价 / cost − 1
peak = 09:35 起见过的最高现价，买入时等于 cost
```

### 6.3 硬止损

```text
stop_price = cost × (1 − stop)
触发：现价 ≤ stop_price → 清仓
```

- 从开盘起有效，09:35 前只判这一条。
- 例：`1.236 × (1 − 0.025) = 1.205100`。
- 止损价在以下情况变化：盘前重算取新旧较高值（6.12）；隔夜复核撤销过一次止损单后抬到 `max(原止损价, cost × 0.995)`（6.11）；工作台门限生效当天按新 `stop` 直接重算，可能放宽（6.1）；除息、拆分按 6.13 调整价格基准。
- 保本价已启用时，09:35 起先判保本；现价同时低于两条线时原因记为 `BREAKEVEN_PROTECT`。
- 触发当日该 ETF 禁止再买（6.13）。

### 6.4 保本保护

```text
激活：09:35 起某一帧 gain ≥ arm
BE = max(原 BE, cost × 1.005)      # 20% 涨跌幅 ETF 用 1.010
触发：现价 ≤ BE → 清仓
```

- 激活看的是当帧现价的浮盈。激活后保本价跨日保留，只升不降。
- 首次止盈减半成交后，保本价抬到不低于 `cost × 1.006`（20% 涨跌幅 ETF 仍为 1.010）。
- 例：激活价 `1.236 × 1.015 = 1.254540`，保本价 `1.236 × 1.005 = 1.242180`，减半成交后为 `1.236 × 1.006 = 1.243416`。
- 保本价按策略成本计算，不含费用。触线后以买一成交，买入当日触线要到下一交易日才能卖出，所以保本出场的实际净收益可能为负。

### 6.5 首次止盈减半

```text
触发：09:35 起，未减过仓且 gain ≥ target
卖出量 = floor(全部剩余份额 / 2 / 100) × 100
```

- 例：首次止盈价 `1.236 × 1.021 = 1.261956`。
- 卖出量不足 100 份时记 `BELOW_TRADING_UNIT`，不下单。
- 减半成交后：持仓标记为已减仓；保本价抬到不低于 `cost × 1.006`；移动线取 `max(现值, peak × (1 − 有效回撤))`。
- 每个周期只减一次。已因 AI 首弱减过仓的持仓不再做首次止盈减半，移动止盈照常启用。
- 减半单当日没有成交（买入当日锁定、停牌或无买一）时保留到次日，09:40 起复核：`gain ≥ 0.6 × 触发时的 target` 才继续卖，否则撤单，已启用的移动线保留。
- 减半单在途时又触发清仓条件，清仓单取代减半单（6.10）。

### 6.6 移动止盈

```text
启用：09:35 起某一帧 gain ≥ target（与首次止盈减半同一触发点）
有效回撤 = drawdown × 0.75      # peak ≥ cost × (1 + high)
         = drawdown             # 其他
trail = max(原 trail, peak × (1 − 有效回撤))
触发：现价 ≤ trail → 清仓全部剩余份额
```

- 启用后每帧随峰值上移，只升不降，跨日有效。启用不取决于减半是否成交。
- 例：峰值 1.262 时移动线为 `1.262 × (1 − 0.011) = 1.248118`。高浮盈门槛价为 `1.236 × 1.045 = 1.291620`；峰值到 1.300 时回撤收紧为 0.825%，移动线为 `1.300 × (1 − 0.00825) = 1.289275`。
- 减半之后，剩余一半由移动线和保本价中较高的一条保护，时间退出和 AI 规则照常适用。

### 6.7 时间退出

14:05 起判断：

```text
held_days = 买入日之后到当日（含）的交易日数
到期：held_days ≥ max_days 且不满足豁免              → TIME_EXIT_MAX_DAYS
滞涨：held_days < max_days 且 held_days ≥ stagnant_days
      且 gain < stagnant_return                        → TIME_EXIT_STAGNANT
```

- 到期豁免只对当次判断有效，满足任一条即可：当日最近一次有效研判为非重复证据的 `UP`；或 `gain` 不低于该持仓的实测 ATR20（`time_exit_atr` 快照优先）。缺实测 ATR 时只看前一条。
- 已到持有上限的持仓不再判滞涨。
- 震荡档：买入日之后第 3 个交易日 14:05 起，浮盈低于 1.0% 即滞涨退出；第 5 个交易日起进入到期判断。

### 6.8 AI 研判退出

五轮报告给出持仓主板块的方向（2.3），程序据此减仓或清仓。价位规则不受研判影响，照常独立执行。

**退潮。** 板块研判为退潮（方向 `EXIT`）时，任一轮次都申请清仓（`AI_RETREAT`），同时撤销该板块的待买单。

**转弱。** 板块研判为减弱（方向 `WEAK`）时按不同交易日计数，记在持仓的 `weak_days`：

| 情形 | 动作 |
| --- | --- |
| 第 1 个转弱交易日，且未减过仓 | 减半（`AI_FIRST_WEAK_REDUCE`） |
| 第 1 个转弱交易日，已减过仓 | 只记转弱日 |
| 第 2 个不同的转弱交易日 | 清仓（`AI_WEAK_CROSS_DAY_2`） |

同日多次减弱只计一天。任一减仓成交后「已减仓」永久为真，一个周期不会减半两次。

**转弱要通过量价确认才计数。**

1. 买入当日（全部份额下一交易日才可卖）的 `WEAK` 不计，记 `SKIP_WEAK_T0_LOCKED`。
2. 09:35 轮的 `WEAK` 不计，记 `SKIP_WEAK_MORNING_SLOT`；09:35 轮的 `UP` 也不清零。计数和清零从 10:35 轮起生效，转弱卖单只由 10:35、13:05、14:05、14:30 四轮驱动。
3. 其余轮次的 `WEAK` 只有在会新增当日转弱日或会生成卖单时才检查报价：
   - 报价有效：以 `check_at = max(report.at, state.last_event_at)`（同一交易日）为核验基准，报告发布准备期间已先入账的同日 5 秒行情帧计入基准，回放同一事件流结果一致；成交时刻为报告当日且不晚于 `check_at`，可交易，价格为正，账户未暂停；最近一次成功行情轮询（`quote_polled_at`）在报告当日、不晚于 `check_at`、距 `check_at` 不超过 120 个交易秒（午休剔除）。不满足记 `SKIP_WEAK_QUOTE_UNAVAILABLE`。
   - 现价低于 VWAP 才通过，否则记 `SKIP_WEAK_ABOVE_VWAP`。VWAP 无效时改用昨收（`prev_close`，再缺用 `pre_close_cny`）：现价低于昨收通过，否则记 `SKIP_WEAK_ABOVE_PREV_CLOSE`；昨收也缺记 `SKIP_WEAK_QUOTE_UNAVAILABLE`。
   - 被拦截的轮次不清除已有转弱日。同日后续轮次仍为 `WEAK` 且跌破 VWAP 时补记当日，并按上表减仓或清仓。

```text
VWAP = 当日累计成交额 / 当日累计成交份额
有效条件：成交额、成交份额、昨收、最低、最高均为正，
          昨收 × 0.5 ≤ VWAP ≤ 昨收 × 1.5，且 最低 ≤ VWAP ≤ 最高
```

`quote_polled_at` 由事件流写入：每个通过有效性校验的行情事件，若该 ETF 可交易则记为事件时刻（即使没有新成交），不可交易则清空。回放同一事件流得到同一结果。

**转弱日清零。**

- 10:35 起的轮次出现非重复证据的 `UP`，清空 `weak_days`。`HOLD`（维持或重复证据）保留。
- 尾盘修复：14:05 或 14:30 轮，板块为非重复证据的 `HOLD`（研判 `MAINTAIN`），`weak_days` 非空，报价通过与上面相同的有效性检查，且现价同时不低于 VWAP 和昨收（任一无效则不清零），清空 `weak_days` 并记 `WEAK_CLEARED_LATE_REPAIR`。参数在修订的 `weak_policy`：`late_repair_slots=["14:05","14:30"]`，`repair_requires_vwap_and_prev_close=true`。
- 已首弱减半的持仓清零后再次转弱，只重新记 1 个转弱日，不再减半，再下一个不同转弱日才清仓。

**隔夜的首弱减半单。** 因停牌或无买一顺延到次日的 `AI_FIRST_WEAK_REDUCE`，在次日首个复核报价直接撤单，不清空移动线，「已减仓」和 `weak_days` 不变，由当日 10:35 起的轮次重新判定。跨日清仓 `AI_WEAK_CROSS_DAY_2` 与 `AI_RETREAT` 按 6.11 的隔夜复核处理。

**已知后果。** 价格全天站稳 VWAP 时转弱计数推迟，期间由价格规则和红灯覆盖层兜底。行情轮询中断、停牌或账户暂停超过 120 个交易秒时，该轮转弱不计。

实现：`account_v22.report`、`account_v22.weak_v221`、`ratchet_v22.weak_confirmation`、`ratchet_v22.late_repair_confirmed`，测试 [test_v222_weak_policy](../tests/test_v222_weak_policy.py)。

### 6.9 盘中系统性风险红灯

worker 每分钟用全市场涨跌家数（开盘啦 018）和板块涨跌（041）计算状态 `NORMAL / RED / DATA_STALE_SILENT`，采集、状态机和发布见第 9 节。时间按交易分钟计（午休剔除，跨日重置）；只用 `collected_at ≥ 09:30:05` 的样本，午休 11:30–13:00 和 15:00 后不判定、锁定计时暂停。前一交易日的红灯不影响当日。

```text
up_ratio       = 涨家数 / (涨家数 + 跌家数)                      # 018
board_up_ratio = 涨跌幅 > 0 的板块数 / 涨跌幅已知的板块数          # 041
```

同一分钟的 041 分页按采集顺序合并、按板块编号去重（保留最后一次出现）；要求各页报告总数一致、交易日一致，且去重后涨跌幅有效的板块数 `≥ 200`，否则该分钟没有 `board_up_ratio`。

| 参数（修订的 `sys_risk`） | 值 |
| --- | --- |
| 条件 A | 连续 3 个样本 `up_ratio<20%` 且 `board_up_ratio<20%`；或单样本跌停 ≥25 且 `up_ratio<35%`；09:31 起 |
| 条件 B | 09:40 起维护 `up_ratio` 当日峰值，`峰值−当前 ≥25pp`；或最近 30 个交易分钟内 `board_up_ratio` 回落 ≥20pp 且当前 <50% |
| 锁定与解除 | 点亮后至少 15 个交易分钟；A 解除 `up_ratio>35%`，B 解除 `up_ratio ≥ 点亮以来最低值+10pp`，AB 两者都满足；单条件点亮后另一条件成立升级为 AB，保留首次 `lit_at` |
| 解除后重锚 B | 每次 `RED→NORMAL`：`peak_up_ratio` 重置为解除样本的 `up_ratio` 再滚动取新高；板块回落窗口起点取 `max(当前−30 交易分钟, 最近一次解除时刻)`，不回溯进上一轮红灯 |
| 数据健康 | 最新 018 或 041 样本超过 150 个交易秒，或 `涨+跌家数<4000` → `DATA_STALE_SILENT`（视同未亮灯）；连续 15 个交易分钟发一次低频告警 |
| 轮次 | `v225-*` 起全五轮 `09:35/10:35/13:05/14:05/14:30` 红灯统一禁买（`late_slots=[]`），成交前 `buy_quote` 再核验红灯；`allocate()` 排除历史 `sys_risk_at_open=true` 未跟仓位对名额/资金/板块的占用。`v224-*` 及以前为早午盘禁买、尾盘放行（实盘永久跳过）。实盘快照过期阈值 180 秒 |

**对买入的影响。** 点亮时刻早于 14:05：撤销全部待买单并清空队列（`SKIP_INTRADAY_SYS_RISK`）。点亮时刻在 14:05 及以后：只撤早午盘轮次或缺轮次标签的待买单，尾盘单保留并标记 `fast_exit`。红灯期间早午盘轮次的候选不入队，尾盘轮次照常入队并标记 `fast_exit`。成交时 `fast_exit = 候选标记 或 当前为 RED`，`sys_risk_at_open` 同值并随 `snap:hermes:cycle_positions` 发布。解除不恢复已撤订单。带该标记的买入，QQ 成交通知末尾写「红灯期间入场，实盘不跟」；实盘跟单永久跳过这些周期，逐笔结果与按实盘本金的折算见[研判对比](candidate-validation.md#红灯期间入场的周期实盘未跟)，包括红灯早午盘禁买与保护线收紧卖出在内的全链路限制影响见[交易限制规则影响对比](candidate-validation.md#交易限制规则影响对比规避风险与丢失利润)。

**对卖出的影响（覆盖层）。** 红灯期间，持仓当日可卖且 6.10 的正常判断没有卖出理由时，再做一次只读判定，不改写持仓。判定用的 `arm/target/drawdown/high` 取持仓自身的线与低一档（强势→震荡→弱势→弱势）的线中更紧的一条：

```text
p = max(peak, 现价)
覆盖保本：p / cost − 1 ≥ arm    且 现价 ≤ cost × 1.005（20% ETF 为 1.010）
覆盖移动：p / cost − 1 ≥ target 且 现价 ≤ p × (1 − drawdown × k)
          k = 0.75（p ≥ cost × (1 + high)），否则 1
覆盖减半：未减过仓 且 现价 / cost − 1 ≥ target
```

硬止损和时间退出只用持仓自身的线。卖单记 `trigger_lines=OVERLAY`（正常判断为 `BASE`），覆盖单另记 `sys_risk_event`；减半单保存触发时的 `target` 供次日复核。红灯解除后，未触发的覆盖自动失效，已发出未成交的卖单不撤。

**FAST_EXIT。** `fast_exit=True` 的持仓在此后每个盘前（日常重算和门限生效两种情况）一律按弱势档套线，止损随之收紧。

**已知后果。** 覆盖层和 FAST_EXIT 会提高卖出频率。阈值为经验值，尚无历史分钟数据回测。解除后重锚使同一次冲击只点亮一轮。

实现：[intraday_breadth](../modules/strategy_hermes/stage2/intraday_breadth.py)、`account_v22.sys_risk`、`ratchet_v22.overlay_lines/overlay_reason`。

### 6.10 判断顺序与订单优先级

| 时点 | 判断 |
| --- | --- |
| 开盘至 09:35 前 | 只判硬止损。 |
| 09:35 起每帧行情 | 先更新峰值，按当帧浮盈启用保本价和移动线，再依次判断：保本 → 硬止损 → 移动止盈 → 时间退出（14:05 起）→ 首次止盈减半。价位线以 `现价 ≤ 线价` 命中，减半以 `gain ≥ target` 命中。 |
| 上一步没有卖出理由 | 红灯且当日可卖时做覆盖层判定（6.9）。 |
| 五轮报告发布时 | AI 退潮和转弱（6.8）。 |

- 只处理当日、交易时段内、价格为正的报价；停牌或不可交易的报价不做判断。
- 一只 ETF 同一时刻只有一张在途卖单。已有清仓单时忽略新的卖出意图；已有减半单时忽略新的减半意图，新的清仓意图撤销减半单（`SUPERSEDED`）后新建清仓单。
- 清仓单在途期间只做撮合，不再更新峰值和保护线。
- 14:56:30 起不新建卖单（`SKIP_SELL_CUTOFF`），14:57 起不做当日卖出撮合。

[持仓 on_price](../modules/strategy_hermes/ratchet_v22.py) · [订单优先级与撮合](../modules/strategy_hermes/account_v22.py)

### 6.11 卖出撮合、T+1 与隔夜复核

**T+1。** 买入批次从下一交易日起可卖。买入当日价位规则和 AI 退潮照常判断并生成卖单，卖单以 `WAIT_T1` 等到下一交易日；AI 转弱和红灯覆盖层在买入当日不触发。

**撮合。** 卖单以买一成交，`P_sell = bid1 × (1 − 0.0001)`，数量取 `min(剩余目标, 可卖批次数量)`。停牌或没有可用买一时保留等待（`HALTED`、`WAIT_BID`）。减仓量为 `floor(全部剩余份额 / 2 / 100) × 100`，清仓使用全部余量。

**隔夜复核。** 卖单没有在生成当日成交时，次日首次撮合前复核一次：

| 隔夜卖单 | 次日处理 |
| --- | --- |
| 任何清仓单 | `现价 < 昨收 × 0.985` 或 `现价 < 触发价 × 0.990` 时立即放行，不等 09:35。 |
| 硬止损清仓 | 处理时刻早于 09:40 时等待，期间满足下列撤销条件则撤单；09:40 之后或已经撤过一次的直接放行。 |
| 其他清仓（保本、移动止盈、时间退出、AI） | 09:35 起放行。 |
| 首次止盈减半 | 09:40 起，`gain ≥ 0.6 × 触发时的 target` 继续卖，否则撤单并保留移动线。 |
| AI 首弱减半 | 首个复核报价直接撤单（6.8）。 |

硬止损撤销条件须全部成立：报价观测不早于 09:35，处理时刻不晚于 09:40，09:35 轮已发布且该持仓方向为 `UP` 或 `HOLD`，`现价 ≥ cost`，`现价 ≥ 触发价 × 1.02`，`现价 > VWAP`。撤单后止损价抬到 `max(原止损价, cost × 0.995)`，同一持仓只撤一次。撤单的 `close_reason` 为 `OVERNIGHT_REVIEW_CANCELLED`。

放行后仍按上面的撮合规则成交。[overnight 与 VWAP](../modules/strategy_hermes/ratchet_v22.py) · [sell_quote](../modules/strategy_hermes/account_v22.py) · [冻结规则测试](../tests/test_v22_freeze_rules.py)

### 6.12 盘前重算

每个交易日 09:00 的盘前事件按当日大盘档位重算每个持仓（`fast_exit` 持仓固定用弱势档），同一交易日只算一次：

- `stop/arm/target/drawdown/high` 分别取新旧较小值；滞涨天数取较短，滞涨收益线取较大，持有上限取新档位的值。
- 硬止损价和已启用的移动线取新旧较高值，保本价沿用。
- 重算前后的线和价位存入持仓的 `daily`。
- 门限新版本生效的当天改用 6.1 的直接重算。

### 6.13 止损后禁买、风险异常与权益事件

- **止损当日禁买**：触发硬止损即记录当日禁买，清仓后禁买日更新为成交日。仅当以下条件全部成立时豁免一次：前一交易日触发、当日清仓；完整周期按绑定的 `NET` 费用口径实现净损益 `≥0`；同一主板块之后出现新的非重复「新增」或「加强」；该报告显式选中同一 ETF；证据键与历史不同，且 `清仓处理时刻 < 新证据时刻 ≤ 报告数据截点 ≤ 发布时间`。豁免后常规队列、准入和盘口检查继续适用。
- **行情异常**：行情连续失败达到 `HERMES_V22_FAILURE_THRESHOLD`（当前为默认值 6）时暂停新开仓，取消待买并清空候补，恢复后清零计数。14:45 后检查 14:30 轮是否失败，若持仓有一个转弱日且当日报价低于成本，生成去重的复核提醒。
- **权益事件**：权益登记按股数冻结现金权益，实际到账计入现金。除息对价格基准减每份分红，拆分以份额乘比例、价格除比例调整持仓和待单；有小数份额需要有来源的结算数据。

[禁买和豁免](../modules/strategy_hermes/account_v22.py) · [risk_v22](../modules/strategy_hermes/risk_v22.py) · [切换工具](../tools/v22_cutover.py)

### 6.14 策略修订的切换与历史差异

修订结构为 `{id, fallback_atr, sys_risk, weak_policy, chase_guard}`，`v223-*` 的 `chase_guard` 只有 `max_day_gain`，`v224-*` 和 `v225-*` 为 `max_day_gain` 加 `max_day_high_gain`；`v225-*` 强制 `sys_risk.late_slots == []`。参数变更需新建修订。部署环境的 `MODEL_STRATEGY_REVISION_CONFIG` 改为新修订后，worker 以待切换启动，在下一交易日 09:00 盘前事件之前、没有待买单时写入 `strategy_revision` 账户事件，同一事务更新 `v22_accounts` 的修订并追加 `revision_history`。修订号按文本比较，只允许切到更新的修订：`v225-*` 新于 `v224-*`、`v223-*`、`v222-*`、`v221-*`，同一系列内日期更晚者为新；不能回退或同号切换。账户切到新系列后，不认识该系列的旧镜像无法读取账户，回退镜像前须先确认修订仍是旧镜像支持的系列。

账户级规则（入场过滤、红灯买入端、`fast_exit` 标记）看账户当前修订，持仓级规则（退出）看持仓开仓时绑定的修订：

| 持仓绑定的修订 | 与本文的差异 |
| --- | --- |
| `v225-*` | 无，适用本文全部规则。 |
| `v224-*` | 退出规则与 `v225-*` 相同；红灯买入端仍放行尾盘两轮（`sys_risk_at_open=true`）。 |
| `v223-*`、`v222-*` | 退出规则与 `v224-*` 相同。禁追高是账户级入场规则，看账户当前修订和买单绑定的修订，对已有持仓没有影响。 |
| `v221-*` | 没有尾盘修复清零（6.8）。 |
| `v22-freeze-20261127` | 没有日线多头过滤、红灯、转弱量价确认和 `fast_exit`；减半成交后不重建移动线，隔夜撤销减半单时清空移动线。已无持仓，只用于历史回放（固定事件流逐字段比对）。 |

## 7. 实盘跟随

实盘不单独计算策略。`hermes-live-follow` 读取模拟账户发布的周期，按资金比例换算份额后向 QMT 发单；模拟账户减仓或清仓成交后，实盘跟着卖。完整规则、文件协议、部署和回退见 [QMT 实盘链路](qmt-live-shm.md)。

| 项目 | 规则 |
| --- | --- |
| 份额换算 | `k = 实盘策略本金 / 50,000`，实盘策略本金 = 上一交易日收盘快照的总资产 − 非本链路持仓市值。`实盘目标 = floor(模拟剩余份额 × k / 100) × 100`。`k` 在周期首次实盘买入时冻结，之后的减仓和清仓都用同一个 `k`。 |
| 买入 | 只跟 `live_start_at` 之后开仓、且当日开仓的模拟周期。每个周期只报一次买单，限价不高于参考价 × 1.005；10 秒未全部成交即撤单，不追价、不补买。 |
| 减仓 | 模拟减仓成交后实盘目标变小，卖出差额，限价不低于参考价 × 0.995；同一目标当日只报一次。 |
| 清仓 | 模拟周期确认平仓后才发清仓单；模拟卖单还在等待（如 T+1 或隔夜复核）时实盘也等待（`SIM_WAIT_EXIT`）。清仓单 8 秒未成交撤单重报，重报前等撤单冻结的份额解冻；限价地板从参考价 × 0.98 起，每次重报下调 0.5%，最低 0.90，当日最多 6 次。 |
| 可卖份额 | 只卖本链路买入并持有的份额，不超过账户可卖量。可卖日在开仓时冻结，取模拟批次的可卖日（买入的下一交易日）。 |
| 红灯 | `RED` 且快照有效：暂停新买并撤销未终结的买单。快照读不到或超过 180 秒：暂停新买，不主动撤单。红灯期间开出的模拟周期（`sys_risk_at_open`）永久不跟。卖出、撤单和回执不受影响。 |
| 新开仓前提 | `trigger_boundary=full_auto`；心跳不超过 15 秒、链路 `ACTIVE`、QMT 在线且未急停；只有一台电脑在发心跳；快照不超过 30 秒且账户尾号一致；开盘核对通过（总资产偏差不超过 5%、持仓份额一致）。`EXIT_ONLY` 只出卖单。 |
| 保险丝 | 服务器单笔不超过本金 × 25.5%，当日买入合计不超过本金 × 90%、最多 10 笔；本机和 QMT 另有单笔上限。保险丝不改变策略结果。 |

实盘的止盈止损效果取决于模拟账户：门限在工作台修改后作用于模拟账户，再经模拟的卖出传到实盘。实盘卖出发生在模拟成交之后，成交价与模拟触发价之间有执行偏差，实盘净收益以 QMT 成交回执和[实盘记账](qmt-live-shm.md#实盘记账中的策略退出指标)为准。

## 8. 手动回测、三日触达和盘后评分

| 模块 | 算法与公式入口 |
| --- | --- |
| 手动节点回测 | `stock-v4-manual-v1` 私有场景导入或已保存报价。独立资金、策略节点、交易日历、手数、T+1、费用和版本，历史修订可以重放。通用模块及节点算法见 [manual_portfolio](../modules/strategy_hermes/manual_portfolio.py) 和 [CLI](../modules/strategy_hermes/manual_backtest.py)。 |
| 三日触达 | `R=报告后第一个交易日开盘价`，用三个交易日非复权最高价。任一日 `high>R` 计触达（严格大于），百分比为 `100×触达/有效样本`。窗口未完成、缺交易日和缺价另计。实现 [three_day_touch.evaluate](../modules/strategy_hermes/three_day_touch.py)。 |
| LEFT/RIGHT | `left_v3.2_tushare_adj` / `right_v3.1.2_adj` 的特征使用复权价格（历史归档保留 `left_v3.1.2_adj` 读取兼容）；LEFT 相对强度采用 Tushare 申万二级行业（空时回退一级）成分股 5 日复权等权平均收益，评分计算与开盘啦彻底解耦。映射 `R(x,a,b)=100×clamp((x−a)/(b−a),0,1)`，条件项为 0 或 100，缺值沿链路保留空。LEFT 权重按洗盘、收敛、安全、阻力、均线状态、周线、相对强度为 `20/15/15/15/10/10/15%`。RIGHT 权重按趋势、斜率、阻力、安全、记忆、效率为 `20/15/20/15/15/15%`。结构筛选 `structure_watch_v2` 按自身条件和结构分排序。两侧评分只用于盘后参考。细项公式见 [v3.1.2 特征输入](../modules/strategy_hermes/stage2/left_right_features/model_inputs_v312.py)、[评分合成](../modules/strategy_hermes/stage2/left_right_features/scores.py) 与 [结构筛选](../modules/strategy_hermes/structure_screen.py)。 |
| 人工真实成交 | 已发生的人工登记与对账，使用独立账本和鉴权入口。[actual_trades](../modules/strategy_hermes/actual_trades.py) |

`structure_watch_v2` 两类观察共用以下门禁：六日双分均可用且质量 `≥0.60`，最新 RIGHT 趋势分 `≥80`、双侧安全分 `≥60`，RIGHT 两日净增默认 `≥3` 分且当日上升，趋势与斜率的两日加权贡献净改善。价格用完整的 20 日日线，20 日成交额中位 `≥2,000` 万元、当日 `≥3,000` 万元，最近 10 日复权因子相同，当日复权收盘上涨且在 MA20 上方、默认偏离最多 10%。整理后刚转强另需前 5 日高低比减一 `≤12%`、当日收盘处于前 5 日高价的 `98%–105%`。回踩后再转强另需前段 6 日高点至随后 4 日低点回撤 `2%–12%`，最近 5 日低点 `≥MA20×95%`。LEFT 参考分默认 70，用于软确认，其他软项包括成交量和波幅收敛。[结构筛选实现](../modules/strategy_hermes/structure_screen.py) · [评分特征公式](../modules/strategy_hermes/stage2/left_right_features/model_inputs.py)

## 9. 系统架构与数据流

OCTOP 非正式观察使用 5 小时配额的 45% 警戒线。配额文件先验证同步年龄不超过 300 秒、采样与最近调用滞后不超过 120 秒，以及来源年龄不超过 18000 秒（无最近调用时间时为 1800 秒）。通过后，旧采样跨窗口重置且最近调用严格早于重置时才推导用量为 0；最近调用缺失或落在重置时刻及之后时返回无有效读数并记录 `STOCK_NATIVE_QUOTA_RESET_UNREFRESHED`。无有效读数沿用当前继续运行策略；正式五轮和已开始轮次不受配额熔断中断。详见 [OCTOP 原生研判](octop-native-automation.md)。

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
| Stock API / 原生 MCP | `python -m modules.strategy_hermes.runtime api`。鉴权、OCTOP 轮次协议、工作台查询与队列提交。工作台「系统管理 → ETF 映射与白名单」通过 `GET /api/v2/workspace/etf-mapping` 与 `/etf-mapping/export`（[etf_mapping_overview](../modules/strategy_hermes/etf_mapping_overview.py)）只读展示全量白名单分层、板块穿透完成度、需人工核验项及 4 类 CSV 导出。「系统管理 → 行情与数据采集」（原「ETF 数据采集」升级，旧路由与深链接兼容、默认选中 ETF 视图）通过 `GET /api/v2/workspace/market-collection` 及 `/items`、`/export`（[market_collection](../modules/strategy_hermes/market_collection.py)）在单个 `REPEATABLE READ, READ ONLY` 事务内只读聚合四张状态卡、个股四层准入、互斥归因、四时钟与快照校验 CSV；ETF 视图嵌入原 `GET /api/v2/workspace/etf-collection`（[etf_collection](../modules/strategy_hermes/etf_collection.py)）展示板块穿透所用各类数据的入库情况、ETF 逐只 20 日日线与 ATR20 读数、定时维护窗口执行记录；`POST /api/v2/workspace/etf-collection/backfill` 只向维护队列提交一个 `operator_history` 日线补采任务，见 [ETF 资料维护](etf-reference-maintenance.md) 与 [数据更新与补采](data-updates.md#行情与数据采集监控第一期)。采集/QQ/调度在 API 容器关闭，由唯一 worker 处理。 |
| Stock worker | `python -m modules.strategy_hermes.runtime worker`。负责行情、调度、研判发布、自动模拟、维护和队列，只运行模拟账户（`HERMES_EXECUTION_BACKEND=sim`）。复核报告只在工作台点击「生成报告」（`POST /api/v2/workspace/review-report`）后生成：API 在 `snapshot_state` 登记 `review_report_request`，worker 每 5 秒检查一次，把当时最新一份已发布报告写成 `runtime/tmp/worker/reports/latest-report.json`。新闻窗口在独立的新闻线程采集（自己的桥接连接和数据库锁），见[新闻窗口](news-pipeline.md)。收盘后把已发布报告投影为候选并补 T+1 标签，见[研判对比](candidate-validation.md)；工作台同时经 `GET /api/v2/workspace/restriction-impacts` 只读展示全链路 25 项交易限制规则的事后影响。正式 ETF 行情在交易时段按 5 秒节拍，深度计划只覆盖当时需要撮合的订单并冻结订单 ID，盘口单批最多 100 只。夜间、盘后、回测及供应商请求使用各自的任务容量和预算。 |
| PostgreSQL | 正式使用 `stock_v4_stage2` schema。`round_tasks` 管理轮次、任务状态与租约；`v22_accounts` 保存账户配置和账本，`v22_receipts` 保存事件 ID 和摘要，`v22_quotes` 保存有价证据。报告与关联账户变更、回执及待投递事件事务提交；市场快照和对应 Outbox 也事务保存。报告全文在 `events`，工作台和研判前序读取由触发器维护的 `report_summaries` 轻量投影。 |
| 实盘链路 | 独立于容器运行。`hermes-live-follow` 读 Redis 中的模拟周期，按实盘资金换算份额，经 SFTP 向 Windows 发指令与撤单；Windows `pending_relay` 转发指令并附带 `HERMES_POS` 的柜台 `sysid` 经共享内存交给 `HSHM-2.0.4` 执行（2026-12-12 待发布）。模拟投影附交易日历，跟单冻结交收日、校验回执并持久补发撤单。PC 仅按已有撤单及健康委托帧间隔 20 交易秒最多补撤两次。模拟 `WAIT_EXIT` 等待、`CLOSE_ALL` 实时快照价阶梯追单与解冻等待（`WAIT_UNFREEZE`）、券商端手工撤单自动锁定（`MANUAL_INTERVENTION`）及外部平仓同步（`EXTERNAL_SELL_SYNC`）均在 `live_follow` 本地账本闭环。`hermes-qmt-position-sync` 把 QMT 持仓快照写入 `qmt_live_snapshots`，并把当日及最近 7 日收盘快照中的策略成交幂等写入 `actual_trades`，「实盘记账」页按 ETF 和周期匹配同步服务从 SQLite 只读提取的冻结系数，用模拟剩余份额换算跟单目标，再与 QMT 持仓、实盘账本核对。系数缺失时显示待核对。「策略持仓」复用相同周期匹配。`v22_views` 提供策略成本、门限和行情时间，`qmt_position_sync` 将退出基础线随对账行只读返回，Web 展示止损、保本、首次止盈、移动止盈和采样价差。详见[展示口径](qmt-live-shm.md#实盘记账中的策略退出指标)。开盘核对未通过或需解除人工锁定时，控制台「一键对账」经 SFTP 请求独立服务 `hermes-live-follow-rebase` 核对并重建当日基准。见 [QMT 实盘链路](qmt-live-shm.md)。 |
| Outbox / Redis / QQ | Redis 投影由专门子进程消费已提交 Outbox，多次投递按幂等键及版本处理，保留投递/积压状态。QQ 通过受控 OCTOP 桥接投递，重试使用原通知。模拟账户的成交、撤单与候补转待买通知由 `v22_execution_notices.py` 在账户事务内生成并写入 Outbox。全市场行情读取和长维护任务与前台查询容量分离。 |
| 盘中风险红灯 | worker 内独立线程 `intraday-breadth`（[intraday_breadth](../modules/strategy_hermes/stage2/intraday_breadth.py)，经 `runtime.py` 注册，官方采集开启时运行）。交易日 09:25–11:31、12:59–15:01 每分钟采开盘啦 018 一次、041 全部分页，存 `supplier_market_batches`（`scope.purpose=intraday-breadth / intraday-boards`，含 `trade_date/minute`），请求经 `RequestLog`（`intraday-breadth:<日>:<HHMM>`、`intraday-boards:<日>:<HHMM>`，来源 `kaipanla:018:intraday`、`kaipanla:041:intraday`）。不写研判轮次快照；全景、新闻板块榜、LEFT/RIGHT 与热门板块读取均排除这两类批次，`MacroRefresh` 的 900 秒 018 不变。09:25–15:01 每分钟（含午休）由已存样本重算状态，写 `snapshot_state(dataset=intraday-risk)` 与 Outbox，Redis 子进程写 `<redis_prefix>snap:hermes:intraday_risk`；状态变化时写 `sys_risk` 账户事件。重启后由已存样本得到同样状态。「大盘全景」显示该快照。 |
| 供应商 | TickFlow 提供 ETF 行情、盘口、ETF 日线与除权因子，开盘啦提供市场/板块快照及指数 K 线，Tushare 提供 ETF 目录、成分权重、规模和个股盘后资料，Findesk 可选补 IOPV（不参与板块研判，不计入报告缺失告警）。保留源时钟、原始回执和规范化快照，单项延迟及缺覆盖影响相应判断。共享传输默认请求 gzip 并在解压后按同一 4 MiB 上限校验；TickFlow 5 秒 ETF 行情与盘口由唯一 worker 复用一条空闲不超过 20 秒的连接，每次调用仍是一次物理请求，失败即丢弃连接、不隐式重试。 |
| 运行与发布 | 执行机通过 1Panel 的 `stock-system` 运行独立 Web/API/worker，OCTOP 独立运行。源码与文档在独立 Git 工作树，运行容器使用批准的镜像摘要。测试与生产分别持有自己的数据库、Redis、运行空间和通知配置。生产迁移当前为 `0031`（`0030` 为 `supplier_market_batches(provider,endpoint,collected_at)` 索引；`0031` 新增独立只读研究模块 `modules/stock_penetration/` 的 18 张 `stk_pen_*` 表，由 `STK_PEN_ENABLED`/`STK_PEN_SAMPLING`/`STK_PEN_FIXED`/`STK_PEN_EXIT_REPLAY` 四开关控制，默认 `false`；状态源门禁仅核验日级 `tushare:stock_st` 与 `tushare:suspend_d`，忽略盘中临停覆盖门禁并保留显式事件过滤）。 |

一次轮次按 `round_tasks` 的日期、slot 和 `report_id` 定位，查报告中的映射版本、快照 ID、事实截点和候选，沿同 ID 的账户事件和接续订单核对盘口时钟、成交、FIFO 与等待原因。Redis 与 QQ 回执通过 `outbox.event_key` 及投影修订复核。事件同 ID 同摘要可重试，冲突要回滚。实体状态以 PostgreSQL 为准，Redis 补投读取已经提交的回执。[调度](octop-native-automation.md) · [写入事务](../modules/strategy_hermes/stage2/postgres.py) · [账本与重放](../modules/strategy_hermes/stage2/v22_replay.py) · [Outbox](../modules/strategy_hermes/stage2/outbox.py) · [Compose](../deploy/docker-compose.prod.yml)

### 9.1 工作台「轮动与机会」跨日矩阵与全周期穿透视图

「轮动与机会」页（[rotation_overview.py](../modules/strategy_hermes/rotation_overview.py)、[workspace_web.py](../modules/strategy_hermes/workspace_web.py)、[app.js](../web/app.js)、[rotation-overview.css](../web/rotation-overview.css)）沿用全站「纸感研报」视觉令牌，按只读 `REPEATABLE READ READ ONLY` 事务聚合 `OCTOP-ETF-3.5.1` 的多周期观察信号，零外部 HTTP 请求、零写入副作用：

- **观察窗口与零重载切换**：默认打开 **5 天（25 个正式轮）** 跨日矩阵，前端一次获取近 5 个交易日快照后支持在 **1 天（9 节点交错轴：5 正式轮 + 早盘 09:41:15 放行 + 轻轮 + 午休折叠）/ 3 天（15 轮）/ 5 天（25 轮）** 间即时切片切换（不重复请求 `/overview`）。
- **0–N 动态多持仓弹性守卫舱**：按当前持仓与在途买/卖单数量自动切换布局（`0 → 44px 单行空仓条并可展开近期已结清`，`1–2 → 双列卡片`，`3–6 → 7 列紧凑守卫表`，`>6 → 限高内部滚动`），按 `ALERT`（预警）→ `INFLIGHT`（在途）→ `NORMAL`（平稳）自动置顶，支持「仅看预警/在途」「折叠平稳持仓」及卡片/表格手动切换。
- **机会板块晋级与分钟斜率舱**：展示跨日相位单字印章矩阵、窗口活跃天数、1m/3m/5m 分钟扫描斜率微柱（读取 `opportunity_scans` / `supplier_market_batches`）、迷你趋势折线、首选载体 ETF 排名与门控结论（优先读取 `entry_opportunities`，否则回退席位占用/红灯/禁追高/待核验）。
- **C 全周期板块穿透详情**：点击任意持仓或机会行「详情」调用 `GET /api/v2/workspace/rotation-sector?sector_id=...&days=1|3|5`，返回 5 日连续涨幅与超额双线序列（含市场中位数 min–max 区间带）、`N×5` 二维穿透表、选中日正式轮与轻轮定性依据、载体 ETF 日线 MA20/ATR20（`supplier_daily_bars`）与日内分时 VWAP（`v22_quotes`）、以及 5 行准入/退出核验表（`PASS / WATCH / BLOCK`）。原单日 `GET /api/v2/workspace/overview` 保留全部既有字段并新增 `rotation_board`（支持 `?days=1|3|5`，默认 `5`）。

## 10. 修改公式时的入口与验收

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

## 个股双账户前向模拟（dual-v1.1，默认关闭）

[完整方案和运行口径](stock-dual-paper.md)。原 v1.4 锁榜后合并成分，按主权重、相对强度和量价计算 PURE。牛、震荡、熊分别取 25/45/30、35/35/30、45/20/35。FUSED 取 70% PURE 单帧分和 30% 固定 RIGHT。首见起最多 30 秒，五秒重排、连续两帧确认。每户五万元独立占款、成交和退出。同一 worker 处理，迁移 0033 新增独立账本、帧、事件与日结，沿用数据库 Outbox 和 Redis 广播。熊市准入 `stock-entry-v2` 单独检查母基报告涨幅、冻结最高涨幅和实时涨幅，主组 2.5%，观察组 2.75% / 3.0%。盘口和证券资料并行采集，决策前复核共享报价。观察组独立记账，随主组事务持久化。四轨研究与 QMT 交易通道保持隔离。

### 个股穿透验证工作台 v2.1

[工作台查询](../modules/stock_penetration/board_view.py) 在工作空间鉴权后，用一次 PostgreSQL 只读可重复读事务合并账户、日结、跨期事件、动态排名和四轨研究。页面默认 FUSED，机会日期与账户区间独立。切户只查询，REPLAY 展示研究收益率，ALL 按模式及策略修订分组。原四轨研究详情、个股规则追踪及月度对账入口保留。

[成交说明](../modules/stock_penetration/dual_service.py) 在撮合后复用帧内行情和已提交的 etf-live 快照，增加主母基端点及缺口说明。仅扩展原 JSONB，无新表、定时器、供应商请求或发单通道。[核算、导出与回退](stock-dual-paper.md#工作台-v21)。第一期另随帧事务写入最小帧诊断 `summary.diag_v1`（仅缺失/被过滤证券），`RequestLog` 新回执携带运行空间 `ns`，供「行情与数据采集」页还原归属与卡点；零 DDL、零新增供应商请求、零交易漂移，排名、撮合与风控不变，见[帧诊断](stock-dual-paper.md#帧诊断-diag_v1)。

## 策略与模块开关（迁移 0035）

系统管理分设 ETF 交易规则与风控、个股策略与模块开关，两侧各有独立止盈止损门限页。研究页面只读。Web 通过 workspace_web 调用 strategy_policy 和 module_policies。Worker 的 module_supervisor 负责独立盘前调度、就绪检查及回执，单进程复用已有 stock-penetration 和 qq-outbox 周期线程，关闭态停止业务领取。双账户在采集后、撮合前复核模式和版本。新闻按命名空间与交易日冻结。应用端同步状态与 QMT 实盘闸门分别维护。


系统管理的 ETF 交易规则与风控页接入版本预览、预约、撤销和试算。ETF 与个股以独立总账复用规则明细、覆盖和分段汇总。market_stream.WorkspaceHandler 经独立鉴权后，使用 tracking_broadcast.TrackingBroadcast 合并相同路径和查询串的并发追踪读取，单次查询的响应只发给该组连接。既有 Redis Outbox 与共享 WebSocket 继续分发数据变更通知。账户事务持久化政策、影子和决策日志。后台 worker 监督独立重放进程，HTTP 服务仅受理及读取任务。详见[策略与口径](strategy-policy.md)。

## 轮间证据、复核与研判验证

[研判验证 v1.2](research-validation-v1.2.md) 通过四个独立开关分阶段启用。轻轮只读公共行情及正式映射。正式轮可在候选筛选前加入同日机会，经原筛选和容量保护复核。后台从已记录轻轮和已发布正式轮建立研究样本、公共分钟需求及可修订的结果。交易引擎不读验证表。迁移为 `stage2/migrations/0040.sql`。
