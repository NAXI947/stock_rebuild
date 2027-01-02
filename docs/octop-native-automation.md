# OCTOP 原生研判

OCTOP 的「板块轮动与 ETF 穿透」专家持有五个周一至周五的任务，时区为 `Asia/Shanghai`，时间为 09:35、10:35、13:05、14:05、14:30。股票后端按交易日历、轮次窗口和已保存状态去重。ETF 资料维护使用独立专家，10:00 主维护、14:15 复核缺项。[任务配置](../tools/configure_octop_native.py) · [资料维护](etf-reference-maintenance.md)

## 一轮如何完成

1. 专家调用 `stock_hermes_prepare(slot)`。worker 收到任务后准备当轮证据，冻结完整输入、`scoped-facts-v2` 模型视图及个股短号映射。轮次内默认不查妙想（`HERMES_ROUND_MX_QUERY=off`），催化检索在新闻窗口完成。READY 的 `instructions` 只给契约和技能 SHA-256；技能全文是专家的系统提示，安装时读回核验。本轮板块先按[方向保留规则](strategy-and-architecture.md#21-冻结输入与发现顺序)筛选，最多 30 个。研究解释名单最多 10 个板块，持仓、待买和有可执行 ETF 的板块优先。模型视图使用 `compact-tables-v1`：全轮共用值放在 `shared`，个股依据和观察 ETF 为 `columns`/`rows` 表格，观察 ETF 只保留代码、代表性状态、档位、已知暴露和持仓标记，名称在 `etf_reference`，空值省略；决策引用的字段名和取值不变。封装后的分析 JSON 上限为 330,000 个 UTF-8 字节。达到上限的 90% 且已启用 QQ 时，该轮入队一次容量提醒。精简后仍超限则记录 `NATIVE_ANALYSIS_TOO_LARGE`。[准备与冻结](../modules/strategy_hermes/stage2/native_rounds.py)
2. 专家按 `READY` 回执的指令判断方向，调用 `stock_hermes_submit(run_id, decisions)` 提交 JSON。守卫只检查 ETF 字段格式：`etf_choices` 至多 3 个不重复代码；`buy_priority` 可省略，填写时须为全轮唯一正整数。不合格时返回 `ETF_FIELDS_INVALID` 供同会话修正。后端要求 `decisions` 覆盖 `analysis.sectors` 中每个 `sector_id` 恰好一项；覆盖不符时返回 `DECISIONS_SECTOR_COVERAGE_MISMATCH`，`details` 列出缺失、多出和重复的板块 ID，供同会话补齐。`research_sector_ids` 只限定可附 `research` 的板块，不是提交范围。worker 用冻结事实校验选择，保存报告、信号及对应 Outbox。提交原文和原始证据留存；工作台与 QQ 展示程序渲染的事实。[研判到买卖链路](hermes-研判到买卖链路.md)
3. 专家调用 `stock_hermes_status(run_id)`，以 `PUBLISHED` 回执和报告编号确认发布。失败时读取对应阶段、错误及 QQ 状态。报告发布、Redis 投递、QQ 投递各有回执，QQ 重试复用原发送内容。[通知模板](qq-message-templates.md)

原生 MCP 通过共享 Docker 网络监听 `http://stock-v4-backend.internal:8001/mcp`。维护请求、研判状态轮询、研判准备与提交、新闻窗口各有独立的有界处理容量，单次长轮询最多 50 秒。研判专家仅有上述三个工具，维护专家仅有维护 prepare/status 两个工具（标记 `stock-v4-etf-maintenance-v2`），新闻专家仅有 `stock_news_prepare/status/submit` 三个工具。[MCP 服务](../modules/strategy_hermes/native_mcp.py) · [工具与预算](../deploy/octop_native_guard.py)

## 配置与验收

- **模型源与双开关解耦（D1c · 2026-12-31 开发验证完成，待批准同步生产挂载）**。现场核对 4 个 OCTOP 专家（`my-stock`/`6T6VMW`/`ATAPBR`/`VZM2AQ`）当前默认均指向 `magpie_tel/group/never-stuck`（调测机 Magpie 网关 `http://106.53.186.201/v1`；保留 `commandcode-plan/deepseek/deepseek-v4.1-flash` 路由）。[守卫](../deploy/octop_native_guard.py) `guard_options()` 将并发分批与 `reasoning_effort` 彻底解耦：
  - `native_batch_enabled`（默认 `true`）、`native_batch_routes`（默认 `{commandcode-plan/deepseek/deepseek-v4.1-flash, group/never-stuck}`）、`native_batch_max_groups`（默认 `3`，允许 `2..6`）；
  - `native_reasoning_effort_enabled`（默认 `true`）、`native_reasoning_effort_models`（默认仅 `{commandcode-plan/deepseek/deepseek-v4.1-flash}`，避免对 `group/never-stuck` 或未知模型误传参数）、`native_reasoning_effort_value`（默认 `low`）；
  - OCTOP Web 端无代码切换为非白名单模型/路由时平滑退回单路并省略 `reasoning_effort`；若显式注入的 `reasoning_effort` 收到上游明确 `400` 参数拒绝，最多去掉该参数降级重试 1 次（普通 400 仍直接抛出）；
  - 修复 `_retry_rank_drafts` 重复扣减预算与 `response_metadata` 硬编码模型名（改用实际路由/模型名），并防御性兼容部分网关已将 `decisions` 解析为 `list` 的返回；
  - 5 小时滚动配额警戒线 `quota_warn_ratio`（默认 `0.45`，优先读 `STOCK_NATIVE_QUOTA_RATIO`，其次 `STOCK_NATIVE_QUOTA_FILE` 或默认 `/data/.octop/stock-native-quota.json`），由调测机 [export_magpie_quota.py](../tools/export_magpie_quota.py) 定时从 Magpie `quotas.json` / `served.json` 导出脱敏 `0..1` 比例、`source_read_at` 与 `last_served_at` 并经执行机定时同步写入。`stock-native-quota-v1` 同时校验同步保活（`exported_at <= 300s`）、原始采样存在性及刷新滞后（`last_served_at - source_read_at <= 120s`；缺 `last_served_at` 时 `source_read_at <= 1800s`；静默期无新调用保留读数，静默硬上限 `18000s`）。全部新鲜度检查通过后才判断 `source_read_at < resets_at <= now`：仅当 `last_served_at` 存在且严格早于 `resets_at` 时归 `0.0`；最近调用时间缺失或大于等于重置时间时记录 `STOCK_NATIVE_QUOTA_RESET_UNREFRESHED` 并返回无有效读数。无有效读数沿用继续运行策略。达到警戒线仅跳过尚未开始工具/模型调用的 `light:*` 轮间轻轮与 `counter:*` 影子反证（已发起的轻轮照常收口以免 `READY` 悬停），[octop_native_delivery.py](../deploy/octop_native_delivery.py) 将 `STOCK_NATIVE_QUOTA_FUSE_SKIP` 记录为优雅「配额保护跳过」而非任务失败。正式五轮不受影响。
  - **2026-12-31 真实 `group/never-stuck` 网关实测（`14:05` 轮 22 方向、10 研究名单）**：3 批并发（`[7,7,8]` + 排序，4 次调用）总耗时 `97.85s`（各子调用 `40.75/48.93/55.03/42.79s`，`output_tokens=49,796`）；4 批并发（`[5,6,5,6]` + 排序，5 次调用）总耗时 `89.86s`（`44.07/50.13/51.75/57.88/31.94s`，`output_tokens=58,829`）；两组均 22/22 方向全覆盖、`any_reasoning_effort=false`、`response_metadata.model_name="group/never-stuck"`。
- **发布 10 段计时（D0 · 2026-12-31 开发验证完成，待生产切流后整日采样）**。迁移 [0036.sql](../modules/strategy_hermes/stage2/migrations/0036.sql) 新增独立表 `native_round_publish_metrics`（不改动 `native_round_jobs` 列结构以保持升级兼容），[publish_timing.py](../modules/strategy_hermes/stage2/publish_timing.py) 记录 `submit_validate`、`queue_wait`、`job_load`（含行锁与解码耗时、字节数）、`materialize`、`recommendations`（含 `recommend_sector_seconds`、`execution_facts_seconds`、`product_pair_count`）、`publish_metadata`、`ledger_transaction`（含 `outbox_seconds`、`support_facts_seconds`、`store_events_seconds`）、嵌套 `account_apply`（`self` 不重复计入 `critical_path_seconds`）、`publish_ack` 与 `delivery`。仅写入 worker 返回的 `publish_seconds` 字段与统计表，不污染 MCP `status()` 回执。
- **单趟穿透计算与上下文缓存（D1b · 2026-12-31 开发验证完成，待批准切流）**。在 [penetration.py](../modules/strategy_hermes/stage2/penetration.py)、[etf_statistics.py](../modules/strategy_hermes/stage2/etf_statistics.py) 与 [native_rounds.py](../modules/strategy_hermes/stage2/native_rounds.py) 中，以单趟 `prepare_etf_facts` 复用当轮穿透事实并按值键缓存 `_usable_stock_window`（仍经 `_usable_stock_quotes` 保证与既有语义/单测兼容）；`_CONTEXT_CACHE` 改用业务印记 `cutoff:mapping_version:market_snapshot_id` 与 UTF-8 原始 JSON 字符串（命中时 `json.loads`，消除 `md5(context::text)` TOAST 解压与 `deepcopy`）。`2026-12-31` 五轮真实回放：5/5 `PUBLISHED`、`candidates` 全一致、`rec_diff_count=0`，`14:05` `prepare_etf_facts` `19.5298s → 0.8943s`（**21.8×**，SHA-256 `8a21bc74795a0fa70b5c62a542ff86835e82d1b2eefebe82c689827d71856778`），冷启动均值 `submit→published` `23.874s → 14.7072s`（`−38.4%`）、热缓存 `14:05` 为 `14.1212s`（`context_cache_hit=1`）。
- **报告异步补全与交易解耦（D4 · 2026-12-31 开发验证完成，默认关闭待批准启用）**。迁移 [0038.sql](../modules/strategy_hermes/stage2/migrations/0038.sql) 新增 `report_enrichments`，由环境变量 `HERMES_ASYNC_REPORT_ENRICHMENT`（未设置/测试默认关闭，`on` 开启）控制。[report_enrichment.py](../modules/strategy_hermes/stage2/report_enrichment.py) 在 `PostgresLedger.publish` 同一事务内落库正式决策事件（`input_meta.detail_status="PENDING"`）、账户变更、执行通知、`redis` 交易投影与一条 `report_enrichments` 任务；将耗时的 `support_facts` 聚合与 QQ 研报渲染延后至后台 `enrichment_tick`（仅读冻结快照与不可变 `events` 行，最多 3 次重试，终态 `FAILED` 仅发一条独立告警，绝不写交易表或 `events`）。`NativeRounds.status()` 与工作台返回 `detail_status`/`detail_banner`（「详细报告生成中」/「详细报告生成失败，当前展示简版」），`octop` 投递在增强 `READY` 后入队。
- **轮间机会扫描与隔离轻轮次（D5 · 2027-01-01 已全链路接线并启用）**。迁移 [0039.sql](../modules/strategy_hermes/stage2/migrations/0039.sql) 新增 `opportunity_scans` 与 `native_light_round_jobs`。[opportunity_scan.py](../modules/strategy_hermes/stage2/opportunity_scan.py) 计算剔除午休的交易分钟间隔（`11:05→13:05` 为 `30` 分钟）、1/3/5 分钟超额斜率（`041` 涨跌幅与涨速统一除以 100；支持 `BREADTH_3M` 与 `STRENGTH_FLOW_3M` 双口径 `SLOPE_WATCH`）、`cutoff` / `as_of` 有界时点读取、`MUST_KEEP` 零遗漏与 `NOT_COLLECTED`/`NOT_DETAILED`/`WEAKENING` 三态，并由 `HERMES_OPPORTUNITY_SCAN=on` 在 `IntradayBreadth.evaluate_and_publish` 每次提交 `018`/`041` 后触发 `run_minute_opportunity_scan`。[intraday.py](../modules/strategy_hermes/stage2/intraday.py) `collect_books` 优先预热持仓、待单、`opportunity_scans` 焦点板块 ETF 与已记录 `watch_etf`。[light_rounds.py](../modules/strategy_hermes/stage2/light_rounds.py) 保留 OCTOP 原生调度 `10:05/11:05/13:35/14:50`（专家「轮间机会与退出观察」，Web 可见、可无代码换模），四轮统一拒绝 `buy_priority`/`etf_choices`/`order_action`/`buy_authorized`/`allocate` 等买卖授权字段，其中 `14:50` 固定为 `EXIT_SIGNAL_WATCH`；严格隔离不写 `round_tasks`/`events`/`rotation`/`cycles`、不调 `account_v22.report`。`HERMES_LIGHT_ROUNDS=on` 时，[runtime.py](../modules/strategy_hermes/runtime.py) 将 `stock_hermes_light_prepare/submit/status` 挂入 MCP（默认关闭维持 3 研判工具），[native_mcp.py](../modules/strategy_hermes/native_mcp.py) 与 [qq_task_notices.py](../modules/strategy_hermes/qq_task_notices.py) 为轻轮使用独立 `kind='light'`（标题「轮间机会观察 `<slot>`」，仅异常态发 QQ 通知，休市/窗口外 `SKIPPED` 静默）。[native_rounds.py](../modules/strategy_hermes/stage2/native_rounds.py) 将最新非 `14:50` `RECORDED` 轻观察与分钟扫描以只读字段 `inter_round_watch`（`trade_authorized=false`）附入正式轮参考输入。[octop_native_guard.py](../deploy/octop_native_guard.py) 已识别 `LIGHT_PATTERN`、`LIGHT_TOOLS`、`RECORDED` 终态及 `light:*` 配额熔断。配置与启用工具：[configure_octop_light.py](../tools/configure_octop_light.py)（支持 `--check`、`--apply`、`--enable-cron`）。
- **模型调用时限**。后端轮次期限为 600 秒。OCTOP 每轮最多调用模型 60 次。研判专家收到本轮带有效 `expires_at` 的 READY 回执后，[守卫](../deploy/octop_native_guard.py)每次按 `min(360, expires_at 距当前秒数 − 170)` 等待模型，预留 170 秒给提交和发布。修正工具参数沿用原期限。剩余研判时间非正时记录 `STOCK_NATIVE_ANALYSIS_BUDGET_EXHAUSTED`，停止发起模型请求。准备阶段、已提交后的查询、其他专家及缺失有效期限的调用仍限 240 秒。ETF 资料维护每个任务最多 24 次模型调用。
- **并发研判**。在上述 CommandCode 模型收到本轮 prepare/status 的有效 READY 回执、采用 `eligible-entries-v1` 且 submit 可用时，少于 10 个板块照常整轮分析，10 至 14 个分两批，15 个及以上分三批。按每个板块 JSON 的字符数估计负载，研究名单内每个另计 3,500，每次将当前最重的板块分给总负载最低的一批，批内保持冻结顺序。市场背景和原轮次 ID 共用，各批只收到各自的板块和研究名单。同一模型、同一套餐最多并发三次，分批和排序共享上面的研判时限，每一批和排序各计一次调用。
- **全轮提交**。子请求只生成草稿，守卫核对 run_id 和板块集合，不执行草稿中的工具。只有多批提出了带顺位的 ETF 选择时，才对这些候选的冻结事实、理由及已选 ETF 做一次统一排序。返回值须为候选 ID 的完整排列，只允许改写顺位。按原序合并为一份 submit 参数，沿用原 ETF 字段、全覆盖、证据、资格与顺位复核。批次遇到 408、425、429、500、502、503、504 或常见连接超时，最多尝试 3 次并使用 1、2 秒退避，所有尝试计入 60 次预算和原轮次时限。瞬时故障耗尽重试后，为该批逐板块补齐 UNKNOWN/NOT_COVERED、引用冻结的 current.ref、清空 ETF 选择，并记录降级日志，然后继续合并提交；这保住全板块报告与禁止未确认板块入选的边界。非瞬时错误、跨轮结果、顺位校验失败仍阻止提交。
- **核对与回退**。检查容器内 `/data/.octop/logs/octop.log` 的 `STOCK_NATIVE_ANALYSIS_BUDGET`、`STOCK_NATIVE_ANALYSIS_EFFORT`、`STOCK_NATIVE_BATCH`、`STOCK_NATIVE_DRAFT`、`STOCK_NATIVE_MERGED` 和 `STOCK_NATIVE_MODEL_TIMEOUT`，按 slot 对照 worker 的 `NATIVE_READY`、`NATIVE_PUBLISHED` 与持久回执。更新见[部署手册](../deploy/AUTOMATION.md)。回退时在空闲窗口恢复备份的守卫挂载和原技能，重建 OCTOP，核验五个挂载摘要、健康检查、专家和定时任务。股票系统和数据库无需迁移。
- 准备等待与耗时：技能规定状态为 `PREPARING` 时最多查询五次 `stock_hermes_status`，连同 prepare 本身的长轮询约可等待 300 秒，余下约 300 秒用于研判、提交和发布。worker 在 `NATIVE_READY` 或准备阶段失败的轮次日志行输出 `native.prepare_seconds`，按步骤列出本次准备的耗时（秒）：`inputs`、`supplier_refresh`、`account_inputs`、`overlay_mapping`、`directions`、`prior_reports`、`sector_evidence`、`catalyst_query`、`etf_policy`、`pair_facts`、`etf_facts`、`static_support`、`fact_catalog`、`retention`、`compact_pairs`、`freeze_compact`、`model_view`、`save`。该字段只写入 worker 日志，专家读到的状态回执不含。用 `docker logs stock-v4-worker 2>&1 | grep NATIVE_READY` 查看。
- 研判规则在 OCTOP 维护：「编辑专家 → 技能列表 → a-share-hotspot-scout」，对应工作区 `/data/.octop/stock-native-workspace/.octop/skills/a-share-hotspot-scout/SKILL.md`。专家保存的系统提示只有标记 `<<STOCK_NATIVE_RESEARCH_SKILL>>`，[守卫](../deploy/octop_native_guard.py)在每次研判调用模型前读取该技能全文替换标记，并去掉专家无法使用的技能列表说明。保存后下一次模型调用即生效，建议在非交易时段修改。
- 技能须为 UTF-8、2,000～64,000 字节，并包含 `stock_hermes_submit`、`etf_choices`、`evidence_refs`。通过检查的版本另存为 `.octop/stock-native-skill.last-good.md`；当前技能缺失或不合格时改用该版本并记 `STOCK_NATIVE_SKILL_FALLBACK reason=…`，两者都不可用时本轮以 `STOCK_NATIVE_SKILL_UNAVAILABLE` 失败。
- 每轮第一次模型调用记一行 `STOCK_NATIVE_SKILL slot=… sha256=… bytes=… source=workspace|last_good:<原因>`，用 `docker logs 1Panel-octop-6ivR 2>&1 | grep STOCK_NATIVE_SKILL` 查看各轮实际所用版本。READY 指令只写技能名与契约版本，不带摘要。
- 修改步骤、核查项和同步要求见[研判技能维护流程](octop-research-skill-maintenance.md)。只改判断规则和措辞时在 OCTOP 修改即可。改变提交字段或契约（新增字段、顺位格式等）时，后端校验须同步修改并发布。仓库的[技能文件](../skills/a-share-hotspot-scout/SKILL.md)是初始安装与历史存档，OCTOP 中的修改按需同步回仓库并记入变更记录。`tools/configure_octop_native.py` 安装标记提示，并把仓库技能（不含文件头）写入工作区。
- 宿主准备与开关见[自动研判部署](../deploy/AUTOMATION.md)。API 通过 HTTP 配置时，`tools/configure_octop_native.py --apply` 还需指定 `--workspace-host-dir`。采用停机配置时，通过 [本地配置工具](../tools/octop_native_local.py) 安装并读回核验。确认 worker 已切换至 `octop`、旧时钟已关闭后再启用五轮。
- OCTOP 镜像兼容覆盖与专用测试见 [OCTOP 验证](../tests_octop/README.md)。运行记录查看 OCTOP 的原生任务、会话、usage 和工作台的轮次回执。

在仓库根目录生成配置包。后端回归需 Linux 锁定依赖及隔离的 PostgreSQL、Redis 和 `STAGE2_TEST_ENV_FILE`。

```bash
python3 -B tools/configure_octop_native.py --model-ref "$OCTOP_MODEL_REF" --bundle-file "$APP_TMP_ROOT/native-bundle.json"
python -B -m unittest discover -s tests -p 'test_native_*.py' -v
python -B -m unittest discover -s tests -p test_compact_research.py -v
python -B -m unittest discover -s tests -p test_delivery_failure_receipt.py -v
```

## 失败后不会自动重试

三层都没有失败自动重试，失败只记录、通知，等下一轮：

- OCTOP 定时任务：到点执行一次，异常只写 `last_status=error` 和审计 `cron.run_failed`，不重跑；错过触发时刻超过 60 秒即跳过本次。
- 守卫：同一会话内只允许模型修正可恢复的工具错误（`ETF_FIELDS_INVALID`、`DECISIONS_SECTOR_COVERAGE_MISMATCH` 等）；会话结束时没有 `PUBLISHED`/`SKIPPED` 回执就以 `STOCK_NATIVE_*` 失败，不再拉起新会话。
- 后端：每个交易日每个 slot 只有一条 `native_round_jobs`，再次 `stock_hermes_prepare` 返回已有记录的状态（含 FAILED），不会重新准备；轮次期限 600 秒到期记 `NATIVE_ROUND_DEADLINE`。唯一的二次机会是下节的人工恢复授权，且只覆盖 PUBLISH 阶段失败。

失败回执由后端 `receive_native_failure` 入队一条 QQ 状态通知（`🟠 原生会话异常` 或 FAILED），每个 run 一条。

## 恢复当日发布失败的轮次

当原任务在 `PUBLISH` 阶段失败且留有已校验的冻结输入和决策，可在同一交易日 09:30 至 15:00 前（含午休）登记一次恢复授权。要求原任务仅尝试一次、报告尚未入账、没有其他轮次正在运行、没有更晚轮次已发布。[恢复条件](../modules/strategy_hermes/stage2/native_recovery.py)

```bash
python -B -m modules.strategy_hermes.stage2 --env-file /private/stage2.env --input-kind LIVE \
  authorize-publication-recovery ORIGINAL_RUN_UUID --calendar /private/calendar.json \
  --operator OPERATOR --reason '已核实本轮发布失败原因并完成修复'
```

授权 10 分钟内，在 OCTOP 的原任务点“立即执行”。worker 使用原轮次剩余的第二次机会、原证据、报告 ID 和 Outbox 唯一键。原失败记录和事实时间保留，恢复记录另记实际发布时间。重复领取返回同一任务，预算沿用原值。

## 新闻窗口专家（P2）

- 专家「热点新闻研判」使用标记 `stock-v4-news-windows-v1` 和[新闻打分技能](../skills/news-event-scorer/SKILL.md)。当前模型见上方配置。其调用时限仍为 240 秒。
- 6 个定时任务：08:50、09:28、10:28、12:58、13:58、14:23，周一至周五，每次新建会话，安装时为停用状态。指令格式为「执行热点新闻研判 N1，北京时间09:28。…」，守卫据此只放行新闻工具，每个窗口最多 8 次模型调用，以本窗口的 `PUBLISHED` 或服务端 `SKIPPED` 为完成条件。
- 配置：`python3 -B tools/configure_octop_news.py --apply --api-token-file <令牌文件>`（或在能读取 OCTOP 管理员环境变量的位置运行，自动登录取令牌）；启用：再加 `--enable-cron`。工具读回核验系统提示、模型、思考开关和任务指令。
- 守卫文件变更后，需要把新的 `deploy/octop_native_guard.py` 放到 OCTOP 宿主的 `.stock-qq/<版本>/assets/stock_native_rounds.py`，更新 compose 挂载并重建 OCTOP 容器；只在非交易时段操作。新闻任务不绑定 OCTOP 失败回执；开盘啦断源和窗口失败由 MCP 回执触发，每类每天最多 1 条 QQ 状态通知，其余在工作台「研判对比」页查看。
- 详细流程见[新闻窗口与板块新闻热度](news-pipeline.md)。

## 更新轮间提示词和正式预测契约

既有专家更新按 [v1.2 发布步骤](research-validation-v1.2.md) 使用 `tools.configure_octop_light --apply --preserve-cron-state`，先检查时区、专家和四个任务，保留各自启停、触发时间和路由。全启用参数只用于有明确启用要求的操作。正式预测需先同步专家 Skill、原生守卫与服务端兼容代码，再启用开关。保留旧提示词和守卫以备恢复。
