# 数据更新与补采

在工作台“系统管理 → 数据更新与补采”选择周期和范围，然后提交。页面可随时关闭，后台保存各数据集的业务日期、实际来源时间、行数、缺项及错误。用“刷新状态”和 [数据覆盖日历](data-coverage-calendar.md) 查看结果。

| 周期 | 提交范围和结果 |
| --- | --- |
| 日线与指标 | 最多 31 个自然日内已结束的交易日。按日采集日线、复权因子、每日指标和筹码数据，再生成对应日期的两侧 LR 盘后档案。|
| 周线 | 指定范围内已完整结束的交易周，独立采集周线。 |
| 基础资料 | 股票目录、沪深交易日历、申万行业成员。 |
| 月更 | 所选月份已完成交易日的概念成分和整月限售股解禁范围。`dc_member` 触及上游 `offset <= 100000` 上限时自动调用 `dc_index` 按板块补全截断边界及遗漏板块并去重；`share_float` 自动过滤新三板代码（`40`/`43`/`83`/`87`/`88` 开头 6 位及可选 `.NQ`）并计入 `excluded_out_of_scope` 与 `excluded_neeq`。 |
| 年更 | 已结束报告年度的财务指标，随后根据已存日线日期重算策略。 |

日线表单按所选日期采集日线，评分历史来自已存数据。首次建立历史资料时先补目录和交易日历、周线，再分段补日线。独立的旧版全市场补采接口有 280 个自然日预热范围，适用边界见 [LEFT/RIGHT 与热门板块](left-right-hot-sectors.md)。

## 调度与恢复

新闻窗口（P2）的开盘啦 095/096/097 原始页和妙想结果也不走日更队列：由 OCTOP 新闻定时任务触发，worker 新闻线程按窗口抓取，原始页存 `supplier_market_batches`（`scope.purpose=news`），保留 180 天，见[新闻窗口](news-pipeline.md)。

盘中系统性风险红灯（OCTOP v2.2.1）的分钟数据也不走日更队列：worker 独立线程在交易日 09:25–11:31、12:59–15:01 每分钟采开盘啦 018 一次、041 全部分页（同分钟分页按板块编号去重，去重后有效板块 ≥200 才计算板块上涨比例），存 `supplier_market_batches`（`scope.purpose=intraday-breadth / intraday-boards`），请求记入 `collection_requests`（`intraday-breadth:<日>:<HHMM>`、`intraday-boards:<日>:<HHMM>`），不补采、不回填，见[现行策略 6.5 与 8](strategy-and-architecture.md)。

ETF 历史统计（`etf_statistics_daily/adj`，来源 TickFlow）也不走本页的日更队列：交易日 05:00 的 `eod_history`（补前一交易日）、10:00 主维护与 14:15 复核三个维护窗口采集，见 [ETF 资料维护](etf-reference-maintenance.md)。板块穿透到 ETF 用到的各类数据（ETF 日线、板块成员、指数权重、目录与规模、盘中红灯分钟数据）的入库情况、维护任务执行记录和 ETF 日线的手动补采在工作台「系统管理 → 行情与数据采集」的 ETF 视图查看（原「ETF 数据采集」路由保留兼容，深链接默认选中 ETF 视图），本页只管个股侧的 11 类数据。

研判候选的日线（研判对比用）不单独采集，直接读上面 ETF 历史统计存下的 TickFlow 日线。口径见[研判对比](candidate-validation.md)。

个股穿透验证模块（`v1.4`）也不走本页日更队列：研究包自身零外部请求，日级 ST/停复牌（Tushare `stock_st` / `suspend_d`）与锁榜后五档盘口/1m K 线统一经公共采集层 `stage2/penetration_collect.py` 自动采集并写入 `stk_pen_status_observations` 与 `stk_pen_observations`。按运维决策，盘中临时停复牌覆盖门禁已忽略，状态源放行门仅要求日级 `stock_st` 与 `suspend_d` 完整（若写入显式 `INTRADAY_HALT` 事件仍会按标的过滤）。

唯一 worker 在北京时间 06:00 至 08:30（不含结束时刻）提交前一交易日的日更任务，同一业务日共用任务键。自动提交受生产采集开关控制。队列最多容纳 3 组未完成任务，同时执行 1 组；全市场采集每组最多 12,000 次请求、90 分钟。分页、重试与恢复使用持久预算，成功页面保留原时间，可在 6 小时缓存期内复用。

已完成的数据单元按回执跳过，暂停或重启后继续处理剩余工作。合法的解禁空范围记录 `EMPTY` 和零行，必需数据缺失时保留失败原因；LR 归档条数和实际可评分条数分别核对。

## 接口与验证

以下路径均在鉴权前缀 `/api/v2/workspace` 下：

- `GET /data-updates` 读取 11 类数据源状态、最近任务和最新业务日。
- `POST /data-updates` 接收 `mode` 和对应日期、月份或年度。指定相同 `request_id` 和参数可幂等重试。成功返回 202，同 ID 参数冲突返回 409，队列满返回 429，发布暂停返回 503。
- `GET /data-update-jobs?page=1&page_size=50` 分页读取任务。

实现见 [范围计划与恢复](../modules/strategy_hermes/data_updates.py)、[采集和回执](../modules/strategy_hermes/data_updates_collect.py)、[后端任务队列](../modules/strategy_hermes/left_right_backfill.py) 和 [管理页](../web/data-updates.js)。配置隔离 PostgreSQL、Redis 和 `STAGE2_TEST_ENV_FILE` 后执行：

```sh
python -B -m unittest discover -s tests -p 'test_data_updates*.py' -v
node --check web/data-updates.js
```

## 个股行情复用

原 worker 中的 [consumer](../modules/stock_penetration/consumer.py) 在前向模式读取最多 20 个到期的 MAIN/R2 窗口。公共 [TickFlow 采集器](../modules/strategy_hermes/stage2/penetration_collect.py) 对同交易日、同时开放的需求逐窗检查已存报价与五档配对，再复用符合时间条件的 ETF 快照。证券资料单独去重。剩余标的按接口取并集，优先一次获取。实时行情至多 100 只时直接 POST symbols，超过时一次 POST universes 合并 CN_Equity_A 和 CN_ETF，按需求过滤结果。批量五档和分钟线每次最多 100 只，证券资料 POST 每次最多 1000 只。仅超限再拆分。

[TickFlow 中国 Pro 套餐](https://backend.tickflow.org/v1/plans-detail)公布的每分钟上限为实时行情 120 次、标的池 60 次、批量五档 30 次、批量分钟线 30 次、批量日线 60 次。日线批量上限 200 只。证券资料 POST 数量上限见[官方接口定义](https://docs.tickflow.org/zh-Hans/api-reference/openapi.json)。采样沿用每需求 6 次上限和 3 秒退避。每笔仍按本窗口选取第一对有效行情。报价与盘口源时间最多相差 5 秒，接收延迟最多 10 秒。结算使用采集提交后的数据库时钟。

盘后按交易日合并最多 10 个 KLINE_T1 需求，复用已存有效未复权 1 分钟数据。只对缺失标的重试，最多 3 次，退避 60 秒。当日合约资料可按需补取，旧交易日不能套用今日证券资料。固定标尺只为当天到期的可买样本新增分钟线需求。旧 PARTIAL 参考记录在有更新的分钟线或个股日线时重新进入队列。回放、页面、导出和重连均不直接访问供应商。存储与通知同事务提交，Redis 投递沿用原通道。无新定时器、线程或 WebSocket。

## 双账户补采（dual-v1.1）

沿用个股穿透消费者、ETF 行情监控、个股行情批次和持久 Outbox。原 MAIN / R2、两榜、在途及持仓按同一日期、数据集和时窗合并。先读有效存档，复用现有采集入口的返回值，再合并差集。大于 100 只的报价仍只发一次标的池 POST，五档、未复权分钟分别每批 100 只，证券资料每批 1,000 只。按交易日、决策帧、接口和代码集合在 collection_requests 记账，失败留给后续帧。账本事务回滚后重试仍按同一决策帧核算已发请求。动态五档按滚动一分钟保留原 ETF 监控和维护容量。跨入口在途复用限同一 worker 进程，重启后仍可复用已提交的 stock_quotes 和 etf-live。Web 刷新、导出、回放及通知重投都不访问供应商。[实现、先后顺序与调测](stock-dual-paper.md)。

## 行情与数据采集监控（第一期）

工作台「系统管理 → 行情与数据采集」统一承载 `全部 / ETF / 个股` 实时行情采集监控：页头四张状态卡（已记账通道、日级资料、盘中行情、数据就绪）、个股四层数据准入漏斗与交易准备数据按需分支、互斥主因排行、单证券四时钟耗时条，以及异常优先的 6 列明细与 CSV 导出。ETF 视图完整保留原 20 日日线覆盖、ATR20 读数、数据集概览、定时维护执行表、维护任务折叠记录、CSV 导出与手动补采。

只读接口（均在鉴权前缀 `/api/v2/workspace` 下，单事务 `REPEATABLE READ, READ ONLY`、`statement_timeout=10000ms`，零新增供应商请求）：

- `GET /market-collection` 首屏聚合：四卡、漏斗、归因、四时钟、第 1 页明细与回执日志摘要。
- `GET /market-collection/items` 明细分页 / 诊断码联动过滤 / 失败回执分页（`log_cursor`）；绑定 `snapshot_version`，不一致返回 `409 SNAPSHOT_CHANGED`。
- `GET /market-collection/export` CSV 导出，复用相同筛选与诊断分类，绑定 `snapshot_version`，最多 5,000 行，临时写入经 `temp_manager`。
- `GET /etf-collection` 与 `POST /etf-collection/backfill` 兼容保留，鉴权、参数校验、暂停检查与每日预算不变。

统计口径：顶部候选取选中帧，采集通道卡取选中交易日，回执日志取选中日及此前两个交易日；持仓与候选分离标时点。成功率 `SAVED/(SAVED+FAILED)`，`STARTED` 与未知单列；混合批次按唯一标识去重，ETF/个股重叠单列共享。请求归属优先读 `result.ns`（第一期起 `RequestLog.call()` 自动注入），历史按 `stk_dual_frames.summary->'data'->>'run_key'` 与 `left_right_backfill_jobs` 反查，仍无法归属的单列环境级统计。互斥主因优先级与 10 类诊断码见 [个股双账户](stock-dual-paper.md#帧诊断-diag_v1)；历史证据不足单列待核，不伪装全绿。实现见 [聚合模块](../modules/strategy_hermes/market_collection.py)、[管理页](../web/market-collection.js) 与 [公共图表](../web/admin-charts.js)。

## 实时 TickFlow 会话隔离与阶段诊断（D1a · 2026-12-31 开发验证完成，待批准切流）

针对生产日全市场 `CN_ETF` 快照（约 172 KB gzipped、1,667 只 ETF）偶发 10 秒 `CONNECTION_FAILED` 及慢快照阻塞五档盘口问题，做了三项改动：

1. **阶段级耗时诊断与半开连接预检（[http_json.py](../modules/strategy_hermes/stage2/http_json.py)、[provider_errors.py](../modules/strategy_hermes/stage2/provider_errors.py)）**：`ProviderSession._acquire` 复用空闲连接前通过 `select.select(..., 0)` 识别服务端已关闭或含残余字节的半开套接字并丢弃重连（计入 `stale_discarded`）。每次请求记录 `lock_wait_ms`、`connect_ms`、`send_ms`、`ttfb_ms`、`read_ms`、`decode_ms`、`wire_bytes`、`elapsed_ms`、`phase`、`fresh_connection`、`reused_idle_ms` 与 `error_class`；`safe_details()` 仅放行枚举与有界数值，禁止自由字符串。为保留 `HTTP_STATUS`（如 302）既有 `details` 契约，仅在 `CONNECTION_FAILED` 时将 `diagnostics` 写入异常 `details`。
2. **双会话隔离与超时对齐（[v22_worker.py](../modules/strategy_hermes/stage2/v22_worker.py)）**：新增独立 `TICKFLOW_DEPTH_SESSION` 供 `fetch_live_etf_depth` 使用，慢 `CN_ETF` 流式下载不再占用五档盘口锁。全市场快照 `fetch_live_etf_quotes` 默认超时从 `10s` 对齐至 `15.0s`（与 `bulk_collect.py`、`stock_research.py` 一致），支持环境变量 `HERMES_LIVE_QUOTE_TIMEOUT_SECONDS`（钳制 `[5.0, 30.0]`）；盘口 `fetch_live_etf_depth` 保持默认 `10.0s`，支持 `HERMES_LIVE_DEPTH_TIMEOUT_SECONDS`（钳制 `[2.0, 20.0]`）。
3. **执行机只读并发实测（2026-12-31）**：探针复现旧 10s 上限下 `CN_ETF` 在 `ttfb_ms=3217.4` 后于 `phase='read'` 满 `10001.6ms` 被截断；调整为 15s + 双会话隔离后，10/10 次 `CN_ETF` 快照全部成功（`883.1~5960.0ms`），4/4 次与慢快照并行的 `DEPTH` 请求全部成功且 `lock_wait_ms=0.0`（复用连接 `422.6ms`，新建连接 `744.1/893.2ms`，单次 TCP 握手抖动 `4867.8ms`）。

## 自适应快速五档与研究盘口分批（D5 · 2027-01-01 已全链路接线并完成复核修复）

- [opportunity_scan.py](../modules/strategy_hermes/stage2/opportunity_scan.py) 将开盘啦 `041` 原始涨跌幅（`row[3]`）与涨速（`row[4]`）统一按百分点除以 `100` 转为比例（覆盖 `[-0.5, 0.5]` 区间），同时提取 `strength`（`row[2]`）、`turnover_cny`（`row[5]`）与主力净流入 `net_inflow_cny`（`row[6]`）。`compute_scan()` 优先使用 3 分钟板块成分 `up_ratio` 增量（`BREADTH_3M`），在分钟级 `041` 无成分涨跌家数时改用 `strength` 增量叠加主力资金不背离（`STRENGTH_FLOW_3M`）判定 `SLOPE_WATCH` 并记录 `slope_basis`；`read_committed_minute_boards()` 与 `latest_scan()` 强制执行 `cutoff` / `as_of` 时点上界并按 `ORDER BY collected_at DESC LIMIT` 有界读取（单次最多 `max(80, max_minutes*8)` 行）。
- [v22_monitor.py](../modules/strategy_hermes/stage2/v22_monitor.py) `QuoteMonitor` 通过 `v22_worker.py` 读取 `HERMES_FAST_DEPTH_ENABLED`（`automation.env` 对应 `STOCK_FAST_DEPTH=on|off`，默认 `off`）与 `HERMES_FAST_DEPTH_SECONDS`（钳制 `[1.0, 5.0]`，默认 `2.0`）：除原 `09:40:55–09:41:30` 与待买单 `entry_wait` 窗口外，新增覆盖方式 A 早盘放行窗 `09:36:45–09:38:15`；遇 HTTP `429`、`RATE_LIMITED`/`LOCAL_RATE_LIMIT` 或连续 2 次超时即置位 `fast_depth_degraded=True`，立即走既有失败退避（`>= 5s`），并在恢复后维持 `5s` 基准间隔不再提频。
- `IntradayBreadth.evaluate_and_publish` 在 `HERMES_OPPORTUNITY_SCAN=on`（`automation.env` 对应 `STOCK_OPPORTUNITY_SCAN=on|off`）时于分钟 `018`/`041` 落库后自动执行 `run_minute_opportunity_scan`；[intraday.py](../modules/strategy_hermes/stage2/intraday.py) `collect_books` 优先预热持仓、待单、分钟扫描焦点及轻轮观察 ETF。
- 新增 `batch_research_codes()` 与 [intraday.py](../modules/strategy_hermes/stage2/intraday.py) `collect_research_books()`，研究盘口按每批最多 `100` 只分块请求（如 230 只切为 `100/100/30` 三批），保持进程内采集与既有 `supplier_market_batches` / `v22_quotes` 存储边界，不引入 Redis 行情广播总线。

## KLINE_1M 公共需求与验证

[研判验证 v1.2](research-validation-v1.2.md) 按日合并共享分钟线需求，复用 `stk_pen_observations` 和 `stk_pen_outbox`，旧个股需求保留。TickFlow 最新交易日 ETF 集中缺口优先 CN_ETF 全池，同日只占一个整池请求键。历史及剩余缺口以目标日北京时间 09:15 至 15:01 的毫秒参数分批，每批最多 100 只。验证维护每 30 秒至多发起一次请求。消费、刷新和回放均不回源。重启恢复未完成需求，投递失败重发已保存事件。板块复用开盘啦 041 和 042，日价和复权因子沿用 ETF 日统计。验证状态与调测权限见专项说明。
