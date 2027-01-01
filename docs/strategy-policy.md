# ETF 策略配置与规则追踪

迁移 `0035` 后，策略编辑统一在「系统管理」。ETF 交易规则与风控、个股策略与模块开关两页按研究侧规则名称和编号组织可搜索目录。每条交易限制提供「规则与参数」链接，个股准入门限、PURE 与 FUSED 提供独立入口。点击直接显示对应指标和编辑表单，保留预览、预约、撤销及历史版本。运行状态与开关总览管理 QQ。实盘接入与急停留在本机控制台。

## 规则目录与精准编辑

在「顺位一致性硬拦截」里，勾选框左对齐并紧贴对应文字。关闭「顺位保护」时保留所选内容，停用全局原因和严格降级检查。早盘成交时间门控单独配置。

开启保护后，全局拦截原因适用于全部档位和轮次。严格降级检查按档位和轮次取并集，拦截顺位降级和回退候选。例如只勾选「熊市防守」和「09:35」时，熊市全天五轮检查，震荡和牛市仅在 09:35 检查。「草稿范围」会随勾选更新。要使变更生效，仍需预览、确认预约，并等到生效时间。

`rule-configuration-1` 的只读接口为 `GET /api/v2/workspace/rule-configuration?scope=etf|stock`。目录从两类追踪的 `CATALOG` 复用规则名称、分类和编号，由 `modules/strategy_hermes/rule_configuration.py` 指定编辑入口和参数组。ETF 32 项、个股 15 项限制逐条映射，另列研究策略、门限、建仓恢复与运行模块，共 ETF 40 项、个股 20 项。个股模块的清退检查覆盖主组与门限观察组，持仓和委托分列。新增追踪规则必须补配置映射，完整性测试检查遗漏。

页面链接形如 `#rules/etf/CHASE_DAY_HIGH`，可复制、刷新和登录后定位。管理页支持名称、编号、指标说明搜索和可调/固定筛选；从追踪行进入时带上查询区间、触发次数和单规则估算净贡献，返回时在原筛选结果中定位该行。默认口径说明和当前生效参数分别展示，历史事件仍按事件时版本计算。

ETF 表单按参数组聚焦：容量按单档，禁追高按现价/日高区分；早盘成交、顺位拦截、收盘解锁、隔夜复核分别限定可编辑字段。载入默认、当前或历史配置仅覆盖所选参数，其余沿用已有预约，无预约则沿用生效值。预览核对生效及预约版本，提交沿用完整策略和预览令牌。跨组操作使用「全部 ETF 交易参数」。旧账户尚无对应参数时显示修订不支持。切换规则或会话后，旧请求和旧表单的写入失效。

止盈止损链接直接嵌入现有 ETF/个股门限编辑器。模块项仅展示所选模块。T+1、产品与盘口硬约束、v1.4 冻结选股阈值及权重显示指标和版本调整说明；流水线开关控制整个阶段。新增目录不改变这些算法或增加运行期数值开关。

页面入口 `web/rule-configuration.js` 与 `web/strategy-policy.js`；沿用原 API 写入和共享行情广播，无新增定时器、供应商请求、后台执行任务或数据库迁移。月表增加同源「规则配置索引」。发布时 API、Web 与月报脚本一起更新；回退恢复上一组代码和静态资源，已预约版本沿用原存储格式。

## 分阶段启用

| 环境变量 | 生产默认 | test 和 development 默认 | 范围 |
| --- | --- | --- | --- |
| ENABLE_RULE_DIMENSIONS | true | true | ETF 和个股的扩展统计、配套月表 |
| ENABLE_STRATEGY_POLICY | true | true | 策略预览与预约 |
| ENABLE_POLICY_SIMULATIONS | true | true | 新试算请求与 worker 领取任务 |

API 和 worker 读取同一套开关。显式设为 false 可关闭对应入口。关闭预约入口后仍可查看和撤销已有预约，未撤销的预约仍会到期执行。生效政策、在途订单和旧持仓按各自冻结规则处理。策略或试算开启后记录账户决策事件，已生效的政策继续保留证据。关闭试算前先取消或等候任务终结。

## 追踪口径

- ETF 的 restriction_impacts.read 与个股的 rule_tracking.read_rule_tracking 在形成主项后调用 rule_dimensions.enrich。规则内使用 dedup_primary，跨规则入场使用原先的首个非诊断拦截，其他机制使用规则主项，统一导出为 global_primary。点击档位或区间可以检查原始事件。筛选不重选主项。
- 金额以元计，先取事件分值再求和。未定价样本在计数中保留。正向率的分母为已判定主项。诊断、影子、双账户研究与总账分开。相同标的同日跨规则可能重叠，不累计各规则独立评价为总账。
- 大盘按北京交易日 09:00 前已保存的指数序列和前一交易日，用 DUAL 分类器补算。缺失或回退为 UNKNOWN。execution_regime 和 entry_regime 分列，旧资料缺项留空。计量采用触发日，周一为自然周首日，波段按完整日历相邻交易日切分，区间外的已知边界保留。限 400 天跨度。历史政策纪元按修订、政策版本和门限历史分段。个股研究另保留策略版本及模式。
- 盘前事件已有冻结档位时优先使用。历史震荡回退缺少分类证据时保留 UNKNOWN。各规则按定义变化单独切分左闭右开区间，其他参数改变不会截断本规则。启用前、停用后的对照与执行主项分列。日均金额按区间交易日数计算，包含零触发交易日，完全未定价时留空。
- 鉴权后，同一工作台、路径和原始查询串的并发 GET 共用首次读取的时点。适用于 ETF 追踪、个股追踪和个股追踪导出。首个请求持有一个 GET 读槽和一个请求线程，其余连接移交给本次读取，响应序列化一次后广播。工作台最多另接 3 个这样的连接，首个请求开始 22 秒后不再接受合并，发送阶段共用 2 秒时限。额外同键请求超限返回 503。完成后清理分组，下次重新读取。页面更新仍由原有共享 WebSocket 通知，未新增 Redis 主题、定时器或回源。
- GET 仅读数据库。ETF 和个股使用各自的进程内计算缓存，计算输入含作用域、范围、日历、规则数据及行情水位。每类最多 8 个缓存结果，每个 4 MiB，每类最多两个计算者。到达计算层的不同查询若解析成同一快照，另允许一个等待者，最多等待 6 秒。数据准备和解码仍有成本。超载返回 503 HTTP_BUSY。维持 8 个同步请求、4 个 GET 读槽、Nginx 30 秒限制。
- ETF 评估版本 restriction-impact-v6 在统计有容量拦截的区间前，先用既有账户审计与被引用的候选还原更早的容量占用。先前事件只更新影子槽位，不进入本期明细、门限版本清单和贡献。按月和跨月使用相同的初始语义。
- 待评估主项按 pending_reason 分类。个股报价缺失、时差超限、入场窗口无效、选股范围外、被拦截无有效成交退出和母 ETF 日线或结果未齐分别列示。页面支持筛选和点击原因下钻，CSV 与月表保留原因代码、说明和总账主项。无可用入场证据的样本保留原状态，次日收益仅作研究参照。
- 新版 CSV 的 rule_cny 与 global_cny 对应月表「规则主项」的规则内元与总账元。「规则贡献」按口径分别求和。加入前无完整证据显示未评估。持续影子给出判定差异，尚无成交收益配对。

## 配置目录与生效

策略作用域为一个 v22 账户命名空间。`P0` 和 `etf-policy-1` 按事件发生时的账户修订解析隐含规则。v225 仍支持原七类字段。v226 增加 `etf-policy-2`，由 `strategy_policy.normalize_policy` 生成可编辑副本。历史策略、摘要和账本保留原值。比例在接口中使用十进制字符串，页面显示百分数，偏离带使用 ATR 倍数。预览与盘前切换共同检查队列、BUY、ADD 及持仓正数补仓预占。

- 顺位硬拦截作用于所有档位和轮次。额外严格检查在配置档位或时间命中时执行，早盘成交门控单独开启，默认 09:41:15。
- 分批限两笔，首笔 30% 至 70%，余款给第二笔。关闭后按整笔预算建仓。模拟额度可高于本机单笔保护，跟随器可整笔拒单，执行端限额独立。
- 仅隔夜 STOP_LOSS_HIT 按事件时账户规则或显式枚举执行。LEGACY 截止 09:40，V226 默认截止 09:45，DISABLED 从首个有效行情进入撮合。急跌仍优先退出。撤单保护线与复核共用模式。T+0 收盘解锁独立控制。
- 历史追踪按规则定义划分区间。月表按事件时有效的策略版本及校验器列示。局部评估按需加载静态入场拦截，顺位、分批、时间门控、止损恢复使用组合重放。

| 组别 | 边界与行为 |
| --- | --- |
| 仓位 | 熊、震荡、牛默认 2/3/5 个席位，总仓 40%/70%/90%，单只各 25%。1–8 个席位，总仓 10%–95%，单只 10%–50% 且不高于总仓。预算取本金乘总仓除席位、单只限额、扣除占用和预占后的剩余仓位、未预占现金四者最小值。剩余仓位不足本金 10% 暂停新增。降上限后等自然退出。 |
| 止损冷却 | 默认保留上个交易日止损、当日完成、净收益非负、同板块及独立新证据等原条件。可改严格当日冷却、新起或加强且明选独立证据豁免、关闭。 |
| 价格带与禁追高 | 参考价乘以 1 减 0.25 倍或加 0.35 倍有效 ATR，各倍数 0–1。涨幅和最高涨幅分档设 0.5%–10%，通过开关停用后接口值为 null。达到上限即拦截，成交前按买单冻结版本复核。 |
| 震荡与转弱 | MA20 可关闭。转弱默认跳过早盘，优先低于 VWAP，缺值回退昨收。保留行情可交易与时效验证。14:05 和 14:30 可分别设置尾盘修复。 |
| 红灯与准入 | 仅卖出覆盖层可切换。五轮禁买、共享广度阈值、15% 准入暴露、近 5 日 500 万元均额及至少 3 日有效保持原规则。个股双账户由独立页面管理。 |

- 08:55 前可预约当个交易日，之后顺延。预览令牌绑定作用域、候选、修订、版本、目标日和校验器。提交要填写原因，替换时注销旧预约。预览与试算令牌独立。
- 09:00 先独立执行 _switch_revision。随后 _premarket 在账户锁内读取到期门限与政策，按更新 regime、写政策历史、应用门限或日常重定价的顺序提交。有效事件时间与数据库实际应用时间分别保存。未结买入、修订不匹配会延期。旧持仓按原有版本能力执行转弱、修复与覆盖层。旧订单保留冻结语义。
- LiveAccount 在同一事务写入账户、回执、报价、必要通知、strategy_shadows 和 strategy_journal。影子键由 ns、event_id、rule_id、etf 构成。比较基线为相应规则最近一次改变前的值，影子不参与下单。原 FrozenAccount 不访问这些表。新政策投影携带 daily_trend、prev_close、day_high 和覆盖信息，旧投影保持原门控。

## 接口与重放

沿用工作台鉴权，以下路径相对 /api/v2/workspace/strategy-policy。

| 方法与路径 | 用途 |
| --- | --- |
| GET 根路径 | 当前值、默认、只读范围、预约及最近 50 条版本 |
| POST /preview | policy，返回 preview_id、当前持仓和分档预占预算 |
| POST 根路径 | policy、preview_id、reason，预约或替换 |
| POST /cancel | version，撤销预约 |
| POST /simulate | start、end、policy、mode，选择 LOCAL 或 PORTFOLIO，202 返回任务号 |
| GET /simulations/{id}?page=1 | 当前状态、缺口和分页差异，每页 25 条 |
| POST /simulations/{id}/cancel | 登记取消，由监督进程确认终止 |

后台按命名空间最多 3 个未终结任务、1 个计算子进程。子进程 CPU 软上限 90 秒、内存地址空间 768 MiB、墙钟 120 秒，租约 140 秒，过期后最多尝试两次。每次最多读取 8 万个事件、数据库事件列存储量 48 MiB，结果不超过 512 KiB，逐笔差异保留前 250 条。任务按鉴权标识隔离。暂停期间停止领取新任务。

按盘前期初状态、已保存的决策事件和提交时的序列水位推进。基线在盘前、报告与截止事件核对业务状态摘要。摘要不符时立即停止，记录失败事件并返回 BASELINE_MISMATCH，隐藏该次试算的净值及差额。局部模式每次从相应基线状态重新应用一个事件，组合模式连续推进现金、席位、持仓和订单。

- `strategy_journal` 的 `snapshot` 同步保留账户作用域及当日报告已出现的候选 ETF 行情/盘口（不进入账户状态摘要）。`policy_simulations` 重放时，仅对候选策略相对基线分叉新增且尚无盘口的待执行委托报 `BOOK_COVERAGE`（基线同样 `PENDING`、T+1 锁仓卖单及未到 `09:35` 早盘门控时间的买单不再误报），并对旧日志缺失的候选行情只读回填 `v22_quotes` / `supplier_etf_quote_observations`（不改基线事件）。
- `dimensions()` 汇总与分期表同时展示规避风险（`avoided`）、丢失利润（`missed`）与净贡献（`net`）。月表「规则贡献」同步增加「规避风险元」「丢失利润元」两列。
- 界面的局部金额评估独立使用已读事件。对存在冻结数值的涨幅与日高、震荡 MA20、已关闭冷却以及有证据的偏离带，逐条核对是否解除原拦截，金额取已放行且定价的原全局主项贡献之和的相反数。这个口径只评价单条拦截消失的影响。其他门禁、收紧新增拦截以及未补齐的后续成交依赖组合回放。

每日最后一笔事件按现金与最新持仓市值计净值，期末未平仓列明。回撤取每日净值相对此前最高值的最大跌幅。手续费按期间累计成交费用之差列示。

旧回执缺少事件正文时显示 PARTIAL。新日志只保留当时账户监控范围的报价。放宽后新增标的若缺少后续报价或盘口，结果列出缺口。挂单从进入等待到撤销或区间末均未见后续报价时标记 NO_ORDER_QUOTES。组合覆盖不完整时仅列已有账户记录，不展示收益或回撤差额。原始广度另可用 intraday_breadth.evaluate 离线核对，试算沿用冻结风险事件。共享红灯阈值、个股双账户实验及 QMT 跟随逻辑保持原范围。

## 模块配置与回执

`/api/v2/workspace/module-policies` 支持 GET、POST，以及 POST `/preview`、`/cancel`。预览提交 module_key 和完整 config。正式提交增带 preview_id 和 reason，撤销指定 module_key 与 version。模块之间按命名空间共用配置锁，随后按实验标识排序加锁。预览失效需重新预览，同一请求重复提交返回原版本。

`module_supervisor.ManagedLaneSupervisor` 持有 Worker 会话锁。即时变更先进入 PENDING_ACK，每个模块同时最多一个。超时 90 秒进入 DRAINING_STUCK，排空后可重试。首次引导在同一事务固化四条 v0 及账户目标修订，后续重启从同库恢复。租约为 120 秒，确认执行权后更换尝试编号。终态回执按版本、尝试、进程去重，迟到结果单独审计。

`PremarketPolicyApplier` 在交易日 09:00 依次处理个股门限、穿透、双账户和新闻。ETF 维护任务确认上述步骤后切换修订，再执行账户盘前事务。新闻首轮启动和盘前应用共用模块锁，五轮复用 round_news_policy，迟到预约顺延，已延期预约可撤销。正式报告的 octop.discovery 保留模式与版本。QQ 停推后仅清理本空间 octop 消息，策略跳过记为 FAILED / SKIPPED_BY_POLICY，未知在途结果记为 DeliveryUncertain，Redis 不受影响。

## `etf-policy-3`、滑点分离核算与买点保护（D2 / D6 · 2026-12-31 开发验证完成，待批准切流）

- **`P0` 滑点与执行成本分离核算（[account_v22.py](../modules/strategy_hermes/account_v22.py)）**：`v226` 及开启 `entry_guard` 的账户在成交记录中分列 `raw_price`、`trade_amount`、`slippage_cny`、`cost_model_version`（同时保留历史非 `v226`/非 `entry_guard` 账户 `finish()` 输出兼容，既有黄金快照零变更）。
- **`etf-policy-3`（`V3`）与 `entry_guard` 首仓买点保护（[entry_guard.py](../modules/strategy_hermes/entry_guard.py)、[strategy_policy.py](../modules/strategy_hermes/strategy_policy.py)、[0037.sql](../modules/strategy_hermes/stage2/migrations/0037.sql)）**：
  - 新增 `entry_opportunities` 与 `entry_checks` 表记录每笔机会唯一 ID、模式（`SHADOW`/`ENFORCE`）、锚价、上限价、原由与检查明细。
  - 早盘与盘中独立参数均默认 `0.40%` 基准上限（向下取整到最小价位，如 `515980.SH` 锚价 `0.744` → `0.746`，拦截 `0.749`）；宽门限仅作对照影子试验。
  - `ENFORCE` 模式下高于上限时进入 `WAIT_ENTRY_PRICE` / `WAIT_ENTRY_RECOVERY`，需独立 `book_observed_at` 采样回落确认（重复盘口时间戳不计数）；独立 `0.5s` 到期时钟（[v22_monitor.py](../modules/strategy_hermes/stage2/v22_monitor.py) `sweep_expiry`）在行情断流时仍按 `deadline_at` 发送 `entry_expiry` 取消挂单（`ENTRY_WAIT_EXPIRED`），迟到报价禁止复活。
- **规则追踪双口径与月报联动（D6 · [restriction_impacts.py](../modules/strategy_hermes/restriction_impacts.py)、[rule_configuration.py](../modules/strategy_hermes/rule_configuration.py)、[monthly_book.py](../tools/monthly_book.py)、[strategy-policy.js](../web/strategy-policy.js)、[rule-configuration.js](../web/rule-configuration.js)）**：
  - ETF 规则目录由 25 项扩展至 **32 项**（新增 `ENTRY_ANCHOR_CAP`、`ENTRY_WAIT_RECOVERY`、`ENTRY_HIGH_VWAP`（诊断）、`ENTRY_PULSE_SUPPORT`（诊断）、`FOLLOW_BASE_POSITION`、`FOLLOW_TRANCHE_LIMIT`、`FOLLOW_CANCEL_PENDING`）。
  - `restriction_impacts.read()` 在同一 `REPEATABLE READ` 只读事务内读取 `entry_opportunities` 并调用 `evaluate_entry_opportunities()`，按 `opportunity_id` 去重，严格分离 `LIVE_ACTUAL_BENCHMARK` 与 `COUNTERFACTUAL_BOOK` 双口径并输出互斥不可相加的 `three_columns`（`mutually_exclusive_do_not_sum=true`）；月度复盘新增「买点机会与口径」工作表与 `recommend_monthly_action()`。
  - 工作台 `web/strategy-policy.js` 增补 `entry_guard` 参数编辑、`entry_guard_preview`（兼容 `morning_cap`/`intraday_cap` 与简写）、三列口径表与 CSV 导出字段。
