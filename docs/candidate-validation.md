# ETF交易规则追踪：买入顺位与 T+1 结果（原「研判对比」）

两类追踪页的每条限制增加「规则与参数」链接，顶部增加研究策略入口；与管理页共用规则编号和名称。点击直接显示对应生效参数、预约与历史，固定规则显示实际指标及版本调整说明。详见[规则目录与精准编辑](strategy-policy.md#规则目录与精准编辑)。

## 个股交易规则追踪的刷新方式

`stk-pen-rule-tracking-v4` 将三日先达 +2.2% / −2.0% 与动态退出分列，将非入场母基阶段（`STK_SIGNAL_PHASE_OR_REUSE`）单列为诊断，并对母基轨道保留 `REPLAY` 因果模拟净收益；所有 `ENTRY_BLOCK` 规则单日 `dedup_primary` 均按当档席位上限封顶，跨规则总账新增虚拟席位上限 `5` 席，分类卡主数字展示归属总账值并内联每条规则的双边规避/丢失金额或 T+1 避跌/踏空笔数。两榜同股率只在纯榜和融合榜都有首选标的的样本中，统计两榜首选相同的比例。个股门限收益只取有个股版本且已退出的样本（严禁使用 ETF 门限）。未成交的拦截事件保留触发原因，缺入场价不以收盘价补算。母 ETF 参数仅用于 ETF 对照。图表累加每日均值，缺值断线。研究页按共享连接的 `datasets/stock-penetration` 更新刷新。详见[门限与对账](stock-exit-thresholds.md)。

页面和 CSV 导出按请求读取已保存的研究记录，不触发行情采集。新轮次入库、历史回放补齐、成交或退出记录修订、日线补采、交易日历与策略参数变化，都可能影响相同日期范围的结果。系统核对实际计算输入，内容一致时复用四轨模拟和规则归因。账户最新市值单独变化时无需重算。每次响应仍按读取时刻显示当前生效的门限，历史事件继续按各自的决策时点取值。

首次访问、输入变化或结果被淘汰后，下一次读取会执行模拟。重启 API 会清空内存中的结果。持久数据和历史回放口径保持不变。

> 工作台研究侧边栏已归类为「市场与板块」「基础信息」「大盘-板块-ETF穿透-个股穿透」三组；原「研判对比」更名为「ETF交易规则追踪」，原「实盘记账」更名为「ETF穿透实盘记账」，并新增同口径的「个股交易规则追踪」（`GET /api/v2/workspace/stock-penetration/rule-tracking` 与 `/rule-tracking/export`）。规则变更时须同步更新对应交易规则追踪与离线 EXCEL 对账本：离线 EXCEL 对账本判定止盈止损门限在牛/熊/震荡行情下是否合理，交易规则追踪判定相应规则是否合理。**v226（`restriction-impact-v6`）新增规则**：`PRIORITY_DEMOTION_BLOCK`（顺位硬拦截）、`SKIP_ADD_EXTREME_PANIC`（极端恐慌闸门拦截低位加仓）、`T0_CLOSE_RECOVERED_CANCELLED`（T+0 收盘解锁硬止损）与 `SUPERSEDED_BY_STAGED_ADD`（分批加仓撤销 T+0 硬止损），并在 `rule_dimensions.detail()` 和离线月报 `GUARD_REASONS` 中同步登记；双批次成交自动归入同一闭合周期加权计算。

用来回答“AI 的选择和买入顺位有没有提高胜率”。每轮发布后，程序把「新增」「加强」板块里 AI 选中的 ETF、进入买入队列的 ETF，以及同板块可执行但未选的 ETF（对照组）记下来，再用之后的日线判断它们先触达止盈还是止损。记录在收盘后生成，不经过研判和下单路径。

## 记录什么

| 表 | 内容 |
| --- | --- |
| `candidate_rounds` | 已处理的报告，每份报告每个引擎（目前为 `AI`）一行，防止重复投影 |
| `candidate_scores` | 每个候选 ETF 一行：轮次、板块、状态、是否被选中、是否进入买入队列、队列位置、AI 原始顺位、降级原因，以及特征（板块涨幅及变化、上涨占比、ETF 涨幅、匹配成分加权涨跌、上涨权重占比、已知暴露、成交额、涨跌幅限制） |
| `candidate_outcomes` | 按标签版本记录结果：T+1 开盘、T+1 收盘、3 日最高、3 日最低、最后收盘相对参考价的涨跌；先触达哪一边；账户是否实际成交 |

**降级来源：**

- `RECORDED`：报告发布时程序已经记录的降级（`priority-demotion-v1` 之后）。
- `SHADOW`：对更早的报告，用同一套规则离线回放得出的结果，只用于比较，不影响历史。

**账户状态（对齐实盘执行）**综合 `v22_accounts`、`qmt_live_snapshots` 和 `actual_trades` 判定：实盘已跟单或 `actual_trades` 有当日买入记 `FILLED`；红灯期间开出（`sys_risk_at_open=true`）记 `SKIP_INTRADAY_SYS_RISK`；跟单快照明确跳过记其原因；`2026-12-07` 起存在实盘同步且未跟单的周期记 `LIVE_NOT_FOLLOWED`；未成交订单记订单状态或跳过原因（例如 `SKIP_ACCOUNT_LIMIT`）。查询汇总与导出时实时叠加最新实盘执行状态。

## 标签口径（`touch-2.2-2.0-3d`）

- **参考价**：报告冻结时该 ETF 的报价。
- **起算**：T+1 起逐日看日线，T 日买入后当天不能卖。
- 开盘已越过止盈线 +2.2% 记止盈，开盘已越过止损线 −2.0% 记止损。
- 开盘未越线时，按当日最高价、最低价判断；同一根日线两边都触达，记同日双触（`BOTH`），因为日线看不出先后。
- 3 个交易日都没触达，记未触及（`TIMEOUT`）。没满 3 个交易日且未触达的，记待定（`PARTIAL`）。
- 改动止盈、止损或天数时，新建一个标签版本，旧标签保留。

## 日线来源与存放

- 来源：[ETF 资料维护](etf-reference-maintenance.md)每天存下的 TickFlow 不复权日线（`provider=tickflow`，`endpoint=etf_statistics_daily`，按产品存放）。研判对比自己不发请求。
- 2026-12-15 之前使用 Tushare `fund_daily` 按交易日整日拉取（`endpoint=fund_daily_market`），这些批次保留但不再读取；已完成的标签不重算。
- 请求预算：每次请求经 `collection_requests` 记账，同一交易日、同一页每天最多尝试 1 次。

## 运行时间

worker 的维护线程每 5 分钟检查一次，交易日只在 09:00 前和 15:10–23:30 运行，非交易日全天可运行。每次依次：

1. 投影最多 2 份新报告；
2. 读取已入库的日线。某交易日的日线由次日 05:00 的维护任务入库；尚未入库的交易日显示为等待日线，不会把该日记成没有日线。已入库的交易日里某只 ETF 没有日线（停牌或来源不提供）记 `NO_BAR`；
3. 给所有待定候选打标签。标成 `NO_BAR` 的候选在对应交易日日线补齐后会重新打标签。

状态显示在运行状态的 `candidate_outcomes` 中。只有开启官方采集时才会拉日线；不开启时只投影报告。

## 查看

- 页面统一用「旧规则 / 新规则」称呼两种排序：
  - **旧规则（AI 研判，实盘现行）**：OCTOP AI 专家逐板块研判后给顺位，只用行情、板块成分和 ETF 资料，不读新闻。实盘按它执行（受盘中风控与档位仓位约束）。
  - **新规则（影子）**：程序按 `rule-engine-v1` 公式打分排序，用同一份冻结数据加板块新闻热度（新闻分占 20%）。12-07 起有新闻数据，此前新闻分为 0。不下单，只对照。
  - 「新闻热度是否有用」表只看旧规则的买入队列，按买入时该板块的新闻热度分组比较结果，用来判断新规则里的新闻分是否有效。
- 工作台「研判对比」页只放收益对比：
  - 顶部三项：AI 买入队列和规则引擎队列的先止盈率（附已判定数和 T+1 均值），两者第 1 顺位相同的轮次数。
  - 「收益对比」图：按交易日累计 T+1 收盘涨跌（每天取当日各轮候选的平均值），可切换「队列第 1」和「全部入队」，AI 和规则引擎各一条线。累计值只用于比较两种排序，不代表账户收益。
  - 「按队列位置对比」：队列第 1、2、3、4 及以后，两种引擎的已判定数、先止盈率和 T+1 均值。
  - 「按板块新闻热度对比」：仅买入队列。
  - 「交易限制规则影响：规避风险 vs 丢失利润」：见下文同名小节，按五大类 25 项规则汇总全部入场拦截、撤单、提前卖出、转弱延迟卖出与实盘未跟周期（含原「红灯期间入场：模拟买了、实盘没跟的周期」及当日实盘本金折算明细）的事后表现和去重净贡献，支持分类筛选、隐藏未触发规则、下钻逐笔明细和 CSV 导出。
- 逐条候选和逐轮对照不在页面展示，用页面上的「导出候选明细」「导出轮次对照」下载 CSV（UTF-8，Excel 可直接打开）。候选明细含两种引擎的全部候选、队列位置、降级原因、新闻分组、参考价、T+1 / 3 日结果和账户状态；轮次对照含每轮两边的第 1 顺位、队列和重合度。
- 接口：`GET /api/v2/workspace/candidate-validation?start=YYYY-MM-DD&end=YYYY-MM-DD`（页面汇总），`GET /api/v2/workspace/candidate-validation/export?start=&end=`（导出用明细）。默认最近 30 天，最长 400 天。

## 交易限制规则影响对比（规避风险与丢失利润）

「研判对比」页另设「交易限制规则影响：规避风险 vs 丢失利润」卡片，只读已保存账户、候选记录、TickFlow 日线与实时观测报价以及 QMT 持仓快照，零外部请求、无数据库迁移，也不改动模拟或实盘任何下单与风控逻辑。

### 覆盖范围（五大类共 25 项规则）

表中仓位、禁追高、价格带和转弱条件以旧版默认配置为例。当前值在「规则与参数」查阅，历史评价沿用事件时版本。

| 分类 | 规则 ID | 含义 | 评估机制 |
| --- | --- | --- | --- |
| 红灯风控 | `RED_EARLY_BLOCK` | 盘中红灯禁买与撤单（`v225` 起全五轮；`v224` 及以前早午盘三轮，`SKIP_INTRADAY_SYS_RISK`） | `ENTRY_BLOCK` |
| 红灯风控 | `RED_LATE_LIVE_SKIP` | `v224` 及以前尾盘红灯双轨未跟（`sys_risk_at_open=true`）；`v225` 起已停用双轨 | `LIVE_SKIP` |
| 红灯风控 | `RED_OVERLAY_SELL` | 红灯期间持仓按自身与低一档中更紧的保本、止盈、回撤线提前卖出（`trigger_lines=OVERLAY`） | `EARLY_EXIT` |
| 红灯风控 | `SKIP_ADD_EXTREME_PANIC` | 极端恐慌时阻止或撤销低位企稳加仓（v226） | `ENTRY_BLOCK` |
| 档位与禁追高 | `LIMIT_RANGE_ROTATION` | 震荡档持仓+待买上限 3 只、总仓位 ≤70% 本金（`SKIP_ACCOUNT_LIMIT`） | `ENTRY_BLOCK` |
| 档位与禁追高 | `LIMIT_BEAR_DEFENSE` | 弱势档持仓+待买上限 2 只、总仓位 ≤40% 本金（`SKIP_ACCOUNT_LIMIT`） | `ENTRY_BLOCK` |
| 档位与禁追高 | `LIMIT_BULL_OFFENSE` | 强势档持仓+待买上限 5 只、总仓位 ≤90% 本金（`SKIP_ACCOUNT_LIMIT`） | `ENTRY_BLOCK` |
| 档位与禁追高 | `RANGE_NON_BULLISH_DAILY` | 震荡档要求参考价 > MA20 且 MA20 不下行（`SKIP_NON_BULLISH_DAILY_IN_RANGE`） | `ENTRY_BLOCK` |
| 档位与禁追高 | `CHASE_DAY_GAIN` | 弱势档当日涨幅 ≥2.5%、震荡档 ≥2.0% 禁追高（`SKIP_CHASE_DAY_GAIN`） | `ENTRY_BLOCK` |
| 档位与禁追高 | `CHASE_DAY_HIGH` | 震荡档日内最高涨幅曾达 ≥2.0% 禁追高（`SKIP_CHASE_DAY_HIGH`） | `ENTRY_BLOCK` |
| 选基准入与去重 | `PRE_ADMISSION_UNREADY` | AI 明选 ETF 但因已知暴露 <15%、均额不足 500 万元或准入未就绪未入队列 | `ENTRY_BLOCK` |
| 选基准入与去重 | `PRIORITY_DEMOTION_UNFILLED` | 顺位一致性降级到队尾且当轮未成交（诊断项，与其他规则样本重叠，不计入顶部合计） | `ENTRY_BLOCK` |
| 选基准入与去重 | `PRIORITY_DEMOTION_BLOCK` | 按原因、档位或轮次硬拦截顺位降级（v226） | `ENTRY_BLOCK` |
| 选基准入与去重 | `SECTOR_LOWER_RANK` | 同板块多只候选仅取首选代表 ETF（`SECTOR_LOWER_RANK`） | `ENTRY_BLOCK` |
| 选基准入与去重 | `SKIP_ACTIVE_OR_SECTOR` | 单标的已有持仓/在途或同板块已占用（`SKIP_ACTIVE`、`SECTOR_OCCUPIED`） | `ENTRY_BLOCK` |
| 选基准入与去重 | `STOP_COOLDOWN_TODAY` | 硬止损触发当日及清仓当日禁止回购同一 ETF（`SKIP_STOPPED_TODAY`） | `ENTRY_BLOCK` |
| 选基准入与去重 | `DATA_AND_FEED_SAFETY` | 资料未核验、缺备用波动率、事实不达标、方向不符、报告过旧或行情故障停买 | `ENTRY_BLOCK` |
| 盘口与价格带 | `PRICE_DEVIATION_CANCEL` | 撮合价超出 `[−0.25×ATR, +0.35×ATR]` 买入价格带撤单（`SKIP_PRICE_DEVIATION`） | `ENTRY_BLOCK` |
| 盘口与价格带 | `THIN_BOOK_CANCEL` | 卖一深度 <20,000 元、价差 >0.25%、交叉盘、陈旧盘口或停牌重试 3 次撤单（`SKIP_THIN_BOOK`） | `ENTRY_BLOCK` |
| 盘口与价格带 | `LIMIT_UP_OR_CUTOFF_CANCEL` | 涨停无卖盘、方向撤回、候补被覆盖、预算不足一手或 `14:55` 截止 | `ENTRY_BLOCK` |
| 持仓卖出与实盘 | `WEAK_CONFIRMATION_HOLD` | `09:35` 首轮不确认转弱、未跌破 VWAP/昨收、行情超时、尾盘修复清零、隔夜走强撤单 | `EXIT_HOLD` |
| 持仓卖出与实盘 | `T0_LOCK_WEAK_HOLD` | 买入当日 T+1 锁定期出现转弱不计数、当日不可卖（`SKIP_WEAK_T0_LOCKED`） | `EXIT_HOLD` |
| 持仓卖出与实盘 | `T0_CLOSE_RECOVERED_CANCELLED` | 收盘站回止损线并满足缓冲和均价要求时撤销挂单（v226） | `EXIT_HOLD` |
| 持仓卖出与实盘 | `SUPERSEDED_BY_STAGED_ADD` | 分批加仓后按重算止损线撤销挂单（v226） | `EXIT_HOLD` |
| 持仓卖出与实盘 | `LIVE_LINK_AND_FUSE_SKIP` | 2026-12-07 起非红灯模拟周期因链路、对账、人工锁或保险丝未进入实盘 | `LIVE_SKIP` |

前置板块保留（`strength-retention-v1`，每轮最多保留 30 个方向）与深度研判名单（最多 10 个板块）属于板块级研究范围筛选，上表覆盖所有落到具体 ETF 或持仓周期的 25 项交易限制。

### 统一评估公式与去重口径

所有机制统一使用 `rule_impact_cny > 0` 表示规则带来正向贡献（少亏或保住利润），`< 0` 表示负向代价（少赚或扩大回撤）：

- **`ENTRY_BLOCK`**（评估版本 `restriction-impact-v8`）：
  - **双侧透明与卡片总账对齐**：所有规则、分类、机制及顶部汇总同时输出 `avoided_risk_cny`（规避风险，正向之和 `≥0`）、`missed_profit_cny`（丢失利润，负向之和 `≤0`）及 `net_impact_cny`（净贡献）。分类卡片顶部主数字统一展示跨类去重后的总账归属净贡献（`attributed_*`），单类独立额下沉为辅助说明；卡片内每条已触发规则及「规则与参数」跳转提示均同步显示双边规避/丢失金额。
  - **单规则席位封顶与顺位降级诊断（`PRIORITY_DEMOTION_UNFILLED`）**：所有 `ENTRY_BLOCK` 规则（除 `SAME_DAY_BOUGHT` / `UNFILLABLE` 及已单独处理的 `LIMIT_*` 规则外）单日 `dedup_primary` 均按当档席位上限截断，分类内 `ENTRY_BLOCK` 同日同 ETF 去重后同样按当档席位封顶；`PRIORITY_DEMOTION_UNFILLED` 仅作全天五轮排尾诊断，已剔除同板块次选（`SECTOR_LOWER_RANK`）及在持/板块占用（`SKIP_ACTIVE` / `SECTOR_OCCUPIED`）样本，明细标注当轮实因，不计入顶部合计。
  - **跨规则全局总账（`global_primary`）**：同日同 ETF 优先保留已定价的实质交易风控（避免早盘 `0 元` 或 `SKIP_ACTIVE` / `SECTOR_LOWER_RANK` 遮蔽后续 `STOP_COOLDOWN_TODAY`、`PRICE_DEVIATION_CANCEL`），并按账户 5 席位物理上限封顶单日新增虚拟仓位（`SAME_DAY_BOUGHT` / `UNFILLABLE` 不占新席位）；在途 `ADD` 单计入资金预占。
  - **买入价**：取决策时刻（拦截、撤单或报告发布的那一刻）之前最新的保存报价，用卖一价，没有卖一时用最新价。来源是 TickFlow 全池观测和账户自己的秒级报价（`v22_quotes`），两者同时命中时取观测时间更近的一条。报告期跳过的记录，查到的报价不早于候选冻结报价时才采用，否则沿用候选的冻结参考价。成交前撤单若订单已留存撤单时的价格（追高校验的 `last_price`）则直接使用。
  - **因果持仓推演（零未来函数）**：`restriction_impacts` 通过 `_parameters_at`、`revision_history`（`_revision_at`）及 `_holding_day_schedule` 严格按事件发生时刻及后续各持仓日 09:00 盘前**已生效**的三档门限版本（`exit_parameter_sets` / `parameter_history`）、入场前已收盘 20 日 ATR 与前收盘大盘档位逐日调用 `ratchet_v22.reprice` / `apply_parameters`，绝不把后续门限修改回溯到更早事件。同时同步硬止损、保本止盈、目标减半、移动止盈、滞涨退出、持有上限（含实测 ATR 强势豁免延展最多 2 日）及账户佣金滑点。容量计算先重建查询开始前的历史影子占用，再输出区间内的触发。容量影子槽位池排除 `sys_risk_at_open=true` 的历史未跟仓位。每条规则及五大机制卡片按当前策略修订动态标注 `live_connected`（`实盘已接入` / `尚未接入`）。
  - **不可成交**：涨停无卖盘（`SKIP_LIMIT_UP`）以及停牌、缺盘口、交叉盘、陈旧盘口（`SKIP_THIN_BOOK` 的 `HALTED`、`MISSING_BOOK`、`CROSSED_BOOK`、`STALE_BOOK`）没有可买的份额，记 `UNFILLABLE`，影响记 0 元。
  - **同日补买**：被拦截的 ETF 在当天稍后已由账户实际买入，只计买价差：`(拦截时卖一价 × (1 + 滑点) − 实际买入均价) × 实际买入份额`，标记 `SAME_DAY_BOUGHT`。
  - **档位容量上限（受限影子槽位池 + 满额换仓对照）**：对 `LIMIT_BEAR_DEFENSE`、`LIMIT_RANGE_ROTATION`、`LIMIT_BULL_OFFENSE` 按 5 只 / 90% 本金封顶（单只上限 `min(90%×本金/5, 25%×本金)`、剩余空间 ≥10% 本金）维护只读影子槽位池。每次触发先释放已到期或已被真实账户接管的影子槽位，再按原始顺位检查剩余槽位、空间、标的和板块占用：只有真正塞得进封顶容量的候选才按实际可用额度分配影子预算并计入 `LIMIT_BEAR_DEFENSE` / `LIMIT_RANGE_ROTATION` 的 `dedup_primary` 净贡献（同日稍后真实补买时按买价差结算并释放槽位）。超出封顶容量或槽位已满的后续候选（含 `LIMIT_BULL_OFFENSE` 满仓）标 `CAPACITY_FULL`，评估收益率改为 `候选 3 日净收益率 − 同期真实在持组合资金加权净收益率`，`LIMIT_BEAR_DEFENSE` / `LIMIT_RANGE_ROTATION` 的满额换仓对照置 `dedup_primary=false`，不重复累加本金；`LIMIT_BULL_OFFENSE` 每日最多计入 5 只封顶换仓对照。
- **`LIVE_SKIP`**：复用模拟周期结果与当日实盘本金折算盈亏（`red_light_skips` 口径），有实盘折算盈亏时取实盘值，否则取模拟值；`rule_impact_cny = −盈亏`。
- **`EARLY_EXIT`**：卖出均价对比同一周期随后按基础线（`trigger_lines=BASE`）卖出剩余份额的成交均价，没有后续基础线成交时对比卖出日下一交易日收盘价；`rule_impact_cny = (卖出均价 − 对比价) × 卖出份额`。同一周期的两笔红灯卖出各自对应自己卖出的那一半份额。
- **`EXIT_HOLD`**：以拦截时刻报价对比该周期此后实际卖出均价（未平仓部分按账户最新采样价加权折算），按受影响份额折算；`rule_impact_cny = (后续价 − 拦截价) × 受影响份额`。同一周期同一批次（`cycle_id`, `hold_batch`）跨交易日只计一次 `dedup_primary` 与 `global_primary`，避免同一份额被多日重复累加。正向在前端标为「净保住利润」，负向标为「净扩大回撤」。
- **新旧规则对照公平性**：`candidate_outcomes` 额外输出 `leader_queued` 与 `daily[*].leader_mean`（每板块仅取 1 只代表 ETF），收益对比图提供「每板块首选」视图切换，避免新规则单板块多 ETF 权重放大。
- **去重**：同一规则内同日同标的（或同周期）只以首次触发标记 `dedup_primary=true`。每条规则的触发次数列显示总次数与去重决策数；正向、负向、持平、待行情的次数，T+1 均值、评估期均值，规则净贡献与结论全部基于同一批去重决策。顶部合计的判定次数同样取去重决策，入场净贡献按 `(交易日, ETF)` 首次去重求和。买单撤单与 `audit` 同时间戳同原因行自动去重，同一份报告经多个板块重复写入的审计行只算一次。
- **接口**：`GET /api/v2/workspace/restriction-impacts?start=YYYY-MM-DD&end=YYYY-MM-DD`（默认近 30 天，最长 400 天）。顶层 `categories` 返回五大风控机制各自的去重净收益、正负次数、正向率与跨类归因总账贡献；`mechanisms` 返回四大作用环节（入场拦截、红灯早卖、转弱缓卖、实盘未跟）的独立净贡献；`totals` 保留 `exit_net_impact_cny` 并拆出 `early_exit_net_impact_cny` 与 `exit_hold_net_impact_cny`。工作台卡片同步展示 5 张可点击筛选的风控机制收益卡片。实现见 [restriction_impacts.py](../modules/strategy_hermes/restriction_impacts.py)。

## 红灯期间入场的周期（实盘未跟）

盘中红灯期间，模拟账户只放行尾盘轮次的买入并标记 `sys_risk_at_open`，实盘跟单对这些周期永久跳过（[规则](strategy-and-architecture.md)第 6.9 节、[QMT 实盘链路](qmt-live-shm.md)）。「研判对比」页不再单列重复卡片，页面展示已合并至「交易限制规则影响：规避风险 vs 丢失利润」的 `RED_LATE_LIVE_SKIP` 规则（触发详情直接保留模拟份额、盈亏以及当日实盘本金折算系数与份额）；后端只读接口仍保留供内部折算与诊断使用。

- **范围**：模拟账户当前持仓和全部已平仓周期中带 `sys_risk_at_open=true` 的周期，按入场时间倒序。
- **模拟一侧**：买入份额、买入时的卖一价、含费用的入场成本、盈亏和收益率。已平仓为已实现盈亏；未平仓按账户最新采样价计入浮动盈亏，没有采样价时为空。
- **实盘折算**：`系数 = 周期开仓日的实盘开盘基准本金 / 模拟本金`，`估算份额 = floor(模拟买入份额 × 系数 / 100) × 100`，与跟单服务对新开仓的算法相同；`估算金额 = 模拟买入时的卖一价 × 估算份额`；`估算盈亏 = 模拟盈亏 × 估算份额 / 模拟买入份额`。估算盈亏为正表示跳过后少赚，为负表示跳过后少亏。折算不含实盘自身的成交价差、费用差异和不足一手的取整影响。
- **本金来源**：实盘跟单账本，由 `hermes-qmt-position-sync` 随持仓快照上报（`skipped_cycles`）。跟单服务没有记录到这次跳过、基准不可用或同步服务尚未上报时，该周期只显示模拟一侧。
- **合计**：周期数、已平仓与未平仓数、已平仓中盈利数、模拟盈亏合计，以及有本金的周期的估算买入金额和估算盈亏合计。
- 接口：`GET /api/v2/workspace/red-light-skips`，不接受查询参数。代码见 [red_light_skips.py](../modules/strategy_hermes/red_light_skips.py)。

## 代码与测试

[候选记录与标签](../modules/strategy_hermes/stage2/candidate_outcomes.py) · [迁移 0026](../modules/strategy_hermes/stage2/migrations/0026.sql) · [工作台页面](../web/app.js)

```sh
python -B -m unittest discover -s tests -p test_candidate_outcomes.py -v
python -B -m unittest discover -s tests -p test_restriction_impacts.py -v
```

## 新闻热度分组（P2）

「研判对比」页另列「按板块新闻热度分组」：每条候选取同一交易日、报告发布前最近一个已发布新闻窗口中该板块的热度，分为热度前 10、有正向热度（10 名以后）、无正向热度、当时还没有已发布窗口四组，分别统计全部候选和仅买入队列。页面同时列出当天的新闻窗口和最近一个窗口的板块热度。新闻热度只用于对比，不参与买卖。数据见[新闻窗口与板块新闻热度](news-pipeline.md)，接口 `GET /api/v2/workspace/news-windows`。

## 规则引擎影子对照（P3，`rule-engine-v1`）

收盘后，worker 用 AI 当轮看到的同一份冻结数据，加上报告发布前最近一次已发布的新闻热度，按程序规则重算一份顺位草案，记为引擎 `RULE`，和 AI 的候选一样打 T+1 / 3 日标签。草案不发布、不下单，只用于对照。

**板块状态（从上往下，命中即停）：** r 为当前涨幅，c 为较上轮涨幅变化（当天第一轮没有上轮时取 r，即较昨收），u 为上涨占比，m 为成分中位涨幅。

| 状态 | 条件 |
|---|---|
| `NOT_COVERED` | 没有本轮涨幅 |
| `UNKNOWN` | 成分覆盖率 < 0.6 |
| `EVENT_ONLY` | 不在活动方向；正向新闻热度排在前 max(3, 10% 板块数)；r ≤ 0 或 u < 0.5 |
| `NEW` | 不在活动方向；r 排在前 20%；u ≥ 0.55；r > 0；m ≥ 0 |
| `RETREAT` | 在活动方向；负向热度 > 正向热度且 ≥ 4；r < 0；m < 0 |
| `WEAKEN` | 在活动方向；c ≤ −0.5%，或 r > 0 而 m < 0 |
| `STRENGTHEN` | 在活动方向；c ≥ +0.5%；u ≥ 0.5；m ≥ 0 |
| `MAINTAIN` | 其余在活动方向的板块；不在活动方向的其余板块记 `UNKNOWN` |

**ETF 打分（只对 NEW / STRENGTHEN 板块的 READY ETF）：** `S = 0.30×板块强度 + 0.20×新闻 + 0.25×载体 + 0.15×流动性 + 0.10×T+1 适配 − 透支扣分`。板块强度为 r、c、u 在本轮板块中的分位均值；新闻为正向热度分位，热度上升加 10；载体 = 100×(0.4×已知暴露 + 0.4×上涨权重占比 + 0.2×(1 − |ETF 涨幅 − 匹配成分涨幅| / 2%))；流动性为 5 日成交额分位；T+1 适配 = 100×(1 − 当日涨幅 / (0.6×涨跌幅限制))；ETF 比匹配成分多涨 1% 以上扣 15，当日涨幅达到涨跌幅限制的 60% 扣 30。

**顺位：** 每个板块取最高分的 1 只，跟踪不同指数且差 5 分以内的最多再加 2 只；板块按最高分排序。所选 ETF 全部有载体提示（成分与板块反向，或上涨权重不足一半）的板块排到队尾，记 `CARRIER_*`，仍算进队列。

12-04 用 11-30 以来 19 轮试算：板块状态与 AI 一致约 72%，第 1 顺位相同 4 轮。页面「AI 与规则引擎对照」按队列位置并列两者的先止盈率和 T+1 均值，并列出每轮两边的队列。查询参数 `engine=RULE` 可切换整页到规则引擎口径。代码见 [规则引擎](../modules/strategy_hermes/stage2/rule_engine.py)。

## 双账户与四轨的区别

[双账户模拟](stock-dual-paper.md) 只统计前向。个股穿透验证页可切换逐帧双榜和单股证据，查看主母基、全部来源、分项、两帧得分、拦截原因及请求批次。个股交易规则追踪页分开列示账户现状、区间内事件和截至结束日的实验累计指标。规则股次按帧计算，配对分歧按报告去重。原四轨表格仍展示研究样本。


## ETF 和个股的共同统计（调测）

新增市场档位、连续波段、纪元、原始证据质量和跨规则主项。未知档位保留，先选主项再筛选。诊断与持续影子独立列示，规则内和总账的净影响分别导出。详见[策略与口径](strategy-policy.md)。
