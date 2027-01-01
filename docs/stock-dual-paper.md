# 个股双账户前向模拟 dual-v1.1

本版本只接收 v1.4 已锁定的 FORWARD 报告。PURE、FUSED 各有独立的 50,000 元账本。ETF、最高权重股和原两条研究轨仍按原口径统计。REPLAY 沿原流程运行，不向新账户写成交。个股模拟没有 QMT 写入口。

## 入口与处理顺序

1. [consumer.py](../modules/stock_penetration/consumer.py) 复用原有一秒检查任务。在报告锁定后、原 MAIN 和 R2 结算前进入 [dual_service.tick](../modules/stock_penetration/dual_service.py)。当帧持有采集任务时，历史回填让行。没有报告时仍通过同一入口处理持仓与到期订单。
2. 既有研究筛查负责 ETF 产品和配对准入、成分股前 15、证券板别、ADV5、冻结行情和当时状态。取主记录中 eligible 的股票。同股按最大成分权重、较小的有效板块优先序、ETF 代码、板块代码锁定主来源，保留来源集合。多个来源不重复占用席位。
3. 最晚首见为原定轮次加 600 秒及任务更新加 60 秒的较早值。首见后的窗口为 30 秒，仍受轮次加 600 秒及 11:30、14:55 截止限制。首见迟到或锁榜时已过窗则不追单。按首见时钟每 5 秒至多一个决策帧，决策时再核对最新报告。超 600 秒的截点行情禁开仓。
4. [共享采集](../modules/strategy_hermes/stage2/dual_collect.py) 先合并旧研究、持仓和候选的报价，再为在途及两榜前列补盘口和证券资料。复用后只补缺项。优先复用 ETF 实时源。若已有待补个股报价，缺失母基可随同批补取，保持原请求档位，避让在途采集。五档和证券资料并行获取，使用同一帧的请求预算。采集结束后零等待复查已到达的共享报价，按最终决策时间重验时效、停牌与配对。持仓只需行情和规则，有待撮合单时才取五档。取数在账本事务之外。
5. [评分](../modules/stock_penetration/dual_rank.py) 对同一快照分别排序。[账户处理](../modules/stock_penetration/dual_account.py) 先处理在途和退出，再处理新买。逐帧决策、两户版本、订单事件、日估值和通知一并提交。账户版本不符或决策键重复时放弃该次写入。已保存行情可复用。Redis 消费原有 stock-penetration 主题。
6. [工作台](../web/stock-penetration.js) 使用 board 获取账户和四轨数据，通过 export 下载核对结果。策略验证可打开四轨研究明细，保留原 coverage、runs、metrics、dual 和个股规则追踪接口。独立规则追踪页只展示个股，提供「模拟交易」「规则追踪」「个股门限」三个标签。

## 熊市个股准入 stock-entry-v2

[报告取源](../modules/stock_penetration/sources.py) 将与报告报价时间完全一致、截至截点已知的最高价写入母基冻结报价的 `stock_day_high`。成分来源取锁榜合格的主母基，无需 ETF 下单或成交。ETF 交易参数、报告选择和红灯风控保持原样。

[准入](../modules/stock_penetration/dual_rank.py) 在熊市按个股策略重新核算母基追涨两项。报告涨幅、报告时已知的日内最高涨幅、决策帧的实时涨幅任一达到 2.5% 即拦截。前两项相对报告昨收计算。新冻结记录缺少有效最高价或昨收时拦截，旧记录沿用已存的报告拦截。其他拦截照常执行。个股涨幅高于主板 7%、创业板或科创板 13% 时拦截。行情最长 10 秒，股基时差最多 5 秒，连续两帧须更新双边报价。

[模拟服务](../modules/stock_penetration/dual_service.py) 在 paper 下另以 2.75% 和 3.0% 运行仅熊市开仓的两组观察账户，每组分别执行 PURE 和 FUSED。复用同一帧的报价与盘口，候选合并采集，主组排在观察组候选之前。每组独立维护资金、席位、连续确认、委托和 T+1 退出。观察组状态随账户 JSON 一并提交，事件存在帧摘要的 `variants`，按入场版本与门限归集到日结 `trials`。观察组盈亏仅在门限对照中展示。主组继续参与其他市场档位，比较时需结合可用席位看待差异。

本次沿用 dual-v1.1 实验和表结构，无需迁移或历史重算。前端、API 和 worker 同版本发布。回退前先用 drain 清理主组和观察组的在途单与持仓，核对暴露归零后再切换到旧版本。历史成交保留原门限标识，旧记录缺项留空。

## 帧诊断 diag_v1

第一期最小写入补强，零 DDL、零新增供应商请求、零交易结果影响：

- [FrameBatch](../modules/strategy_hermes/stage2/dual_collect.py) 在 `fetch()` 中记录各数据集需求、最终输入与延迟归属（`IN_FLIGHT` / `WINDOW_CLOSED` / `BUDGET_EXHAUSTED` / `PROBE_ERROR`），`diag()` 在帧事务内组装 `summary["diag_v1"]`，由 [dual_service.tick](../modules/stock_penetration/dual_service.py) 随 `checkpoint()` 原子提交。诊断组装失败只记录 `error` 类型，不影响帧提交。
- 结构：`diag_version`、`live_etf_feed_enabled`、`datasets.{QUOTE,DEPTH,INSTRUMENT}`，各含 `deadline`、`required_count`、`usable_count` 与 `missing_symbols`。仅记录缺失或被过滤的证券，无缺失时为空字典。每个缺失项含 `role`（`PARENT`/`STOCK`）、`start_bound`、`drop_code`、`last_source_at/received_at/available_at/batch_id`、`quality` 与 `fetch_status`。
- `drop_code` 枚举：`NEVER_SEEN`、`OLDER_THAN_10S`、`NOT_AFTER_START`、`QUALITY_INVALID`、`TIME_ORDER_INVALID`、`WINDOW_CLOSED`、`IN_FLIGHT`、`BUDGET_EXHAUSTED`、`PROBE_ERROR`。`fetch_status` 枚举：`SKIPPED_LIVE_ETF_FEED`、`DEFERRED_IN_FLIGHT`、`DEFERRED_BUDGET`、`DEFERRED_WINDOW`、`FETCH_FAILED`、`FETCH_EMPTY`、`FETCHED_STALE`。
- [RequestLog.call()](../modules/strategy_hermes/stage2/bulk_collect.py) 向 `audit` 注入运行空间 `ns`（STARTED/FAILED 行的 `result` 携带）；SAVED 行结果与复用返回值原样保留，归属经 `run_key` 链路反查。历史无 `ns` 的回执按 `stk_dual_frames.summary->'data'->>'run_key'` 或 `left_right_backfill_jobs` 反查归属，仍无法归属的单列环境级统计。
- 监控层 [market_collection.py](../modules/strategy_hermes/market_collection.py) 独立输出 `diag_codes`（全量命中）与 `primary_diag`（互斥主因），保留原始交易 `reason` 不变。优先级：`EVIDENCE_INCOMPLETE` > `NO_USABLE_QUOTE` > `NO_USABLE_PARENT` > `QUALITY_INVALID` > `TIME_ORDER_INVALID` > `BEFORE_RANK` > `PARENT_STALE` > `STOCK_STALE` > `PAIR_SKEW` > `PRICE_FIELDS_INVALID`。历史帧优先用 `ranks.evidence` 与 `batch` 引用，关联观测严格 `available_at <= decision_at` 且匹配同一 `ns/symbol/batch_id`；缺母基证据的行单列待核，不得全部归因为个股自身超时。阈值沿用现行 `fresh` 10s 与股基差 5s（边界等于阈值仍新鲜/不算错位）。页面与接口口径见 [数据更新与补采](data-updates.md#行情与数据采集监控第一期)。

## 工作台 v2.1

- 在相同运行空间与实验中，分别查看 PURE 和 FUSED。默认近 20 个交易日，另有近 5 日及最多 400 个自然日的自定义区间。点击盈亏柱查看当日权益，点击机会数只改变机会焦点。仅观察和停止运行时标注历史快照，清退模式展示退出与未结订单。REPLAY 不计账户金额，ALL 只进入分组验证。
- [来源](../modules/stock_penetration/board_research.py) 按同一帧 reference 判断双榜共识，按日去重统计入选。leaders 是实际首单，五档可买只描述研究采样。逐笔事件以运行空间、实验、账户、帧键和序号识别。按委托归并本次成交数量与撤余。首笔委托冻结主母基，其他命中来源只供查询。名称、板块和五档均查本地已保存版本。
- [核算](../modules/stock_penetration/board_ledger.py) 按首笔买入至数量归零还原周期，跨期先回溯。NAV 为现金与持仓市值之和，可用扣除冻结一次。现行模拟账户无出入金。日与区间收益取期末权益减前一交易日有效收盘权益，首日须与建账记录对应才用 50,000 元。缺失或过期估值留空。剩余市值减含费投入为浮盈，已实现优先使用卖出事件的净额，复算按卖出前含费成本占比到分。闭合胜率包含平局，盈亏比按盈利均额除以亏损均额绝对值。
- 母基采集沿用 ETF 实时源及原帧采集。买卖单携带入场帧，清仓前留存主母基。成交后先查本帧行情，再经独立保存点读取共享快照（单语句超时 100 毫秒）。FILL、PARTIAL 与监控帧保留源时间、有效价格、来源及缺口。历史查询仅回看同日端点之前 10 秒内报价，按投入和分摊成本加权。缺口降级为日线参考或基准待核，排除同期跑赢统计。超额为收益率之差乘 100，单位为百分点。旧事件保持原样。
- [接口](../modules/strategy_hermes/workspace_web.py) 使用 GET `/api/v2/workspace/stock-penetration/board`。筛选包含 start、end、focus_date、span、account_id、experiment、strategy_version、account_revision、mode、track、consensus_only、search、status、closed_scope 和 sort。account_revision 是报告策略修订，watermark.revision 是账户行修订。读取时间 as_of 与供应商、账本时间分列。
- [导出](../modules/stock_penetration/board_export.py) 通过同前缀的 GET `export` 原样传递 effective_filters，另传 kind、format、version（取 watermark.versions 中对应项）。summary 为焦点日机会及命中，ledger 为筛选流水和指定范围的闭合周期，candidates 为区间前 15 成分。CSV 使用 UTF-8 BOM，流水 CSV 仅含逐笔，候选只支持 CSV。每次导出在独立只读一致性事务中重建内容，版本冲突返回 409 SNAPSHOT_CHANGED，保留筛选手动刷新。XLSX 超过 4 MiB 按块进入 temp_manager，低磁盘返回 503 LOW_DISK_EXPORT_PAUSED。
- 发布沿原 Web、API、worker 镜像流程。无需迁移或重算，保持原模块设置。回退先停领并收尾 worker，再切回上一验证镜像。保留原事件、日结及持仓，旧读端可忽略附加字段。

## 规则与单位

按项目 DUAL 分类器，用前一交易日已知的沪深 300 和中证 1000 序列在当天首帧确定市场档位。数据不足取震荡权重和熊市起分、席位及预算。两户共用 E 准入线。

| 市场 | W / R′ / Q 百分比 | 最低 E | 席位 | 总仓 / 单股 | 单笔风险基点 | 上偏百分点 |
|---|---|---:|---:|---:|---:|---:|
| 牛市 | 25 / 45 / 30 | 62 | 4 | 60% / 15% | 75 | 1.5 |
| 震荡 | 35 / 35 / 30 | 65 | 3 | 36% / 12% | 60 | 1.0 |
| 熊市 | 45 / 20 / 35 | 70 | 1 | 8% / 8% | 35 | 0.7 |

- W 为全池主成分权重百分位。R 为有效样本中 `[g - b + 100 × (P/P0 - B/B0)] / u` 的百分位。g、b 为个股、母 ETF 当日涨幅百分点，P、B 是现价，P0、B0 取报告截点，主板 u 取 1，创业板、科创板取 2。分位同值取平均名次，单只或全相等取 50。
- 主板涨幅在 (5.5%, 7%] 或双创在 (10%, 13%] 时 R 减 15 得 R′，最低 0。超过上限禁买。现价、卖一取较高涨幅复核，同帧只扣一次。两种价格的标准化偏离下界均为 −1.5，上界见表。
- Q = 0.5V + 0.3D + J。V 为当日成交额 / ADV5 分位，D 为日内高低区间位置的百分数，J 在均价及以上取 20、下方取 0。缺量额时 V、J 取 50、10，区间无效 D 取 50。关键价缺失仅跳过该股及受影响的母基关联项。
- PURE 为 E，按表加权。FUSED 为 0.7E + 0.3L。取原快照中 T−1 的 RIGHT，限 T 日 09:25 前已发布、READY、分数至少 50，否则 L 取 50。LEFT 不参与。连续两帧均达线，个股和母基源时间各自推进且间隔不超 10 秒。两榜按各自两帧较低分排序。FUSED 同分先比 PURE，再按权重降序、代码升序。
- 距截点超过 300 秒加 2 分，超过 480 秒改为加 5 分且预算减半。仅个股上涨才考虑。震荡和熊市要求不弱于母基，震荡母基现涨幅或日内高点达到 2% 拦截。熊市要求母基上涨、低于 2.5%，个股在均价及以上。盘中红灯停新买并撤买单，跨日或 180 秒以上的风控快照暂停新买。
- 个股报价、母基报价和拟用盘口源时间跨度最多 5 秒，源时间晚于锁榜，年龄不超 10 秒，依次校验源、收到、可用和决策时间。候补每户最多 2 × 空席 + 3，先覆盖不同方向，按报告轮换两榜优先顺序。连续两次缺档的排到后面补。两户看到相同盘口，缺项或不够一手时继续查下一名。
- 每户每帧限两笔，每日最多十笔新报，累计买入和预占不超过本金 90%。同股、同方向各一份。预算取单股上限、风险金额 /（止损率 + 1%）的较小值，再应用延迟系数，并受可用资金、总仓余额、当日余额约束。买一卖一价差上限 0.30%，卖一限价，涨停禁买。主板和创业板按 100 股整手，科创板最少 200 股。数量最多取可见量一半。
- 预占预计买费与 5 元较高值及本金，实际买卖各 7.5 基点、单笔分位四舍五入。只用报单后更新且撤余前的新盘口。买单最长 10 秒，部分成交后只冻结剩余资金，同一报告同一股票每户最多一次。零成交撤余释放的席位可按当前顺序递补，保存原订单号。持仓从下一交易日起可卖，未成交卖单到期后继续管理。
- 实验第一次建账冻结当时已生效的个股参数。未设置时冻结独立 SIM_TEMPLATE_V1。盘中根据已观察的新报价，先用旧保护线判断硬止损或移动止盈，再按上分钟封板状态检查开板，14:50 时间退出。上一分钟观察到的峰值从新一分钟生效。触发后按后续新买一撮合。停牌、无买盘或缺规则时保留未退出数量。五秒采样可能遗漏两次报价之间的极值，原盘后分钟回放保持独立。

## 同一批证据下的单席对照

[dual_review.py](../modules/stock_penetration/dual_review.py) 使用已封存的决策帧、可见卖一和当时可用的规则，按每份报告、每个账户分别保留首个可买的单帧首选及连续两帧确认首选。两种处理都假设只有一个空席、使用同额本金，按各自参考时点的卖一限价与后续十秒内可见卖一计算成交数量及成交额。盘口缺失显示为不可评估，已观察但无法成交时为零。没有补造价格或新增订单。只保留当时采集到的候选与盘口，首对对照没有覆盖当时未进入五档队列的股票。

追踪页提供区间内的规则触发股次、分日报表、成交率相关计数、相对限价的差额、撤余、递补订单及其已实现净额。规则首见延迟 P95 取最近三十份报告中有更新时间和首见时间的记录。成交明细最多显示最近 2,000 行，区间已实现盈亏按整段成交汇总，完整流水见月度账本。分档统计按实验累计至查询结束日，达到二十个共同收盘日和十次同资金分歧才提示分档样本达标。

## 核对与回退

分别核对两户现金、持仓、在途、预占、费用、已实现损益。净值按含冻结的现金加持仓市值计算。同资金首选复核基于当帧获得盘口的共同样本、空仓和等额本金，每份报告只比较首次两边都有选择的帧。前二十个交易日先人工核对运行稳定性。收盘配对交易日达 60、分歧报告达 30 后，按连续五日分块重采样 1,000 次计算 FUSED 减 PURE 日收益差均值的 95% 区间。最大回撤额外幅度上限一个百分点，并复查费用翻倍方向。待复核估值和未闭合期末持仓会暂缓结论。页面只提示评审，实盘交易独立审批。

迁移 0033 增加四张表与索引。发布设置、暂停与回退见 [自动化](../deploy/AUTOMATION.md)。新开实验前确认旧实验已清仓并完成日结。预演测试使用隔离的 STAGE2_TEST_ENV_FILE，执行 `python -B -m unittest discover -s tests -p "test_stock_penetration_*.py" -v` 和 `node --test tests/test_stock_penetration_ui.mjs`。真实验收须另外留存报告更新至首见的时间分布、跨入口物理请求和供应商回执。

## 运行中切换

迁移 0035 后从系统管理选择模式与实验。启用双账户需同时开启穿透和盘口采样。进入 paper 或换实验走交易日盘前预约。清退在下一安全帧生效，采集后重读待回执目标，先撤旧买单，再处理持仓与退出。回执表示停止新增买入，页面单独展示两轨持仓与剩余委托。清空后切 off，再关闭 P1/P2。损坏账本、缺失单轨或在途冲突时拒绝关闭。当前门限与实验冻结版本分别展示。
