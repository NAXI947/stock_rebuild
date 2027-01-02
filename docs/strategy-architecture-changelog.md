# 策略与架构变更记录

## 2027-01-02 · 轮间轻研判与 ETF 穿透 v1.2（调测，未发布）

- 在 54b6e31 上增加 [v1.2 证据、复核与研判验证](research-validation-v1.2.md)。轻轮 v2 在前 30 个焦点上共享穿透证据，正式复核读取截止前的前 20 条机会，比较原池和扩展池并保护原活动方向。14:50 限风险范围。新任务租约 10 分钟，启动窗口不变。
- 迁移 0040 为分钟线和研究结果增加独立表，按数据日共用公共观测与 Outbox。四个版本及发布开关由 release.sh 和 Compose 双容器映射。可选正式 forecast 在渲染、排名及报告前隔离。开盘退出、止盈止损、预算、份额、费用、实盘桥和历史账本沿用既有版本。
- 代码入口包括 stage2/light_etf_evidence.py、forecast_contract.py、octop_analyst.py、shared_minutes.py、research_validation.py、research_queries.py、web/research-validation.js 及 deploy/octop_native_guard.py。同步采集、模型、ETF、交易链路、部署与架构说明。
- 调测完成后端全量 1,620 项（跳过 11 项）、旧库迁移、OCTOP 86 项、ETF 专项 38 项及真实行情分段回放。TickFlow 整池分钟接口在调测账户返回 403，历史批量实测两只各 241 条。后续回归、模拟扩容数据、缺口和上线顺序见[实测记录](research-validation-v1.2.md)。仍待独立统计校准、真实交易日模型与程序回执、峰值回放及故障恢复验收。

## 2027-01-02 · 轮动与机会五日跨日矩阵、多持仓弹性守卫与全周期穿透详情重构（已发布）

- **后端只读聚合**（[rotation_overview.py](../modules/strategy_hermes/rotation_overview.py)、[workspace_web.py](../modules/strategy_hermes/workspace_web.py)）：在单个 `REPEATABLE READ READ ONLY` 事务内新增 `build_rotation_board` 与 `read_sector_penetration`；`GET /api/v2/workspace/overview?days=1|3|5`（默认 `5`，保留原字段并附带 `rotation_board`）与 `GET /api/v2/workspace/rotation-sector?sector_id=...&days=1|3|5`（非法参数 `400 INVALID_OVERVIEW_QUERY`，不存在板块 `404 SECTOR_NOT_FOUND`）。
- **前端「纸感研报」重构与旧代码清理**（[app.js](../web/app.js)、[rotation-overview.css](../web/rotation-overview.css)、[index.html](../web/index.html)、[style.css](../web/style.css)）：落地 A 主页（默认 5 天 25 轮矩阵、即时切换 3 天 15 轮 / 1 天 9 节点交错轴、0/1–2/3–6/>6 动态持仓守卫舱、机会板块斜率微柱与载体门控）+ C 详情（双线走势与市场中位数带、`N×5` 二维表联动正式/轻轮依据、载体 ETF 日内 VWAP 与 L1 盘口、5 行准入/退出核验）；同步移除已废弃的 `roundsUI`、`roundChip`、`rotationGroups`、`openSectorModal`、`roundMatrix`、`overviewColumns` 及对应旧热力砖/圆角/旧矩阵 CSS。
- **验证结果（调测机 `106.53.186.201` 隔离环境，未改执行机 `36.134.112.19`）**：
  - 后端单测：`test_rotation_overview.py` **3/3 通过**，`test_workspace_web.py` **26/26 通过**。
  - 前端语法与 UI 单测：`node --check web/app.js` 与 `node --test tests/*ui.mjs` **153/153 通过**（移除已废弃 `openSectorModal` 旧弹窗测试，新增 [test_rotation_overview_ui.mjs](../tests/test_rotation_overview_ui.mjs) 3 项）。
  - 真实 5 天线上快照无头 Chromium 回放（`2026-12-25..12-31`，24/25 轮含 `12-30 09:35` 缺轮、2 只真实在仓 ETF + 5 持仓紧凑守卫表模拟态）：`1440x1024`（机会表与 5 持仓紧凑表滚动容器均为 `1146/1146`，无横向溢出与遮挡）、`1280x900`、`390x844` 均零横向溢出、零控制台报错；浏览前后 `report_summaries=24`、`opportunity_scans=1`、`native_light_round_jobs=0`、`collection_requests=0` 完全一致，零写入。
- **发布状态**：已通过 GitHub Actions 验收构建与摘要审批，经 `deploy/release.sh` 发布至执行服务器 `36.134.112.19`（无数据库迁移、无交易参数变更）；同步补齐 `Dockerfile`、`web/Dockerfile`、`web/nginx.conf` 静态文件白名单与 CI 前端单测入口。

```sh
cd /opt/workspace/board-rig && SRC=/opt/workspace/rotation-overview-20270102 bash run -m unittest discover -s tests -p 'test_rotation_overview.py' -v
cd /opt/workspace/board-rig && SRC=/opt/workspace/rotation-overview-20270102 bash run -m unittest discover -s tests -p 'test_workspace_web.py' -v
docker run --rm --network none -v /opt/workspace/rotation-overview-20270102:/src:ro -w /src node:22-alpine sh -c 'node --check web/app.js && node --test tests/*ui.mjs'
```

## 2027-01-02 · 配额窗口重置先校验来源新鲜度

- [OCTOP 守卫](../deploy/octop_native_guard.py)先完成 300 秒同步、120 秒调用滞后、18000/1800 秒来源年龄检查，再判断窗口重置。只有最近调用存在且严格早于重置时刻才返回 0；重置后已有调用或调用时间缺失时记录 `STOCK_NATIVE_QUOTA_RESET_UNREFRESHED` 并返回无有效读数。原来归零分支提前返回，可能跳过来源检查。
- 保留 45% 阈值、无有效读数时继续运行、正式五轮优先及已开始轮次收口规则。本次只更新 OCTOP 守卫挂载，无数据库迁移或买卖参数变更。
- [边界回归](../tests_octop/test_native_guard.py)覆盖重置前后及恰好重置时的调用、缺失调用时间、来源过期、阈值等号和新窗口采样。OCTOP 1.0.3 离线守卫/投递/分批回归 54/54 通过；执行机实际守卫 14 个边界场景全部通过，导出器到守卫的原遗漏场景返回 `None`。
- 2027-01-02 11:03:38（北京时间）在无活动任务与租约时更新执行机守卫持久挂载并重建 OCTOP，健康正常，五文件摘要通过；专家 5 个、任务 18 个（启用 17 个）及定时配置保持一致。守卫 SHA-256 为 `510ae545a049a70ddf6d3cab774d3a2f0fb2cf5ef572b9e4af40d82c428ec575`，备份与部署清单位于 `/opt/1panel/apps/octop/octop/.stock-qq/quota-reset-20270102/`。本次沿用既有 1.0.3 挂载，未使用固定为 1.0.2 的旧补丁生成器。

## 2027-01-01 · 月度对账导出修复

生产验收时，用复盘库副本和只读业务库重建 2026 年 12 月月表，在生成「买点机会与口径」时遇到未定义变量 `ns`。[月报导出](../tools/monthly_book.py) 改为传入当前账户的 `namespace`。[回归用例](../tests/test_monthly_book.py) 核对了查询的运行空间、日期、个股前向模式和检查帧数。运行 `python3 deploy/monthly_review_service.py test` 通过 35 项，隔离导出生成 16 张工作表，双账户净值 2 行，个股流水 0 行。正式归档保留原件。该修复仅影响月报导出，沿用原数据库和交易参数。

## 2027-01-01 · 熊市个股准入独立核算与交易规则追踪

- [母基冻结](../modules/stock_penetration/sources.py)记录报告报价对应的日内最高价。[个股准入](../modules/stock_penetration/dual_rank.py)以 `stock-entry-v2` 核算报告涨幅、报告最高涨幅和实时涨幅，主组 2.5%，观察组 2.75% 和 3.0%。ETF 成交与否不作为个股条件。保留风险、席位、涨幅与 T+1 约束。
- [调度与记账](../modules/stock_penetration/dual_service.py)复用同批行情，独立模拟观察组。[采集](../modules/strategy_hermes/stage2/dual_collect.py)合并缺失报价，并行取五档与证券资料，决策前复核共享报价。观察组持仓和委托纳入清退保护。无需数据库迁移，回退前按[双账户文档](stock-dual-paper.md)清退。
- [个股交易规则追踪](../web/stock-penetration.js)按模拟交易、规则追踪和个股门限分栏。[查询](../modules/stock_penetration/dual_view.py)从主组卖出成交汇总已实现盈亏，无成交时曲线为空。规则诊断仅含股票。四轨研究保留在验证页。`/stock-penetration/rule-tracking/export` 返回个股模拟流水、已实现序列和门限对照，历史研究轮次与首选股可从验证页查询。[月度账本](../tools/monthly_book.py)增加个股准入版本、门限与分组结果。
- 调测机隔离环境验证 189 项通过，前端 158 项通过。含部分成交、跨日退出、事务回滚、只在 3.0% 组发生买卖且主组收益为空、观察组清退保护。12 月 30 日真实样本有 37 只候选，接口返回 6 条个股规则事件，成交导出和收益序列均为空。Chrome 用该响应核对三标签、空态和配置链接。
- 12 月 31 日历史读数在调测环境按原报价回放。36 份冻结母基报价均成功匹配日内最高价。27 帧共 1,737 股次，其中 1,274 股次报价缺失或过期，309 股次窗口结束。三组均无连续两帧达标且留有报单时间的候选。新采集耗时、真实供应商请求回执和新增前向成交留待发布后交易时段核对。
- 以下命令在调测机隔离源码目录与本地仓库分别执行。调测脚本需已有的测试数据库与缓存。

```sh
export SRC="$PWD"
/opt/workspace/ci-rig/t.sh -c "import sys,unittest;sys.path.insert(0,\"tests\"); unittest.main(module=None)" test_stock_penetration_sources test_stock_penetration_dual test_stock_penetration_store test_stock_penetration_board test_stock_penetration_rule_tracking test_module_policies test_rule_configuration test_stock_penetration_sampling test_stock_penetration_outcomes test_stock_penetration_exit test_stock_penetration_scoring test_monthly_book test_market_collection test_quote_concurrency test_delivery_isolation test_delivery_failure_receipt test_market_stream test_v224_chase_high test_v223_chase_guard test_v225_unified_red test_workspace_web -q
node --test --test-reporter=spec tests/*.mjs
git -c core.safecrlf=false diff --check
```

## 2027-01-01 · 复核补充修复：正式轮 `as_of` 截点传递与 Magpie 配额 `source_read_at` / `last_served_at` 新鲜度校验

- **正式轮截点（[native_rounds.py](../modules/strategy_hermes/stage2/native_rounds.py)）**：`_read_inter_round_watch()` 改为调用 `latest_scan(conn, ledger.ns, day, as_of=cutoff)`，消除准备期间落库新扫描（`source_at > cutoff`）时遮蔽截点前有效扫描的问题；[test_d5_opportunity_and_light.py](../tests/test_d5_opportunity_and_light.py) 在隔离 PostgreSQL 同时插入 `10:05` 与 `15:00` 扫描进行回归。
- **配额原始采样新鲜度（[export_magpie_quota.py](../tools/export_magpie_quota.py)、[octop_native_guard.py](../deploy/octop_native_guard.py)）**：导出器优先选取未发生 `served_at > read_at + 120s` 滞后的活跃 key，并一并输出 `source_read_at` 与 `last_served_at`；守卫对 `stock-native-quota-v1` 增加 `exported_at <= 300s`、原始采样必填、`last_served_at - source_read_at <= 120s`（无 `last_served_at` 时 `<= 1800s`）、静默硬上限 `18000s` 以及跨 `resets_at` 自动归 `0.0`，兼容 Magpie `--no-open` 事件驱动刷新与轮间/午休无调用静默期。

## 2027-01-01 · 审核复核修复（F1~F3 与 B1~B5）：041 单位、SLOPE_WATCH 强度资金口径、cutoff 有界查询、轻轮通知与 Magpie 5h 配额熔断

- **修复范围**（基于 `main @ 9315e3f`）：
  1. **F1（`041` 涨跌幅单位）**：[opportunity_scan.py](../modules/strategy_hermes/stage2/opportunity_scan.py) 移除 `abs(ret_raw) > 0.5` 分支，将 `041` `row[3]`（涨跌幅）与 `row[4]`（涨速）统一按百分点除以 `100` 转为小数比例。
  2. **F3（`SLOPE_WATCH` 判定闭合）**：[opportunity_scan.py](../modules/strategy_hermes/stage2/opportunity_scan.py) 读取 `041` 已有的 `strength`（`row[2]`）、`turnover_cny`（`row[5]`）、主力净流入 `net_inflow_cny`（`row[6]`）；优先保留成分 `up_ratio` 口径（`BREADTH_3M`），无成分涨跌家数时改用 3 分钟强度增量叠加主力资金不背离（`STRENGTH_FLOW_3M`），并记录 `slope_basis` 与 `slope_basis_counts`。
  3. **B1（`cutoff` 时点隔离与有界查询）**：`read_committed_minute_boards(..., cutoff=...)` 与 `latest_scan(..., as_of=...)` 增加时间上界并改用 `ORDER BY collected_at DESC, batch_id DESC LIMIT` 有界读取（单次 `max(80, max_minutes*8)` 行）；同步接入 `run_minute_opportunity_scan`、[intraday.py](../modules/strategy_hermes/stage2/intraday.py) 与 [light_rounds.py](../modules/strategy_hermes/stage2/light_rounds.py)。
  4. **B2（轻轮 QQ 状态告警误报）**：[native_mcp.py](../modules/strategy_hermes/native_mcp.py) 与 [qq_task_notices.py](../modules/strategy_hermes/qq_task_notices.py) 新增独立 `kind='light'`（「轮间机会观察 `<slot>`」），非交易日/窗口外 `SKIPPED` 静默，仅 `FAILED`/`PAUSED`/`CANCELLED` 推送。
  5. **F2 + B3（Magpie 5h 配额真实输入与优雅熔断）**：新增 [export_magpie_quota.py](../tools/export_magpie_quota.py)（脱敏导出 Magpie `5 hours` 窗口 `0..1` 比例）；[octop_native_guard.py](../deploy/octop_native_guard.py) 支持默认 `/data/.octop/stock-native-quota.json` 与 `1800s` 新鲜度校验，且仅在首轮模型/工具调用前熔断防止 `READY` 悬停；[octop_native_delivery.py](../deploy/octop_native_delivery.py) 将 `STOCK_NATIVE_QUOTA_FUSE_SKIP` 转为优雅「配额保护跳过」回执而不按任务崩溃报错。
  6. **B4（方式 A 早盘预热窗与四轮统一禁买字段校验）**：[v22_monitor.py](../modules/strategy_hermes/stage2/v22_monitor.py) 新增 `MORNING_EARLY_PREHEAT = (09:36:45, 09:38:15)` 覆盖方式 A 早盘发布窗口；[light_rounds.py](../modules/strategy_hermes/stage2/light_rounds.py) 四轮统一拒绝 `FORBIDDEN_AUTH_KEYS`。
  7. **B5（分支归并）**：清理临时分支 `fix/351-acceptance-20270101` 与调测机临时 worktree，统一归并回 `main`。
- **正式策略边界**：不重写历史扫描/报告/成交，正式五轮选股、实盘数量保护与 `strategy_policies v1`（`2027-01-04` 方式 A）保持不变。
- **验证**：`test_d5_opportunity_and_light`、`test_qq_task_notices`、`test_magpie_quota_export`、`tests_octop/test_native_guard`、`tests_octop/test_native_delivery` 及 GitHub Actions 全量流水线。

## 2027-01-01 · D5 全链路接线与启用（分钟扫描、盘口预热、轻轮只读注入、MCP 与 OCTOP 守卫/定时任务、快速盘口开关）

- **改动范围**。补齐 `D5` 剩余 5 处运行时接线并保留全部正式五轮授权硬边界：
  1. [opportunity_scan.py](../modules/strategy_hermes/stage2/opportunity_scan.py) 新增 `HERMES_OPPORTUNITY_SCAN` 开关与 `run_minute_opportunity_scan()`（修复从 `rotation.body` 读取 `member` 字段）；[intraday_breadth.py](../modules/strategy_hermes/stage2/intraday_breadth.py) 在 `018`/`041` 提交后自动执行分钟扫描写入 `opportunity_scans`。
  2. [intraday.py](../modules/strategy_hermes/stage2/intraday.py) 新增 `_preheat_priority_codes()` 优先将持仓、待单、分钟扫描焦点及已记录 `watch_etf` 排入 100 只盘口预算前排；[native_rounds.py](../modules/strategy_hermes/stage2/native_rounds.py) 新增 `HERMES_LIGHT_ROUNDS` 与 `_read_inter_round_watch()`，在正式轮输入附带只读字段 `inter_round_watch`（`trade_authorized=false`，排除 `14:50` 退出观察）。
  3. [runtime.py](../modules/strategy_hermes/runtime.py) 在 `HERMES_LIGHT_ROUNDS=on` 时挂载 `stock_hermes_light_*` 三工具；[v22_worker.py](../modules/strategy_hermes/stage2/v22_worker.py) 从 `HERMES_FAST_DEPTH_ENABLED`/`HERMES_FAST_DEPTH_SECONDS` 注入自适应快速五档；[release.sh](../deploy/release.sh) 与 [docker-compose.automation.yml](../deploy/docker-compose.automation.yml) 新增 `STOCK_LIGHT_ROUNDS`、`STOCK_OPPORTUNITY_SCAN`、`STOCK_FAST_DEPTH`、`STOCK_ASYNC_REPORT_ENRICHMENT` 透传（默认 `off`）。
  4. [octop_native_guard.py](../deploy/octop_native_guard.py) 新增 `LIGHT_PATTERN`、`LIGHT_TOOLS`、`LIGHT_MODEL_CALLS=12`、`RECORDED` 终态、`light_completed()` 与 `_check_tool`/`after_agent` 隔离校验，跳过正式五轮技能注入与批处理，保留 `light:*` `45%` 配额熔断。
  5. [configure_octop_light.py](../tools/configure_octop_light.py) 扩展 `--apply` / `--enable-cron`，支持通过 OCTOP API 创建「轮间机会与退出观察」专家与 `10:05/11:05/13:35/14:50` 定时任务。
- **验证**。调测机 `test_d5_opportunity_and_light` **6/6 OK**，`octop:1.0.3` `test_native_guard` + `test_native_batches` **42/42 OK**，`ci.sh dev-d5`：`migration OK`、`suite 1591 tests in 400.756s OK (skipped=11)`、`acceptance OK`、`web 135/135 pass`。
- **入口文档**。[OCTOP 原生研判](octop-native-automation.md)、[数据更新与补采](data-updates.md)、[自动化部署](../deploy/AUTOMATION.md)。

## 2026-12-31 · OCTOP-ETF-3.5.1 第一波第二阶段与第二波完成（D1b + D2 + D3b + D4~D7 · 开发与全量验证完成，待批准切流）

- **阶段与边界**。在 `main @ c5cd301af0961d03a19c6ae5e4b84dd2bc99c2e2` 之上完成 `OCTOP-ETF-3.5.1` 全部剩余工作包（`D1b`、`D2`、`D3b`、`D4`、`D5`、`D6`、`D7`），所有验证均在本地与调测隔离环境 `106.53.186.201:/opt/workspace/stock-v4-dev-351` 执行。**未推送 `origin/main`，未覆盖或重启任何运行中生产服务/容器**（`stock-v4-worker`/`backend`/`monthly-review` 镜像 `483b278df0df`、`stock-v4-web` `06a91c41d085`、`1Panel-octop-6ivR` `octop:1.0.3`、`/opt/hermes-signal-bridge/qmt_bridge/live_follow.py` 摘要 `66e0714701b5...` 均保持原状）。
- **D1b 等价提速（[penetration.py](../modules/strategy_hermes/stage2/penetration.py)、[etf_statistics.py](../modules/strategy_hermes/stage2/etf_statistics.py)、[native_rounds.py](../modules/strategy_hermes/stage2/native_rounds.py)、[test_d1b_equivalence.py](../tests/test_d1b_equivalence.py)）**。单趟 `prepare_etf_facts` 复用当轮穿透事实，`_usable_stock_window` 改值键缓存并继续经 `_usable_stock_quotes` 委托；`_CONTEXT_CACHE` 改用业务印记 `cutoff:mapping_version:market_snapshot_id` 与 UTF-8 原始 JSON 字符串（命中 `json.loads`，消除 `md5(context::text)` TOAST 解压与 `deepcopy`）。`2026-12-31` 五轮真实回放：5/5 `PUBLISHED`、`candidates` 全一致、`rec_diff_count=0`、`nested_ok=True`；`14:05` `prepare_etf_facts` **`19.5298s → 0.8943s`（21.8×，SHA-256 `8a21bc74795a0fa70b5c62a542ff86835e82d1b2eefebe82c689827d71856778`）**；五轮冷均值：`submit_validate` `0.535s → 0.0809s`（−84.9%）、`recommendations` `19.158s → 10.6295s`（−44.5%）、`ledger_transaction` `2.734s → 2.1758s`、`submit→published` `23.874s → 14.7072s`（−38.4%）；热缓存 `14:05` `context_cache_hit=1`、`job_load=0.3543s`、`submit→published=14.1212s`（−40.8%）。
- **D2 首仓买点保护与滑点分离核算（[0037.sql](../modules/strategy_hermes/stage2/migrations/0037.sql)、[entry_guard.py](../modules/strategy_hermes/entry_guard.py)、[strategy_policy.py](../modules/strategy_hermes/strategy_policy.py)、[account_v22.py](../modules/strategy_hermes/account_v22.py)、[v22_monitor.py](../modules/strategy_hermes/stage2/v22_monitor.py)、[test_d2_entry_guard.py](../tests/test_d2_entry_guard.py)）**。新增 `entry_opportunities` 与 `entry_checks`；`P0` 在 `v226`/开启 `entry_guard` 账户分列 `raw_price`、`trade_amount`、`slippage_cny`、`cost_model_version`（历史账户 `finish()` 剥离以保黄金快照零 diff）；早盘与盘中独立 `0.40%` 基准上限（向下取整）；独立 `book_observed_at` 回落确认与独立 `0.5s` 到期时钟 `sweep_expiry(now, state=state)`（断流取消挂单 `ENTRY_WAIT_EXPIRED`，迟到报价不复活）。
- **D3b 限价授权透传与撤单（[v22_views.py](../modules/strategy_hermes/v22_views.py)、[live_follow.py](../qmt_bridge/live_follow.py)、[test_pending_relay.py](../tests/test_pending_relay.py)）**。透出 `entry_cap_price`/`entry_valid_until`/`entry_auth`，跟单阻断 `ENTRY_AUTH_EXPIRED`/`ASK_ABOVE_ENTRY_CAP` 并将放行限价经 `pending_relay` 原样写入共享内存精确 `px`（如 `"0.746"`）；本机 `test_live_follow` + `test_pending_relay` **80/80 OK**。
- **D4 报告异步补全与交易解耦（[0038.sql](../modules/strategy_hermes/stage2/migrations/0038.sql)、[report_enrichment.py](../modules/strategy_hermes/stage2/report_enrichment.py)、[postgres.py](../modules/strategy_hermes/stage2/postgres.py)、[schedule.py](../modules/strategy_hermes/stage2/schedule.py)、[test_d4_report_enrichment.py](../tests/test_d4_report_enrichment.py)）**。开关 `HERMES_ASYNC_REPORT_ENRICHMENT` 默认关闭；开启后同事务写正式事件（`detail_status="PENDING"`）、账户/通知、`redis` 投影及 `report_enrichments`，延后 `support_facts` 与 QQ 渲染至 `enrichment_lane`（仅读冻结快照，最多 3 次重试，终态 `FAILED` 仅发一条独立告警）。`2026-12-31 14:05` 真实材料双轮对比（`off` vs `on`）：**`trading_diff`（`cycles`/`orders`/`candidates`）全 `false`**；`support_facts_seconds` `0.2033s/0.2035s → 0s`、`ledger_transaction` CPU `0.7823s/0.7718s → 0.5695s/0.5742s`、`events.payload` `4,848,257B → 3,972,611B`（**−18.1%**）、`targets` 先 `["redis"]` 后经 `enrichment_tick`（`1.6959s/1.6934s`、`READY`）补投 `["octop","redis"]`。实测发现 `outbox_seconds` 仍为 `~1.89–2.09s`，主要耗时来自发布事务内写入多 MB JSONB（`events.payload` 与 `report_enrichments.frozen_snapshot`）。
- **D5 分钟机会扫描、OCTOP 轻轮次与自适应盘口（[0039.sql](../modules/strategy_hermes/stage2/migrations/0039.sql)、[opportunity_scan.py](../modules/strategy_hermes/stage2/opportunity_scan.py)、[light_rounds.py](../modules/strategy_hermes/stage2/light_rounds.py)、[configure_octop_light.py](../tools/configure_octop_light.py)、[native_mcp.py](../modules/strategy_hermes/native_mcp.py)、[intraday.py](../modules/strategy_hermes/stage2/intraday.py)、[test_d5_opportunity_and_light.py](../tests/test_d5_opportunity_and_light.py)）**。剔除午休计算连续交易分钟（`11:05→13:05`=`30m`）、`MUST_KEEP` 零遗漏与三态标记；`10:05/11:05/13:35/14:50` 轻轮继续托管 OCTOP（`--check` 输出 `LIGHT_BUNDLE_OK`），`14:50` 固定 `EXIT_SIGNAL_WATCH` 并严禁买卖授权，严格隔离正式表；MCP 默认保持 3 工具，`light=True` 可选追加 3 个轻轮工具；`QuoteMonitor` 自适应 `1.5–2.0s` 快速盘口遇 429 或连续 2 次超时自动置位 `fast_depth_degraded=True` 并退避至 `>=5s`（恢复后回落 `5s` 基准），研究盘口按 `<=100` 只分批。
- **D6 规则追踪双口径、工作台与月报（[restriction_impacts.py](../modules/strategy_hermes/restriction_impacts.py)、[rule_configuration.py](../modules/strategy_hermes/rule_configuration.py)、[monthly_book.py](../tools/monthly_book.py)、[strategy-policy.js](../web/strategy-policy.js)、[rule-configuration.js](../web/rule-configuration.js)）**。ETF 追踪规则目录由 25 项扩至 **32 项**；`read()` 在同一 `REPEATABLE READ` 只读事务读取 `entry_opportunities`，按 `opportunity_id` 去重分离 `LIVE_ACTUAL_BENCHMARK` 与 `COUNTERFACTUAL_BOOK` 及互斥 `three_columns`；月表增补「买点机会与口径」与 `recommend_monthly_action()`。
- **D7 全链路演练与 CI 门禁（[test_d7_full_chain_rehearsal.py](../tests/test_d7_full_chain_rehearsal.py)）**。覆盖 `515980.SH`（锚价 `0.744` → 上限 `0.746`）三分支演练、`LiveFollower` + `Relay` 透传、扫描与三列口径。调测机修复 `schedule.py` 中 `light_lane`/`enrichment_lane` 生命周期对齐 `news_lane`（跳过 `--once` 与无 `_connect` 测试替身，消除 6 处报错）后全量验收通过：**`migration OK`、`suite 1591 tests in 427.696s OK (skipped=11)`、`acceptance 38/38 OK`、`web 135/135 pass (0 fail)`**。
- **入口文档**。[QMT 实盘链路](qmt-live-shm.md)、[OCTOP 原生研判](octop-native-automation.md)、[ETF 策略配置与规则追踪](strategy-policy.md)、[数据更新与补采](data-updates.md)。
- **待办**。生产切流、数据库迁移 `0036–0039`、双目录跟单更新、OCTOP 守卫/轻轮配置与功能开关（`HERMES_ASYNC_REPORT_ENRICHMENT`、`fast_depth_enabled`、`entry_guard` 影子试运行）均待用户明确批准后执行。

## 2026-12-31 · OCTOP-ETF-3.5.1 第一波第一阶段（三端对齐 + D3a + D0 + D1a + D1c · 开发与全链路真实验证完成，待批准切流）

- **阶段与边界**。三端（本机、调测机 `106.53.186.201:/opt/workspace/stock-v4-source`、执行机 `36.134.112.19:/opt/stock-v4-source`）已对齐 `main @ c5cd301af0961d03a19c6ae5e4b84dd2bc99c2e2`（与运行中 `stock-v4-worker` 镜像 `483b278df0df` 一致）。本次全部修改均在本地与调测隔离环境 `/opt/workspace/stock-v4-dev-351` 开发验证；未推送 `origin/main`，未覆盖或重启任何运行中生产服务/容器（`stock-v4-worker`、`1Panel-octop-6ivR`、`/opt/hermes-signal-bridge`、`/opt/hermes-live-follow-shadow`）。
- **D3a 跟单数量安全（[live_follow.py](../qmt_bridge/live_follow.py)、[test_live_follow.py](../tests/test_live_follow.py)、[test_pending_relay.py](../tests/test_pending_relay.py)）**。新增 SQLite `add_intent` 表与 `_parse_view` 分批字段；首次同步含 2 批及以上阻断并记 `MULTI_TRANCHE_SYNC_BLOCKED`；首仓在途/撤单在途时持久化 `WAIT_BASE_FINAL` 并挂起补仓等待终态重审；周期进入 `WAIT_EXIT`/`CLOSED` 或有在途 SELL 父单时终结为 `CYCLE_EXITING`；零底仓终结为 `SKIP_NO_BASE_POSITION`；第二笔授权上限独立取 `min(tranche2_auth, cycle_gap)`，不结转首仓部分成交缺口。本机 74 项回归全部 `OK`（含 6 类场景与 7 组跨端 44/45/46/54s 边界）。
- **D0 基线与发布 10 段计时（[0036.sql](../modules/strategy_hermes/stage2/migrations/0036.sql)、[publish_timing.py](../modules/strategy_hermes/stage2/publish_timing.py)、[penetration.py](../modules/strategy_hermes/stage2/penetration.py)、[worker.py](../modules/strategy_hermes/stage2/worker.py)、[postgres.py](../modules/strategy_hermes/stage2/postgres.py)、[native_rounds.py](../modules/strategy_hermes/stage2/native_rounds.py)）**。新增独立表 `native_round_publish_metrics`（保持 `native_round_jobs` 列结构兼容），记录 `submit_validate`、`queue_wait`、`job_load`、`materialize`、`recommendations`、`publish_metadata`、`ledger_transaction`、嵌套 `account_apply`、`publish_ack`、`delivery` 及 `self` 去重口径。调测机对 `2026-12-31` 真实五轮（`09:35/10:35/13:05/14:05/14:30`）回放：**5/5 `PUBLISHED`、`etf_recommendations` 与 `candidates`（6/6、9/9、9/9、9/9、3/3）100% 一致、`nested_ok=True`**。五轮均值：`recommendations` **19.16s**（峰值 20.66s，穿透复算 16.05~18.95s）、`ledger_transaction` **2.73s**（其中 `outbox_seconds` 2.10~3.08s、`support_facts` 0.25~0.28s、`store_events` 0.03~0.12s）、`job_load` **0.57s**、`submit_validate` **0.54s**（均重复解码约 23MB `context` 各 ~0.24s，校验仅 0.0002s）、`queue_wait` **0.44s**、`materialize` **0.14s**、`publish_metadata` **0.025s**、`publish_ack` **0.007s**。据此确定 `D1b` 优先顺序：穿透复用 → `outbox` 异步剥离（D4）→ `context` 双重解码与瘦身。
- **D1a 行情超时诊断与双会话隔离（[http_json.py](../modules/strategy_hermes/stage2/http_json.py)、[provider_errors.py](../modules/strategy_hermes/stage2/provider_errors.py)、[v22_worker.py](../modules/strategy_hermes/stage2/v22_worker.py)、[test_http_json_diagnostics.py](../tests/test_http_json_diagnostics.py)）**。执行机只读探针复现旧 10s 超时下 172KB `CN_ETF` 快照在 `ttfb_ms=3217.4` 后于 `phase='read'` 满 `10001.6ms` 截断；新增 `select` 半开连接预检丢弃、严格数值/枚举白名单 `safe_details.diagnostics`（仅 `CONNECTION_FAILED` 挂载以保留 `HTTP_STATUS` 既有契约）、独立 `TICKFLOW_DEPTH_SESSION` 与 `fetch_live_etf_quotes` 默认 `15.0s` / `fetch_live_etf_depth` 默认 `10.0s` 可配超时。执行机复测 10/10 `CN_ETF` 快照成功（`883.1~5960.0ms`），4/4 并发 `DEPTH` 成功且 `lock_wait_ms=0.0`（复用 `422.6ms`）。
- **D1c OCTOP 守卫解耦、换模兼容与配额熔断（[octop_native_guard.py](../deploy/octop_native_guard.py)、[test_native_batches.py](../tests_octop/test_native_batches.py)）**。解耦 `native_batch_*` 与 `native_reasoning_effort_*`，默认仅对 `commandcode-plan/deepseek/deepseek-v4.1-flash` 注入 `reasoning_effort`，对 `group/never-stuck` 启用分批且省略 `reasoning_effort`；支持 Web 端未知模型平滑回退、单次受控 400 参数降级、工具预算防双计、`response_metadata` 真实模型名、5h 配额 45% 熔断（跳过 `light:*`/`counter:*`）及 `decisions` list 兼容。隔离 `octop:1.0.3` 单测 `test_native_guard` 26/26、`test_native_batches` 15/15 通过（`test_native_patch` 1 项为原镜像既有锚点差异）。执行机对真实 `14:05`（22 方向、10 研究名单）调用 `magpie_tel/group/never-stuck` 实测：3 批 `97.85s`（4 次调用、`49,796` output tokens）、4 批 `89.86s`（5 次调用、`58,829` output tokens），22/22 全覆盖、`any_reasoning_effort=false`、未知模型回退与 50% 配额熔断全部验证通过。
- **入口文档**。[QMT 实盘链路](qmt-live-shm.md)、[OCTOP 原生研判](octop-native-automation.md)、[数据更新与补采](data-updates.md)。
- **待办**。生产切流、双目录同步、守卫挂载更新与线上整日采样待用户批准；`D1b`、`D2`、`D3b` 及第二波 `D4~D7` 待开发。

## 2026-12-30 · 行情与数据采集页面排版修复（`market-collection`）

- 修复「行情与数据采集」在 `全部 / ETF / 个股` 三视图及窄屏下的排版问题，零后端接口、交易规则与数据结构变更：
  1. **第二屏跨栏消除空洞与半宽挤压**：`全部` 视图下将「ETF 日线与实时摘要」改为跨双栏全宽双列子块；`ETF` 视图下将内嵌既有 ETF 采集页与卡点面板改为跨双栏全宽展示，并隐藏内嵌重复刊头与重复口径折叠（保留 DOM 兼容断言）。
  2. **修复巨型复选框与间距缺失**：`仅看异常` 复选框脱离 `.admin-field`（原继承 `138×44px` 输入框尺寸）；根容器补齐 `etf-collection-page` 与 `.mc-content` 网格间距，消除表格 `<p>` 外边距与折叠区贴死问题。
  3. **紧凑双层刊头与四卡等高**：重排页头控件与品种胶囊为紧凑双层刊头；压缩四卡内环形仪表并贴底对齐分品种摘要；`horizontalBarsSvg` 扩大柱轨道减少右侧留白；按需分支改为三列对齐，移除字面量 `- - -` 线框文本。
  4. **四时钟默认聚焦与纸感主题令牌**：自动优先聚焦具备有效 `clocks` 的异常/待核证券并补图例（无时钟时显示明确文案）；补齐 `body.page-etf-collection` 下 `.em-tone-unknown` 与轨道色覆盖。
- 涉及文件：`web/admin-charts.js`、`web/market-collection.js`、`web/market-collection.css`、`tests/test_market_collection_ui.mjs`。

## 2026-12-30 · 行情与数据采集统一监控（第一期 · 调测完成待发布）

- **阶段与边界**。第一期「可见性与最小证据」在调测机 106.53.186.201 独立检出（`/opt/workspace/market-collection-20261230`，`main@1473ff0` + 本轮 overlay）开发并验收完成。未触碰执行服务器 36.134.112.19（仅按方案做只读回放核验），未提交未推送 GitHub。上一轮「个股策略与模块开关」「ETF 交易规则与风控」成果与旧评审环境保留不回退。
- **变更前**。原「ETF 数据采集」页仅覆盖 ETF 日线补采；个股双账户采集缺统一监控，历史帧报价超时无法区分母基证据缺失与个股自身超时，准入漏斗与四时钟不可见。
- **变更后**。升级为「行情与数据采集」单页三屏（页头四卡 → 准入阶梯与卡点归因 → 异常优先明细），ETF 视图完整嵌入原采集能力。新增只读聚合 [market_collection.py](../modules/strategy_hermes/market_collection.py)（四张状态卡、四层准入漏斗 + 按需分支、10 类互斥归因、四时钟、快照指纹、CSV 导出、空态矩阵、日志归属），[workspace_web.py](../modules/strategy_hermes/workspace_web.py) 注册 `/market-collection`、`/items`、`/export` 三个只读路由。最小写入补强：[dual_collect.py](../modules/stock_penetration/dual_collect.py) 帧诊断 `diag_v1`、[dual_service.py](../modules/stock_penetration/dual_service.py) summary 窄保护、[bulk_collect.py](../modules/stock_penetration/bulk_collect.py) `RequestLog` 补 `ns`（仅审计 STARTED/FAILED，SAVED 与复用返回值原样）。前端抽取 [admin-charts.js](../web/admin-charts.js) 公共图表组件，新增 [market-collection.js](../web/market-collection.js)/css；[index.html](../web/index.html)/[app.js](../web/app.js) 菜单升级并兼容旧 `etf-collection` 路由。
- **关键口径**。历史帧 ETF 报价严格用决策时点前批次，严禁当前快照回填；历史证据不足单列「待核」（`EVIDENCE_INCOMPLETE`/`PARTIAL`），不伪装全绿、不静默回退日期；分段 P95 独立计算严禁相加；页面只读已入库数据，刷新/重连/导出不新增供应商请求。
- **本轮修复**。页头操作区窄屏横向溢出（覆盖 `data-updates.css` 的 `flex-shrink:0`）；`load()` 缓存命中未复位 `loading` 致刷新按钮停留「读取中…」（补 [回归测试](../tests/test_market_collection_ui.mjs)）。
- **验证**。调测机全量 CI（迁移 OK、Python 1548 通过跳过 11、ETF 验收 OK）；修复后复核 web 仓库口径 133 通过、采集 Python 14 通过、本地 Node 全量 155 通过。浏览器按 12 项矩阵验收（headless Chrome 1280/900/375 + 交互）：四卡 4/2/1 列、结论 14 字 ≤30、明细 6 列、无横滚；基准帧 `report:110:3` 漏斗 43→43→37→11、29 条待核（26 股 + 3 ETF）全显示、母基 560700.SH/563900.SH 如实呈现；000026.SZ 详情四时钟三段和 = 总耗时、`EVIDENCE_INCOMPLETE`/`PARTIAL`、日级 COMPLETE/盘中 UNOBSERVED/门禁 PASS；卡片/漏斗联动、仅看异常 29↔46、搜索、分页 29→2 页、空日期空态不回落、ETF legacy 补采/导出/维护/映射 intact；409 `SNAPSHOT_CHANGED` 提示刷新（客户端注入 + API 双证）；CSV 29 行与筛选一致；交互前后 `collection_requests`=3/`stk_dual_frames`=1 零写入。证据存 `mc-acceptance/`（11 截图 + layout/interact JSON + CSV）。
- **入口文档**。[数据更新与采集](data-updates.md)、[个股双账户 · 帧诊断](stock-dual-paper.md)、[架构](strategy-and-architecture.md)。
- **待办**。生产发布另行审批；3 只新 ETF（512070/560700/563900.SH）缺 `etf_basic` 目录为生产真实缺口（daily_ref 43/46）；第二期物理审计（覆盖 Tushare 日级、5s 实时流与内部重试）通过后再启用全局接口预算进度条。

## 2026-12-30 · 个股穿透验证工作台 v2.1（调测阶段）

- 在 `e982cff` 上实现 [个股工作台](stock-dual-paper.md#工作台-v21)。从多接口分别查询改为 [board 单事务聚合](../modules/stock_penetration/board_view.py)，增加跨期周期核账、机会分组、图表和版本校验导出。[模拟引擎](../modules/stock_penetration/dual_account.py) 和 [帧存储](../modules/stock_penetration/dual_service.py) 增补入场及母基说明。保持 v1.4、dual-v1.1 版本、交易门槛、撮合、费用、持仓及退出规则。复核月度账本和规则追踪，旧字段与算法沿用。
- 真实抽样取 forward-20261227 观察实验，2026-12-28 至 12-30 共 64 帧、11 份关联报告，2 帧有首选。库内另有 94 份回放和共 16 份前向报告，行情观测 2,188 条。观察期无双户账本、在途或收盘日结。历史采集记录报价 40 次、五档 19 次、证券规则 11 次，7 帧有窗口关闭或供应商异常。
- 隔离重放按已存决策时钟、报告、五档队列与可见行情，启用测试 paper。报告 `octop-6f78ca06da2f72446cb26a226d82` 的 `report:101:2` 提交，`report:101:3` 于 12-28 10:41:18.696468 两户各买入 600392.SH 200 股，价 16.30 元，费 2.45 元，母基 516150.SH 观测 10:41:13 价格 1.38 元。两户分别现金 46,737.55、冻结 0、末次可见估值 49,997.55 元。旧新 64 帧排除增量说明字段后逐帧一致。没有连续有效日结，后续过期估值断线。实际四轨样本按入场记录展示个股往返 15bp、ETF 往返 4bp，双户单边 7.5bp。
- [账本](../tests/test_stock_penetration_board.py)、[模拟](../tests/test_stock_penetration_dual.py)、[前端](../tests/test_stock_penetration_ui.mjs) 覆盖日期与账户切换、回放、事件归并、母基缺口、下载权限及 409 和低磁盘。隔离库中浏览器查询下载、两户各两份 XLSX 读取及 CSV 核对通过。400 天查询含 2,730 条回放候选，三并发九轮读写文件，供应商请求和持久记录计数保持不变。真实盘中 paper 连续日结、实际冲突率及并发调度故障恢复仍待观察。无生产发布。

## 2026-12-30 · 交易规则分类卡总账口径对齐与单规则席位封顶（`v8` / `v4`）

已完成本地与调测服务器全量验收，按盘中研判空窗发布上线。

1. **ETF 规则追踪（`restriction-impact-v8`）**：将单日当档席位上限从 `PRIORITY_DEMOTION_UNFILLED` 推广至所有 `ENTRY_BLOCK` 规则（排除 `SAME_DAY_BOUGHT` / `UNFILLABLE` 及已单独处理的 `LIMIT_*`），分类汇总 `categories` 的 `ENTRY_BLOCK` 同样按 `(trade_date, etf)` 去重并按当档席位封顶。
2. **个股规则追踪（`stk-pen-rule-tracking-v4`）**：所有 `ENTRY_BLOCK` 单规则及分类内 `ENTRY_BLOCK` 按当档席位上限封顶，跨规则总账新增虚拟席位封顶 `5` 席；`categories` 补充 `attributed_avoided_risk_cny`、`attributed_missed_profit_cny`、`attributed_net_impact_cny`。
3. **前端展示（`web/app.js`、`web/stock-penetration.js`、`web/rule-configuration.js`）**：五张风控分类卡片顶部主数字与副行改为跨类去重计入总账的归属金额及双边拆分，单类独立额下沉为带双边拆分的辅助说明；卡片内每条已触发规则摘要及「规则与参数」跳转提示均同步展示双边规避/丢失金额（未定门限实股规则展示 `T+1 避跌 / 踏空` 笔数）。

入口文档：[ETF 交易规则追踪](candidate-validation.md)、[个股门限与追踪](stock-exit-thresholds.md)。

## 2026-12-29 · 交易规则追踪与策略回测防失真修复（双侧展示规避风险与丢失利润）

完成本地修复，待发布。针对全系统核查发现的回测失真与净额掩盖踏空问题，同步升级评估口径并严守 `account_v22.py` 判定顺序与状态摘要不变：

1. **ETF 规则追踪（`restriction-impact-v7`）**：`PRIORITY_DEMOTION_UNFILLED` 剔除同板块次选与在持/板块占用并按当档席位上限封顶；在途 `ADD` 单纳入资金预占；`EXIT_HOLD` 按 `(cycle_id, hold_batch)` 跨日去重并对未平仓部分减仓按最新采样价加权；跨规则 `global_primary` 同日同 ETF 优先保留已定价实质风控（避免 `0 元` 或结构去重遮蔽 `STOP_COOLDOWN_TODAY`、`PRICE_DEVIATION_CANCEL`），并按 5 席位封顶单日新增虚拟仓位；全部规则/分类/机制/总账新增 `avoided_risk_cny` 与 `missed_profit_cny`。
2. **ETF 新旧规则对照（`candidate_outcomes.py`）**：新增 `leader_queued` 与 `daily[*].leader_mean`（每板块 1 只代表 ETF），前端曲线支持切换「每板块首选」。
3. **ETF 策略重放（`policy_events.py`、`policy_simulations.py`）**：`snapshot` 扩展保留当日报告候选 ETF 行情（不影响 `state_digest`）；`BOOK_COVERAGE` 仅对候选相对基线分叉新增且应成交的委托告警；对旧日志缺失的候选行情只读回填 `v22_quotes` / `supplier_etf_quote_observations`。
4. **离线月报（`tools/monthly_book.py`）**：`guard_review()` 增加撤单与 `audit` 去重并兼容 `ADD` 撤单；`threshold_sim()` 统一复用 `restriction_impacts._holding_day_schedule` 与 `_entry_outcome`；「规则贡献」表新增「规避风险元」「丢失利润元」两列。
5. **个股规则追踪（`stk-pen-rule-tracking-v3`）**：`STK_SIGNAL_PHASE_OR_REUSE` 转为诊断单列，母基规则按当档席位封顶；修复 3 处 `if ver:` 假值判断及 `REPLAY` 母 ETF 轨被清空的问题；支持在有已应用个股门限版本且分钟线/涨跌停齐全时对被拦截个股做只读因果测算（严禁使用 ETF 门限）；全面输出双侧金额与 `t1_avoided_count` / `t1_missed_count`。
6. **工作台展示（`web/app.js`、`web/stock-penetration.js`、`web/strategy-policy.js`）**：同步展示规避风险（`+元`）、丢失利润（`-元`）与净贡献，核心表格保持 `≤ 7` 列。

入口文档：[ETF 交易规则追踪](candidate-validation.md)、[策略配置与追踪](strategy-policy.md)、[个股门限与追踪](stock-exit-thresholds.md)。

## 2026-12-29 · 交易规则配置的选项分组与草稿范围

本地完成，待发布。[策略编辑器](../web/strategy-policy.js) 将行情档位和交易轮次分组，按档位展示严格降级检查的草稿范围。尾盘修复、两批建仓、模块开关与确认框使用左侧勾选。追高和仓位表按熊市、震荡、牛市排列。[规则详情](../web/rule-configuration.js) 刷新页头状态，统一模拟模板版本格式。嵌入式门限表单的标题、操作和状态按可用宽度换行。沿用现有 API、交易逻辑、参数及生效流程。

验证使用执行端只读配置副本，浏览器覆盖 375、390、1280、1366、1440 像素宽度。窄栏下按档位或板别分组，ETF 的 48 个门限输入框与个股的 54 个输入框均已核对。前端 `node --test tests/*_ui.mjs` 通过 141 项，隔离环境中规则映射 `python -B -m unittest discover -s tests -p test_rule_configuration.py` 通过 2 项。未向执行端提交配置。

## 2026-12-29 · 规则追踪直达交易配置（rule-configuration-1）

开发及隔离调测完成，待发布。以往研究侧按触发条件展示结果，管理侧按参数组编辑，档位和执行时点容易混淆。现在 [规则目录](../modules/strategy_hermes/rule_configuration.py) 复用 ETF 25 项与个股 18 项追踪定义，另含 14 个策略、门限与模块入口。[配置页面](../web/rule-configuration.js) 按编号定位，显示追踪区间、次数和贡献，返回时定位原行。单项编辑仅覆盖所选指标，其余沿用已有预约或当前值。固定指标、历史诊断和本机控制说明来源。策略公式、默认值、订单、持仓和历史计算方式均沿用原版本。Web、API 与离线月报同步更新，无新增迁移。

调测使用 12 月 28 日报告所在的 v225 隔离副本，补齐 0035、模块初始值并隔离缺少 snapshot_at 的 QMT 测试记录。11 月 29 日至 12 月 29 日接口返回 ETF 292 条、个股 718 条事件。浏览器验证 ETF 震荡档日高上限 2% 改为 2.3% 的预览、预约及撤销，个股主板震荡档硬止损 4% 改为 4.1% 的预览，以及流动性规则返回定位。12 月对账样本 989 条规则主项全部匹配 57 项配置索引。Node 前端 131 项、Python 相关 96 项、离线冒烟与 Nginx 配置检查通过。未在执行服应用参数。参见[策略配置](strategy-policy.md)、[研究验证](candidate-validation.md)、[架构](strategy-and-architecture.md)和[月报](monthly-review.md)。

## 2026-12-29 · 评审原稿归档

提交 `3a4a4a0` 保留了两份评审原稿。以下链接固定到该提交，便于按原行号复核。

- [ETF 穿透个股与 T+1 选股验证](https://github.com/NAXI947/stock_rebuild/blob/3a4a4a0058fc9c3811dbcbb5e4a3306e0f8ffbbf/docs/plans/stock-penetration-v1.md)（2026-12-22，文件名为 `stock-penetration-v1.md`，正文标注评审稿 v1.2）
- [策略与模块开关整合方案 v1.1](https://github.com/NAXI947/stock_rebuild/blob/3a4a4a0058fc9c3811dbcbb5e4a3306e0f8ffbbf/docs/plans/strategy-switch-consolidation-v1.1.md)（2026-12-28，后续修订见 [v1.2](plans/strategy-switch-consolidation-v1.2.md)）

## 2026-12-28 · 策略与模块开关整合 v1.2

迁移 `0035` 新增模块配置、执行回执与新闻轮次快照。Worker 通过 `ManagedLaneSupervisor` 管理即时切换与排空，盘前按个股门限、穿透、双账户、新闻、ETF 的顺序处理。ETF 的 `etf-policy-2` 支持 v226 分批、顺位和隔夜复核参数，保留历史校验与回放。月报按事件时刻匹配策略版本。两类编辑页集中在管理区，运行总览展示实际状态，实盘控制仍由原控制台负责。参见[策略配置](strategy-policy.md)、[架构](strategy-and-architecture.md)、[月报](monthly-review.md)和[部署](../deploy/README.md)。

调测服迁移与 ETF 验收通过，Python 1517 项中跳过 11 项，其余通过。调测服前端 102 项、本地 Node 124 项通过。用执行服账户与已发布报告在隔离空间验过预约、盘前切换与重复应用。另用 12 月 28 日 5 轮报告、1624 条报价和构造的盘前、收盘事件在空仓账户重放 1631 条，基线一致，保留 MISSING_FACTS、NO_ORDER_QUOTES 两类缺口。12 月 29 日的正式事件日志待交易日写入后核对，历史数据缺口按 PARTIAL 列出。

## 2026-12-28 · ETF 实盘策略 v1.4（`v226-20261229`，基于 `feature/strategy-policy-v11` `0f2c631`）

在调测分支 `feature/strategy-policy-v11`（`0f2c631`，迁移 `0034`）之上统一开发，避免与策略配置/规则追踪分支分叉冲突：
1. **修订与参数（`ratchet_v22.py`）**：新增 `V226_PREFIX` / `v226-YYYYMMDD`，将 `is_v221..is_v225` 扩展包含 `V226_PREFIX`；新增 `CHASE_GUARD_V226_DEFAULTS`（弱势档 `1.8% / 2.0%`）、`PRIORITY_GUARD_V226_DEFAULTS`、`STAGED_ENTRY_V226_DEFAULTS`、`STOP_RECOVERY_V226_DEFAULTS` 及 `dip_threshold`、`reaverage_position`、`locked_overnight_stop` 纯函数。
2. **模拟账户与重放（`account_v22.py`、`simulator.py`、`v22_inputs.py`、`v22_replay.py`）**：顺位硬拦截（全局拦 `PRIORITY_NOT_GIVEN` / `RATIONALE_CONTRADICTION` / `CARRIER_DIVERGENT`；`BEAR_DEFENSE` 与 `09:35` 全拦降级与回退）；`09:35` 买单延迟至 `09:41:15` 成交（保留 `09:30–09:40` 红灯盲区）；`BEAR_DEFENSE` `50%+50%` 两批建仓（路径①低位企稳豁免普通红灯、极端恐慌拦截；路径② `NORMAL` 确认加仓；累计手续费避免重复 5 元最低收费；加仓摊薄后现价高于新止损线撤销 T+0 `WAIT_T1` 硬止损）；`cutoff()` `14:55` 收盘解锁 T+0 硬止损并释放未用 `add_budget`；账户级 `v226` 隔夜复核接管存量 `v225` 持仓（含 `515700.SH`），延迟至 `09:45:00` 复核并安全上移锁死地板。
3. **协同改造**：`v22_monitor.py`（盘口包含 `ADD`）、`strategy_policy.py`（默认 `v226` 禁追高、`fixed` 只读透出 `v226` 规则表、预占计入 `add_budget`）、`policy_simulations.py`（`mark` 计入 `add_budget`）、`v22_views.py` / `v22_execution_notices.py` / `notifications.py`（批次字段与通知文案）、`qmt_bridge/live_follow.py`（`add_done` 迁移与 `attempt=1` 加仓单，复用 `qmt_bridge_v2` `OPEN_BUY`，零 Windows/QMT 端改动）、`restriction_impacts.py` / `rule_dimensions.py` / `tools/monthly_book.py`（新增 4 项 `v226` 规则归因、子原因与月报拦截原因）。
4. **文档同步**：更新 [现行策略与架构](strategy-and-architecture.md)、[模拟账户](hermes-simulation-v2_2.md)、[ETF交易规则追踪](candidate-validation.md)、[QMT 实盘链路](qmt-live-shm.md) 和 [策略配置](strategy-policy.md)。

## 2026-12-28 · v1.1 二审调测与跨月核对

四路相同冷查询原先在快照计算层拒绝两路。现在由 market_stream 与 tracking_broadcast 鉴权后共享在途请求，其他连接释放同步请求线程。沿用既有行情广播和 Outbox，无新增跨客户端历史缓存。ETF 与个股分别三轮四路，均 12/12 成功。400 天 2680 项密集触发和行情、五轮、手动回测、Redis 失败恢复并发时，四路仅执行一次读取与计算，最大 12.288 秒，响应摘要一致。

restriction_impacts 评估升级至 restriction-impact-v6，按历史还原此前影子仓位。修正从 12 月 1 日起查时三条容量主项发生变化的问题。12 月完整月报 989 条和跨月对应记录逐项一致。rule_dimensions、规则页和导出同步列出待评估原因。42 个周期视图在隔离 dry_run 中验证一致。部分历史委托缺少可用盘口，按 PARTIAL 保留。未调整实盘委托路径。详见[架构](strategy-and-architecture.md)、[追踪](candidate-validation.md)、[口径](strategy-policy.md)、[月报](monthly-review.md)与[部署](../deploy/README.md)。

## 2026-12-28 · ETF 策略配置及交易规则追踪 v1.1（调测分支）

原先两类追踪各自计算，政策主要随修订切换，事件回执仅有摘要。现新增 [策略配置与规则追踪](strategy-policy.md)，按决策日档位、子原因、时间和纪元对账。工作台可预览、预约和撤销，v225 在盘前事务应用，保留版本 0。迁移 0034 支持独立影子、账户事件日志及异步作业。新策略投影保留原始观测，组合计算由 worker 监督子进程。详见[架构](strategy-and-architecture.md)、[模拟账户](hermes-simulation-v2_2.md)、[候选追踪](candidate-validation.md)、[月报](monthly-review.md)和[部署](../deploy/README.md)。

同一冻结快照下 ETF 292、个股 718 条原事件字段与 main 一致，API、CSV 与月表新增工作表金额相符。五轮真实报告旧投影摘要匹配，11 个候选三项事实覆盖完整。迁移、Python 回归、ETF 验收、Node 前端、离线镜像与 Nginx 验证通过。400 天 2680 条合成触发的同步读取复测首轮 13.034 秒，随后 5 次最大 0.725 秒。三阶段可分开启用，生产默认关闭新预约和试算。12 月 25 日五轮报告与 3448 条已存报价组成的调测片段仍缺盘口与部分候选报价。新增挂单无后续报价的缺口检查，组合覆盖不完整时隐藏差额。待补旧事件正文、完整候选盘口与历史影子成交收益对账。未在执行机启用策略或更新运行镜像。

## 2026-12-27 · 个股双账户动态重排（工作区版本，默认关闭）

[dual-v1.1](stock-dual-paper.md) 在原穿透消费者内合并 MAIN、R2 和双榜需求，新增共享行情复用、双户独立账本、模拟订单、日结和逐帧证据。两张个股页面和离线月度对账同步支持。原 v1.4 样本及 ETF 和 QMT 持仓不迁入。发布前迁移 0033，配置见 [自动化](../deploy/AUTOMATION.md)。先观察采集，再按实验启用模拟，回退时先 drain 收尾。

## 2026-12-26 · 个股交易规则追踪读取优化

原先每次读取和导出都重新计算全部样本。[个股规则追踪](../modules/stock_penetration/rule_tracking.py) 现在按快照复用计算结果，并在每次模拟内复用相同决策时点的门限、修订和波动率。[持仓日程](../modules/strategy_hermes/restriction_impacts.py) 保留逐日记录和版本重置标记，跳过同一市场状态、同一参数版本的重复收紧。交易规则、订单、持仓与数据库结构均未变更。回退使用原镜像，无需清理持久数据。详见[架构](strategy-and-architecture.md)和[刷新方式](candidate-validation.md#个股交易规则追踪的刷新方式)。

发布前以北京时间 2026-12-26 13:54 为固定读取时点，默认区间 11 月 26 日至 12 月 26 日、同区间 FORWARD 及 12 月 18 日至 25 日 REPLAY 的页面与导出结果均与原实现一致。默认区间连续三次读取只执行一次模拟。调测环境已覆盖记录更正、门限切换、并发请求和失败重试。

## 2026-12-25 · 工作台侧边栏三类归类、更名、「个股交易规则追踪」及近 30 日历史回放自动补齐

- **阶段**。完成工作台导航归类与更名、新增「个股交易规则追踪」页与只读 API、历史报告自动 `REPLAY` 补齐，以及 `CLAUDE.md` 规则同步。无数据库迁移，原 ETF 模拟/实盘策略（`v225-20261225`）不变。
- **变更**：
  1. **侧边栏归类与更名（`web/index.html`、`web/template-layout.css`、`web/app.js`、`web/exit-thresholds.js`）**：研究导航分为「市场与板块」（大盘全景、板块与 ETF）、「基础信息」（轮动与机会、热门板块、LEFT / RIGHT）、「大盘-板块-ETF穿透-个股穿透」（ETF交易规则追踪、ETF穿透实盘记账、个股穿透验证、个股交易规则追踪）三类；「研判对比」更名为「ETF交易规则追踪」、「实盘记账」更名为「ETF穿透实盘记账」。
  2. **个股交易规则追踪（`modules/stock_penetration/rule_tracking.py`、`workspace_web.py`、`web/stock-penetration.js`、`web/stock-penetration.css`）**：新增 `GET /api/v2/workspace/stock-penetration/rule-tracking` 与 `/rule-tracking/export`（严格只读、零外部请求）。参照 `ETF交易规则追踪` 口径，因果复用 `exit_parameter_sets` / `v22_accounts` 三档止盈止损门限（双边 30bp、主板/创业板/科创板交易单位），对比四轨（`ETF`/`TOP_WEIGHT`/`PURE`/`FUSED`）累计收益与涨幅分桶，并按五大类 18 项规则归因正负影响（`rule_impact_cny > 0` 为避险/保利），支持分类/规则筛选、事件下钻和 UTF-8 BOM CSV 导出。
  3. **近 30 日历史 `REPLAY` 自动补齐（`universe.py`、`sources.py`、`penetration_collect.py`、`consumer.py`）**：`load_status_as_of` 允许日级 `tushare:stock_st`/`tushare:suspend_d` 按交易日生效（盘中 `intraday:*` 维持严格 `available_at <= as_of`）；`SharedPenetrationCollector` 按日期集合缓存并重试日级状态采集；`consumer.run_p3` 在 `STK_PEN_FIXED=true` 时每周期最多自动锁定 15 份近 30 日未处理历史报告（`mode='REPLAY'`）并衔接 `backfill_fixed_outcomes`。
  4. **开发规范（`CLAUDE.md`）**：补充规则变更须以止盈止损门限为底座同步更新对应交易规则追踪与离线 EXCEL 对账本的约束，明确两者分工（离线 EXCEL 判牛/熊/震荡止盈止损门限合理性，交易规则追踪判单条规则合理性）。
- **验证与说明**：见 `tests/test_stock_penetration_rule_tracking.py`、`tests/test_stock_penetration_ui.mjs`；说明文档同步更新 [CLAUDE.md](../CLAUDE.md)、[现行策略与系统架构](strategy-and-architecture.md)、[ETF交易规则追踪](candidate-validation.md)。

## 2026-12-25 · 独立研究模块：ETF 穿透个股与 T+1 选股验证系统（`v1.4` 冻结版，迁移 `0031.sql`）

- **阶段**。完成 `0031.sql` 迁移（18 张 `stk_pen_*` 表及复合外键/CHECK 约束）、独立研究包 `modules/stock_penetration/`（P1、P2、P3-A、P3-B 全部引擎）、公共五档与状态源采集适配器 `stage2/penetration_collect.py`、Outbox 投递、只读 API 与工作台「个股穿透验证」页、以及 A01–A21 验收测试。四项阶段开关默认全部 `false`；原 ETF 策略（`v225-20261225`）、模拟账户、实盘跟单与 QMT 桥接不变。
- **关键冻结规则**：
  - P0-1：T−1 RIGHT 先验截止写死 T 日 `09:25:00+08`（含整秒），确定性 `snapshot_version`。
  - P0-2 / P0-3 / P1-8（P3-B）：正数幅度参数校验，同柱冲突先判止损并标 `AMBIGUOUS_INTRABAR`，跌停受阻记 `EXIT_PENDING_LIMIT_DOWN` 并在 T+3 截断 `CENSORED_T3`。
  - P0-4：同一报告同一 ETF 仅一份主榜 `run`，保留全部板块 `signals` 与 `memberships` 标签。
  - P0-5：选股股基均取冻结上下文（年龄 `<=120s`、股基差 `<=60s`），锁榜后五档仅用于入场判定。
  - P1-6：五轮统一精简放量秩公式 `P(累计额/ADV5)`，主板 `(5.5%,7%]` 软扣 15 分、`>7%` 剔除。
  - P1-7：个股五类明确市场拒绝（含 `LIMIT_POLICY`）允许 PURE/FUSED 各触发一次独立 R2（`window_id` 含 `run_id+track+trigger_seq`），母 ETF `LIMIT_POLICY` 与数据故障不触发。
- **状态源放行门与自动采集**：执行服 Tushare Pro `stock_st`（2026-12-25 返回 196 条）、`suspend_d`（12 条）与 `stk_limit`（5,662 条）已开通可用。鉴于常规 A 股 ETF 前 15 权重成分股（`ADV5 >= 3,000 万`、排除 ST/退市及新股）在连续竞价期间触发盘中临时停牌概率极低，按用户确认忽略盘中临停覆盖门禁：`gate_passed` 仅要求日级 `tushare:stock_st` 与 `tushare:suspend_d` `COMPLETE` 覆盖（显式写入的 `INTRADAY_HALT`/`RESUME`/`CONFLICT` 事件仍照常生效）。`SharedPenetrationCollector` 补齐每日 `stock_st`/`suspend_d` 自动采集、`MAIN`/`R2`/`KLINE_T1` 限频与重试退避、`KLINE_1M` 按 15 只分片请求，`docker-compose.automation.yml` 同步将四个 `STK_PEN_*` 开关传入 `stock-backend` 与 `stock-worker`。
- **实测修复**：`outcomes.py` 新增 `_daily_json()` 序列化 `Decimal` 避免日线回填 `TypeError`；`market_bootstrap.normalize_tickflow_depth_five` 兼容 TickFlow 封板/收盘后非零价零挂单量档位。
- **发布范围**：2026-12-25 收盘后合入 `main` 并经 GitHub Actions 构建固定摘要镜像，按 `deploy/release.sh` 推送执行服务器 `36.134.112.19` 启用全部四阶段开关。
- **代码入口**：`modules/strategy_hermes/stage2/migrations/0031.sql`、`modules/stock_penetration/{__init__,sources,universe,scoring,entry,sampling,notices,outcomes,exit_replay,metrics,queries,consumer}.py`、`modules/strategy_hermes/stage2/{market_bootstrap,penetration_collect,redis_executor}.py`、`modules/strategy_hermes/{runtime,workspace_web}.py`、`web/{stock-penetration.js,stock-penetration.css,index.html,app.js,nginx.conf}`、`deploy/{docker-compose.prod.yml,docker-compose.automation.yml,release.sh,test-rig/ci.sh}`、`Dockerfile`、`web/Dockerfile`、`.github/workflows/verify-build.yml`、`tests/test_stock_penetration_{sources,scoring,store,sampling,outcomes,exit}.py`、`tests/test_stock_penetration_ui.mjs`。
- **说明文档**：[现行策略与系统架构](strategy-and-architecture.md)、[数据更新与补采](data-updates.md)、[自动化设置](../deploy/AUTOMATION.md)。

## 2026-12-24 · 实盘 v1.3：`v225` 全五轮红灯统一禁买、立即对齐实盘容量、退出 Web 模拟舱与回测工作台、实盘闭合胜率与因果风控评估

- **阶段**。2026-12-24 收盘后完成调测全量门禁验证并推送 `main` 发布至执行服务器 `36.134.112.19`，生产 `MODEL_STRATEGY_REVISION_CONFIG` 切至 `v225-20261225`（worker 待切换启动，下一交易日 `09:00` 盘前生效）。无数据库迁移。
- **起因**。`12-24 14:30` 弱势防御档 2 个名额被历史尾盘红灯未跟周期（`510880.SH`，`sys_risk_at_open=true`）和实盘持仓（`515230.SH`）占满，导致实盘理论有空位却被 `SKIP_ACCOUNT_LIMIT` 拦下；同时 Web 端仍展示「回测工作台」与模拟舱，且风控收益需要严格因果同步「止盈止损门限」并标注实盘接入状态。
- **变更**：
  1. **`v225-*` 统一红灯禁买与立即释放容量（`ratchet_v22.py`、`account_v22.py`）**：新增 `V225_PREFIX`、`SYS_RISK_V225_DEFAULTS`（全五轮 `blocked_slots`、`late_slots=[]`）、`is_v225` 并强制校验 `late_slots == []`；`buy_quote()` 增加成交前红灯撤单（`SKIP_INTRADAY_SYS_RISK`）；`allocate()` 在 `v225-*` 下排除 `sys_risk_at_open=true` 历史未跟仓位对名额、资金占比和板块的占用（`SKIP_ACTIVE` 仍防同代码重复开仓）。
  2. **退出 Web 模拟舱并删除「回测工作台」（`web/index.html`、`web/app.js`、`web/style.css`、`web/etf-mapping.js`、`web/exit-thresholds.js`）**：删除左侧「回测工作台」导航及 `renderBacktests` / `renderAutomaticBacktests` / 手动组合编辑 / `tradingChainCard` / `jumpToBacktestEtf` 等前端代码（共移除 `app.js` 中 1,296 行）；清理「轮动与机会」「报告详情」「实盘记账」「ETF 映射」「止盈止损门限」中的模拟舱文案与「回测周期」按钮。后端 `manual_api.py` / `workspace_archive.py` 路由保留供现有测试与内部跟单协议兼容；替代方案为「研判对比」与「实盘记账」。
  3. **实盘记账新增「闭合胜率与盈亏比」（`actual_trades.py`、`qmt_position_sync.py`、`web/app.js`）**：按实盘 FIFO 完整闭合周期（0→持仓→0 且买卖成本与费用完备）净收益计算 `closed_performance`（`all` 与 `recent_20d`），页面顶部展示第 5 张 KPI 卡片与计算口径说明。
  4. **研判对比旧规则对齐实盘（`candidate_outcomes.py`、`web/app.js`）**：`account_status` 叠加 `qmt_live_snapshots` 与 `actual_trades`，将 `sys_risk_at_open=true` 标为 `SKIP_INTRADAY_SYS_RISK`、未跟单标为 `LIVE_NOT_FOLLOWED`，仅实盘成交记 `FILLED`；查询汇总与导出实时叠加最新状态。
  5. **风控收益因果同步与实盘接入标记（`restriction_impacts.py`、`web/app.js`）**：评估版本升至 `restriction-impact-v5`。`_parameters_at`、`_revision_at` 与 `_holding_day_schedule` 严格按事件时刻及各持仓日 09:00 盘前已生效版本、入场前 20 日 ATR 与前收盘档位逐日调用 `ratchet_v22.reprice` / `apply_parameters` 并支持实测 ATR 强势豁免（零未来函数）；容量影子槽位池排除 `sys_risk_at_open=true` 旧仓位；各规则与五大「各风控机制独立收益」卡片按当前修订动态标记「实盘已接入」与「尚未接入」（如 `v225` 下 `RED_LATE_LIVE_SKIP`、`PRIORITY_DEMOTION_UNFILLED` 为尚未接入）。
- **测试与文档**：新增 `tests/test_v225_unified_red.py`；更新 `tests/test_qmt_position_sync.py`、`tests/test_candidate_outcomes.py`、`tests/test_restriction_impacts.py`、`tests/test_backtest_trades_ui.mjs`、`tests/test_data_coverage_ui.mjs`、`tests/test_left_right_ui.mjs`（删除 3 项已弃用回测工作台/交易链前端测试）；同步更新 `CLAUDE.md`、[现行策略与系统架构](strategy-and-architecture.md)、[研判对比](candidate-validation.md)、[v2.2 模拟账户](hermes-simulation-v2_2.md)、[QMT 实盘链路](qmt-live-shm.md)。
- **验证**：调测服务器 `106.53.186.201` 执行 `SRC=/opt/workspace/stock-v4-fix-20261224 /opt/workspace/ci-rig/ci.sh fix-v225-20261224`：`test_migration_upgrade.py` `OK`、`unittest discover -s tests -q` `Ran 1422 tests in 382.967s / OK (skipped=11)`、`tools.etf_v32_acceptance` `OK`、前端 Node 22 `node --check` 零错误且 `node --test` `pass 48 / fail 0`（本机 Node `node --test tests/*.mjs` 同样 `pass 48 / fail 0`）。

## 2026-12-24 · 统一线上工作台与离线月报的三档止盈止损门限计算底座（系统架构）

- **阶段**。已完成代码修改、本机/调测机测试与离线月报独立容器（`stock-v4-monthly-review`）重导；因当前处于盘中交易时段，未重启 `stock-v4-backend` / `stock-v4-worker` / `stock-v4-web`，待盘后按标准 `deploy/release.sh` 流程切换镜像。无数据库迁移，线上/模拟交易执行引擎逻辑未改动。
- **起因**。线上工作台「交易限制规则影响」此前写死固定常数（`+2.2% / −2.0% / 3日`）评估反事实收益，未读取工作台已生效的三档门限表（`exit_parameter_sets`）与标的 `ATR20`；离线 Excel 缺少每笔交易的门限底座列与同口径门限模拟列。
- **变更**。
  - **线上 WEB（`modules/strategy_hermes/restriction_impacts.py`、`web/app.js`）**：评估版本升级为 `v22-regime-thresholds-net`。从 `exit_parameter_sets` 读取事件当时生效的三档门限版本，结合大盘档位、标的 `ATR20`（候选自带或本地已加载日线回算，缺失按策略修订备用值/档位下限）与涨跌幅限制调用 `ratchet_v22.levels` 算出当笔 `stop / arm / target / drawdown / high / stagnant_days / stagnant_return / max_days`，在 T+1 起的最大持有期内模拟（新增 `BREAKEVEN`、`STAGNANT` 触线标签）。接口顶层返回 `thresholds`（当前版本、区间涉及版本及三档参数表），逐笔返回 `parameters_version`、`atr20`、`atr_source`、`effective_atr`、`threshold_lines`。工作台顶部新增「当前交易底座 · 三档止盈止损门限」面板，明细与 CSV 同步展示当笔门限。
  - **离线 EXCEL（`tools/monthly_book.py`）**：`关闭周期` 表末追加 8 列冻结门限底座（共 50 列）；`入场门禁拦截明细` 保留原始 `T+1 / T+3 涨跌幅` 供调参，表末追加 9 列当档门限与同口径模拟收益率/触线结果（共 30 列）。纯本地只读，严禁调用 Tushare 补齐。
  - **研判对比页去重与分机制收益**：移除底部重复的「红灯期间入场：模拟买了、实盘没跟的周期」独立卡片（`web/app.js` 的 `redLightSkipsCard` 与前端 `/red-light-skips` 请求）；保留后端 `red_light_skips.py` 与只读接口供内部折算及诊断，并在 `restriction_impacts.py` 的 `LIVE_SKIP`（`RED_LATE_LIVE_SKIP`）事件详情中补全模拟份额/盈亏及当日实盘本金折算系数与份额。`restriction-impacts` 接口新增五大风控机制独立净收益（`categories`）与四大作用环节净收益（`mechanisms`、`totals.early_exit_net_impact_cny` / `exit_hold_net_impact_cny`），工作台增加 5 张可点击筛选的风控机制收益卡片并午休窗口部署上线。
- **入口**。`modules/strategy_hermes/restriction_impacts.py`、`web/app.js`、`tools/monthly_book.py`、`tests/test_restriction_impacts.py`、`tests/test_monthly_book.py`、`tests/test_backtest_trades_ui.mjs`。
- **说明文档**。[研判对比](candidate-validation.md#统一评估公式与去重口径)、[月度复盘](monthly-review.md)。

## 2026-12-24 · 移除研判 IOPV 缺失告警并修复模拟账户转弱确认发布期时序竞态

- **起因与线上依据（执行服务器只读核对）**：(1) TickFlow 实时行情不含 IOPV 且 `ENABLE_FINDESK_IOPV=false`，`OctopAnalyst.prepare()` 每轮向全部板块注入 `IOPV_MISSING`，经 `octop_decision.render()` 写入 `report.warnings`，12-24 五轮报告 `raw.warnings` 均含该项、全部板块 `evidence_status=PARTIAL`，QQ 头部标「数据不全」。(2) `native_rounds.py` 领取已提交研判时生成 `report.at`（14:05 轮 `octop-3c2d231213b2eb27aa004e29074d` 为 14:09:11，10:35 轮 `octop-dc338c6617144406b0f5e026ad06` 为 10:42:14），穿透校验后约 14:10:43 才持锁更新 `v22_accounts`；期间 5 秒行情帧已把持仓 `510880.SH` 的 `observed_at`、`quote_polled_at` 推进到报告时刻之后，`account_v22` 仍以 `report.at` 校验，误记 `SKIP_WEAK_QUOTE_UNAVAILABLE`（`OBSERVED_TIME`），该轮转弱未被确认。
- **变更**：(1) 移除 `IOPV_MISSING` 的注入，`render()` 汇总告警时忽略该标记，历史冻结输入的哈希与回放不变。(2) `account_v22._report_quote_clock(state, at)`：同日 `state.last_event_at` 晚于 `report.at` 时以前者作行情时效基准，用于 `weak_v221` 与 v222 尾盘修复 `late_repair_confirmed`。只读账户已持久的事件时钟，不读监控线程内存态，事件流回放结果一致；基准不晚于报告时与旧行为相同，跨日、未来、不可交易及超过 120 交易秒的轮询仍被拒绝。
- **影响范围**：研判报告不再因 IOPV 标 `PARTIAL`（仍因 `UNKNOWN` 板块、个股报价缺失等标 `PARTIAL`）；模拟账户转弱确认与尾盘修复在发布准备期内有同日行情入账时按账户时钟判定。已有订单、持仓、历史回放保持原样。无数据库迁移，回退上一镜像即恢复旧行为。
- **入口与文档**：`modules/strategy_hermes/stage2/octop_analyst.py`、`modules/strategy_hermes/stage2/octop_decision.py`、`modules/strategy_hermes/account_v22.py`；测试 `tests/test_research_facts.py`、`tests/test_engine_v22.py`、`tests/test_v222_weak_policy.py`；说明 [CLAUDE.md](../CLAUDE.md)、[现行策略与系统架构](strategy-and-architecture.md)（6.8、供应商行）。
- **验证**：调测服务器 `106.53.186.201` 隔离检出 `/opt/workspace/stock-v4-fix-20261224`（基线 `530b83b`）：真实 `2026-12-24 14:05` `510880.SH` 时序回放（`snapshot` `14:10:40.429082+08:00` 先于 `report.at` `14:09:11.111829+08:00` 入账）产出 `weak_days=["2026-12-24"]`、`AI_FIRST_WEAK_REDUCE`（`REDUCE` 1400 份）、无 `OBSERVED_TIME` / `SKIP_WEAK_QUOTE_UNAVAILABLE`；仅含 `IOPV_MISSING` 的报告渲染为 `status=READY`、`evidence_status=VERIFIED`、QQ 时钟 `报告 14:09:11 · 行情 14:05:13`（无「数据不全」）。`SRC=/opt/workspace/stock-v4-fix-20261224 /opt/workspace/ci-rig/ci.sh fix-20261224`：`test_migration_upgrade.py` `OK`、`unittest discover -s tests -q` `Ran 1413 tests in 410.920s / OK (skipped=11)`、`tools.etf_v32_acceptance` `OK`、前端 `node --check` 零错误且 `node --test` `pass 51 / fail 0`。待收盘后按指令推送 `main` 并发布至执行服务器 `36.134.112.19`。

## 2026-12-23 · 修正交易限制影响评估的价格时点、退出口径与容量影子池（系统架构）

- **阶段**。2026-12-23 收盘后完成本机、调测服务器及执行服务器只读核验，随即提交推送并发布到执行服务器（只改只读评估模块与前端卡片，无数据库迁移，模拟账户、策略修订和实盘跟单保持不变）。
- **起因**。同日上线的「交易限制规则影响」卡片把 19 项触发规则中的 12 项显示为净丢失利润。逐条核对 271 条生产事件后，限制规则的触发判断读取的都是报告时刻之前的冻结快照和已观测盘口；偏差出在评估模块对反事实收益的推演，共 8 处：
  1. 入场拦截按日线最高价首次摸到 +2.2% 就计满仓 +2.2%，缺少账户佣金和滑点；现行策略首次止盈只卖一半，余下由保本线和回撤线保护。9 笔 T+1 收盘为负的样本也被记成「少赚 256.67 元」。
  2. 红灯收紧卖出对比次日收盘价，而同一周期的剩余份额已在当日按基础线卖出（515880.SH 12-16 11:01 减半，11:28 剩余份额按基础线 0.4210 卖出，却对比次日收盘 0.4280）。
  3. 报价取值先查每轮只采一次的 TickFlow 观测，再回退账户秒级报价；报告期跳过直接使用推理前的冻结参考价。撤单时刻已经上涨的幅度被算进少赚（515880.SH 11-27 10:38 卖一价 0.396 超价格带撤单，旧口径取 10:34 的 0.391）。
  4. 涨停无卖盘（2 笔，旧口径合计 −494.20 元）与停牌、缺盘口、陈旧盘口本来没有可买份额，却记为少赚。
  5. 被拦截的 ETF 当天稍后已由账户买入并盈利（159530.SZ、159805.SZ 11-27，159039.SZ 12-15），仍按拦截时点起算的整段涨幅记少赚。
  6. 同日双触记持平，却把当日收盘涨跌计入净贡献。
  7. 汇总表的避险与少赚次数、均值按全部触发计，净贡献按同日首次触发计，同一份报告跨板块重复写入的审计行没有去重；出现「评估均值 −0.33%、净丢失利润 −391.80 元」这类同一行互相矛盾的显示。
  8. `LIMIT_*` 档位限仓规则把每个被跳过的候选当作独立新增的一笔资金，忽略了账户 50,000 元本金封顶与当时在持仓位的同期收益。
- **变更**。评估版本 `v22-capacity-shadow-net-3d`（接口 `label_version`）：
  - 买入价取决策时刻之前最新的保存报价（TickFlow 观测与 `v22_quotes` 按主键前缀范围各查一次，取观测时间更近者）；
  - 3 日内按 v2.2 退出形态推演并计账户佣金与滑点；
  - 涨停与不可用盘口记 `UNFILLABLE` 0 元；同日补买只计买价差（`SAME_DAY_BOUGHT`）；
  - 红灯卖出优先对比同周期后续基础线成交均价；同日双触影响记 0 元；
  - 档位限仓按 5 只 / 90% 本金封顶维护只读影子槽位池，仅将真正受档位压降留空的可用额度计入 `LIMIT_BEAR_DEFENSE` / `LIMIT_RANGE_ROTATION` 净贡献；超出封顶容量的后续候选标 `CAPACITY_FULL`，改为对比同期真实在持组合资金加权净收益率（换仓对照，不重复累加进限仓净额）；
  - 规则表与顶部合计的次数、均值、净贡献统一取去重决策，合计新增 `unique_triggers`。前端新增「不可成交」「同日已买·计价差」「满额·换仓对照」标签及「满额换仓·未累加」明细标记并更新说明文字。公式见 [研判对比](candidate-validation.md#统一评估公式与去重口径)。
- **入口**。`modules/strategy_hermes/restriction_impacts.py`（`_batch_prices`、`_entry_outcome`、`_evaluate`、`_collect`、`_active_real`、`_active_pending_buys`、`_held_portfolio_return`、`read`）、`web/app.js`（`restrictionImpactsCard`、`TOUCH_LABELS`）、`tests/test_restriction_impacts.py`、`tests/test_backtest_trades_ui.mjs`。
- **验证**。
  - 本机：`node --check web/app.js` 通过；6 个前端测试文件合计 52 项通过、0 项失败。
  - 调测服务器（`106.53.186.201` 隔离副本，PostgreSQL）：`test_restriction_impacts` 5 项、`test_candidate_outcomes` 7 项、`test_qmt_position_sync` 14 项、`test_engine_v22` 59 项全部 `OK`。新增用例覆盖半仓止盈与成本、同日双触、涨停不可成交、同日补买、较新账户报价优先、同周期基础线对照、重复审计去重、去重口径一致性、影子槽位池容量封顶及超额候选对比在持组合收益。
  - 执行服务器（`36.134.112.19`，`stock-v4:prod:baseline`，区间 2026-11-25 至 2026-12-23，只读内存注入）：冷运行 647.3 ms、热运行 661.9 ms，共 267 条事件（旧口径 271 条，4 条重复审计行被去重），其中 36 条超封顶候选转为 `CAPACITY_FULL` 换仓对照。顶部合计按 108 项去重决策统计：50 正向 / 41 负向 / 4 持平 / 13 待行情，净贡献 `+2,459.50` 元（入场 `+2,862.23`、卖出 `+44.81`、实盘 `−447.54`，旧口径 `+6,197.16`）。19 项触发规则中净规避风险 10 项、净丢失利润 8 项、`LIMIT_UP_OR_CUTOFF_CANCEL` 持平。重点变化：`LIMIT_RANGE_ROTATION` 46(29) `+4,332.46` → 46(6) `+596.61`；`LIMIT_BEAR_DEFENSE` 12(8) `−1,949.99` → 12(6) `−1,359.55`；`RED_EARLY_BLOCK` −23.34 → +161.05；`RANGE_NON_BULLISH_DAILY` −112.10 → +93.89；`CHASE_DAY_GAIN` −391.80 → +55.34；`PRICE_DEVIATION_CANCEL` −1,742.88 → −783.47；`LIMIT_UP_OR_CUTOFF_CANCEL` −494.20 → 0.00；`RED_OVERLAY_SELL` −154.26 → −52.85。
- **说明文档**。[研判对比](candidate-validation.md#交易限制规则影响对比规避风险与丢失利润)。

## 2026-12-23 · 研判对比新增全链路交易限制影响评估（系统架构）

- **阶段**。已于 2026-12-23 收盘后提交推送并发布到执行服务器（只读接口与前端卡片上线，无数据库迁移，模拟账户与实盘跟单保持不变）。
- **起因**。工作台「研判对比」页此前仅展示「红灯期间入场：模拟买了、实盘没跟的周期」（`GET /api/v2/workspace/red-light-skips`），其余交易限制（红灯早午盘禁买与保护线收紧卖出、大盘档位持仓数量与仓位上限、震荡档日线非多头过滤、禁追高、选基准入与去重冷却、盘口与价格带撤单、转弱确认与 T+1 锁仓、实盘跟单其他门禁）均缺少事后规避风险或丢失利润的量化对比。
- **变更**。新增只读模块 `modules/strategy_hermes/restriction_impacts.py` 与接口 `GET /api/v2/workspace/restriction-impacts?start=YYYY-MM-DD&end=YYYY-MM-DD`（无数据库迁移、零外部请求，也不改动模拟账户、策略修订或实盘跟单逻辑），在 `web/app.js`「研判对比」页新增「交易限制规则影响：规避风险 vs 丢失利润」卡片与「导出限制影响」CSV 按钮，保留原有红灯实盘未跟专卡。
  - 覆盖五大类共 21 项规则：`RED_LIGHT`（3 项）、`REGIME_TREND`（6 项）、`SELECTION_ADMISSION`（6 项，含 1 项重叠诊断 `PRIORITY_DEMOTION_UNFILLED`）、`BOOK_EXECUTION`（3 项）、`EXIT_AND_LIVE`（3 项）。
  - 统一使用 `rule_impact_cny > 0` 表示规则正向贡献（少亏或保住利润），`< 0` 表示负向代价（少赚或扩大回撤）；同规则同日同标的（或同周期）只计首次 `dedup_primary=true`，顶部入场净贡献按 `(交易日, ETF)` 首次去重求和；买单撤单与 `audit` 同时间戳同原因自动去重。
  - 缺失参考价先按 `(provider='tickflow', code, observed_at)` 走主键索引批量查询 `supplier_etf_quote_observations`，未命中项再用单次范围查询回退 `v22_quotes`。
- **入口**。`modules/strategy_hermes/restriction_impacts.py`、`modules/strategy_hermes/workspace_web.py`、`web/app.js`（`restrictionImpactsCard`、`exportRestrictionImpacts`）、`web/style.css`、`tests/test_restriction_impacts.py`、`tests/test_backtest_trades_ui.mjs`。
- **验证**。
  - 本机：`node --check web/app.js` 通过；全部 6 个前端 `.mjs` 测试文件 `pass 52 / fail 0`。
  - 调测服务器（`106.53.186.201` 隔离副本，`t.sh` + PostgreSQL）：`test_restriction_impacts`、`test_candidate_outcomes`、`test_qmt_position_sync` 共 `Ran 24 tests in 1.446s OK`。
  - 执行服务器（`36.134.112.19`，`stock-v4:prod:baseline`，区间 `2026-11-25` 至 `2026-12-23`，只读内存注入核验，未改动运行容器和数据库）：冷运行 `1105.5 ms`、热缓存 `496.8 ms`（其中 `_batch_prices` `16.8 ms`）；21 项规则全部正常返回，19 项有触发，共 271 条事件（非诊断 220 次，已判定 198 次：正向 113 次、负向 75 次、持平 10 次、待行情 22 次），去重净贡献合计 `+6,197.16` 元（入场 `+6,765.60` 元、卖出 `-120.90` 元、实盘 `-447.54` 元）。
  - 重点规则实测：`LIMIT_RANGE_ROTATION`（46 次/29 去重，避险 32 / 少赚 7，净 `+4,332.46` 元）、`LIMIT_BEAR_DEFENSE`（12 次/8 去重，避险 4 / 少赚 8，净 `-1,949.99` 元）、`CHASE_DAY_HIGH`（17 次/8 去重，避险 13 / 少赚 0，净 `+1,680.61` 元）、`CHASE_DAY_GAIN`（24 次/10 去重，避险 14 / 少赚 9，净 `-391.80` 元）、`SKIP_ACTIVE_OR_SECTOR`（22 次/16 去重，净 `+2,227.71` 元）、`SECTOR_LOWER_RANK`（18 次/16 去重，净 `+1,511.92` 元）、`PRICE_DEVIATION_CANCEL`（2 次，净 `-1,742.88` 元）、`STOP_COOLDOWN_TODAY`（3 次/1 去重，净 `-1,293.46` 元）、`RED_LATE_LIVE_SKIP`（2 次，净 `-318.72` 元）、`RED_OVERLAY_SELL`（5 次，净 `-154.26` 元）、`WEAK_CONFIRMATION_HOLD`（26 次/13 去重，净 `+104.99` 元）。
- **说明文档**。[研判对比](candidate-validation.md#交易限制规则影响对比规避风险与丢失利润)、[现行策略与系统架构](strategy-and-architecture.md)。

## 2026-12-23 · CommandCode 轮次预算扩至 60 次并处理瞬时失败

- 北京时间 13:00:34 部署生产 OCTOP 守卫。守卫 SHA-256 `55934ad1b4bd`，技能正文 `1f712bd5488c`，仅重建 OCTOP。按板块研判最多 60 次模型请求，每批和全局顺位请求最多尝试 3 次。408、425、429、500、502、503、504 及明确连接超时使用 1、2 秒退避，复用原 360 秒 READY 时限和 170 秒发布预留。其余模型、新闻、ETF 维护策略不变。
- 批次瞬时故障重试耗尽后，按冻结 `current.ref` 为该批板块补齐 `UNKNOWN`，无当轮事实时用 `NOT_COVERED`，清空 ETF 选择和买入顺位，并记录降级日志。其余成功批次照常合并，后端仍校验全板块覆盖；全局排序请求失败重试耗尽时移除顺位并继续提交完整判断。非瞬时错误、非法响应和板块集合不符继续阻止提交。
- 入口为[OCTOP守卫](../deploy/octop_native_guard.py)、[配置工具](../tools/configure_octop_native.py)与[研究技能](../skills/a-share-hotspot-scout/SKILL.md)。隔离镜像中的 73 项 OCTOP 测试通过，其中覆盖 503 重试成功及耗尽后的完整 UNKNOWN 提交。守卫已在生产容器导入并读回 60 次预算和 3 次上限。13:05 真实轮次于北京时间 13:09:36 发布，run_id 为 `5e21c123-7366-4708-ad22-a3d572f83e67`，报告编号为 `octop-d1a6324c21cad528ea7b4ed82420`，15/15 板块决策入库，OCTOP 与 Redis Outbox 均为 SENT，worker round_task 为 PUBLISHED，未出现本轮 499、超时或降级日志。后端容器未挂载仓库测试源，本次未能在该容器执行配置测试。

## 2026-12-23 · OCTOP 对板块分批并发研判，跨批复核买入顺位

- 北京时间 11:32:11 部署到执行服务器。第一版延长等待后 10:35 仍超时，第二版单请求在真实客户端回放时仍可超过 310 秒。第三版用同一条 CommandCode 通道并发。仅当前模型、本轮有效 READY、`eligible-entries-v1` 和完整工具环境启用。10 至 14 个板块分两批，15 个及以上分三批。按 JSON 字符数分配负载，研究名单每项另计 3,500。少于 10 个或修正提交时保留整轮调用。
- 每个子请求仅生成本批数据。若多批均有买入顺位，再调用一次模型只排列已提名的候选。排序与分批共享本轮研判时限和 20 次调用上限。合并后按原始顺序生成一次工具调用，保留后端全部校验。任一批失败、板块集合不符或排序遗漏时均不提交部分结果。新输入分组可能影响模型判断和排序，账户规则、既有订单与持仓、历史回放保持原样。见[守卫](../deploy/octop_native_guard.py)、[配置计划](../tools/configure_octop_native.py)、[自动化](octop-native-automation.md)及[架构总览](strategy-and-architecture.md)。
- 只重建 OCTOP，守卫 SHA-256 前缀 `8cb7c072d11a`，原技能前缀 `56304c3a01f4`。回退文件在 OCTOP 目录 `.stock-qq/20261223-analysis-budget-batches/backup/`。按自动化说明恢复上一版本挂载并重建容器，无数据库迁移。5 个挂载、4 个专家、13 个启用任务及健康接口读回通过。
- 断网镜像通过 [72 项 OCTOP 测试](../tests_octop/README.md)和 3 项后端配置测试。真实 CommandCode 流式回放，12 月 23 日 09:35、10:35 各 3 批分别用时 110.26 和 99.33 秒，17 和 15 个板块全部覆盖，各 10 份解释有效。12 月 21 日 13:05 共 23 个板块，3 批及全轮排序合计 225.97 秒，其中排序 101.8 秒，12 份解释有效，顺位检查标记 3 项。另以 10:35 冻结消息通过完整 OCTOP Harness 和真实模型，271.15 秒取得唯一提交，之后查询测试状态，在 289.06 秒完成。提交和状态工具为隔离替身，未回写过期轮次。
- 生产待验收轮次为 13:05。

## 2026-12-23 · CommandCode 的板块研判调用使用低强度推理

- 北京时间 11:01:26 已部署第二版。保留 10:23 版本的轮次和发布预算。[守卫](../deploy/octop_native_guard.py)只在本轮有效 READY 后为 `commandcode-plan/deepseek/deepseek-v4.1-flash` 的模型请求设置默认 `reasoning_effort=low`。[技能](../skills/a-share-hotspot-scout/SKILL.md)提示一次核对并尽量在 6,000 个推理 token 内完成，要求研究名单和有顺位的板块均提供完整解释。模型仍可超过目标。新闻、资料维护、其他模型与共享实例配置保持原样。仍由单次整轮判断给出跨板块顺位。交易规则、有效期、历史报告、订单与持仓保持原样。见[架构总览](strategy-and-architecture.md)及[运行说明](octop-native-automation.md)。
- 生产只重建 OCTOP，守卫 SHA-256 前缀 `80a0cc579566`，工作区技能前缀 `56304c3a01f4`。上一版配置及技能备份在 `.stock-qq/20261223-analysis-budget-effort/backup/`。回退时恢复备份中的原 Compose 和技能并重建 OCTOP，核对 5 个挂载、4 个专家及 13 个任务。无需数据库迁移。
- 执行服务器的隔离镜像通过 64 项 OCTOP 测试和 3 项后端配置测试。按原消息和工具定义重建的 CommandCode 请求，09:35 轮用时 159.78 秒，10:35 轮用时 171.40 秒。17/17、15/15 个板块通过校验，各有 10 份有效解释。回放只收集工具参数，未提交或发布。
- 同套餐双批并发试验按板块数据量和研究名单分配输入。09:35 低推理强度耗时 114.24 秒，10:35 默认推理强度耗时 174.60 秒，分别覆盖 17 和 15 个板块。两次试验均无跨批顺位冲突。该版本未启用并发。随后使用线上守卫和真实 LangChain 客户端回放 10:35，11:07:05 再次触发 310.6 秒超时。降低推理强度后，长请求的耗时仍有波动。

## 2026-12-23 · OCTOP 板块研判按剩余时间设置模型超时

- 北京时间 10:23:45 已部署到执行服务器。09:35 轮切至 CommandCode 后，两次研判请求分别在 239.854 秒和 239.815 秒被取消。原轮次保留 ANALYZE 失败记录。
- [守卫](../deploy/octop_native_guard.py)收到本轮 READY 后按 `min(360, 距 expires_at 剩余秒数 − 170)` 设置单次上限，耗尽时停止新请求。其余阶段和新闻、资料维护仍为 240 秒。整轮 600 秒、20 次调用、原推理配置及交易规则均保持不变，历史回放、持仓和订单沿用原规则。同步[技能](../skills/a-share-hotspot-scout/SKILL.md)、[配置计划](../tools/configure_octop_native.py)、[架构总览](strategy-and-architecture.md)及[运行说明](octop-native-automation.md)。
- 执行服务器只重建 OCTOP，守卫 SHA-256 前缀 `a922ec55d4c6`，工作区技能前缀 `c1e1b64c72e2`。部署及回退文件位于 OCTOP 目录下的 `.stock-qq/20261223-analysis-budget/`，其中 `backup/` 保存原 Compose、技能和挂载摘要。其他四个挂载保持原摘要。无需数据库迁移。
- 断网的同版本 OCTOP 镜像通过 63 项测试，后端镜像通过 3 项原生配置测试。ETF 维护测试按现行 prepare/status 两项工具校验。09:35 的真实 READY 消息回放得到 341.46 秒。上线时健康接口返回 4 个专家，13 个启用任务配置与部署前一致。10:28 新闻任务成功。10:35 轮实际分配 310.6 秒，10:42:15 仍在推理时触发超时，Magpie 同秒记录 499，10:45:06 以 ANALYZE 阶段 NATIVE_ROUND_DEADLINE 结束。

## 2026-12-16 · 实盘策略 v1.2（`v224-*`）：震荡档禁追高增加日内最高涨幅上限

- **阶段**。已于 2026-12-16 20:04 发布到执行服务器。应用 `1466710`（[构建 49790032410](https://github.com/NAXI947/stock_rebuild/actions/runs/49790032410)，[审批 49791356326](https://github.com/NAXI947/stock_rebuild/actions/runs/49791356326)，发布记录 `5b278f89…`，backend `sha256:d1162d39…`，web `sha256:2500cdb6…`，迁移仍为 `0030`）。生产 `.env` 的 `MODEL_STRATEGY_REVISION_CONFIG` 已改为 `v224-20261217`，worker 以待切换启动：账户存量修订仍为 `v223-20261216`，无待买单和排队候选，待 2026-12-17 09:00 盘前事件前切换。本机、调测服务器（`/opt/workspace/stock-v4-source`）与执行服务器（`/opt/stock-v4-source`）三端对齐。
- **发布核对**。发布前 `release.sh check` 通过；新 backend 镜像校验通过目标修订并允许 `v223-20261216 → v224-20261217`，原镜像（`35eccb6`）拒绝该修订。发布前后模拟账户（现金 27,296.07 元、76 张订单、0 张在途、2 只持仓及其止损线）和实盘账本（无未终结父单、无待发撤单、回执 96 条、588200.SH 归属 19,000 份）逐项相同；三个容器健康，冻结回放 `OK`，实盘跟随与持仓同步服务保持运行。原 `.env` 备份在发布目录 `chase-high-1466710-1216/backup/env.before`。
- **起因**。`v223-20261216` 首日（2026-12-16，震荡档）在 13:10 和 14:35 共拦下 3 只次当日涨幅不低于 2% 的候选。同日 13:05 轮嘉实上证科创板芯片ETF（588200.SH，昨收 0.913 元）参考价 0.924 元（+1.20%），13:13:54 以 0.923 元成交（+1.10%），此前日内最高 0.937 元（+2.63%）；`v223-*` 只看研判和成交两个时点的涨幅，冲高回落后的买入不受限制。买入后板块在 14:05 轮转为减弱，收盘前最后报价 0.914 元。
- **变更**。新增修订系列 `v224-YYYYMMDD`，结构与 `v223-*` 相同，`chase_guard` 增加 `max_day_high_gain={BEAR_DEFENSE:null, RANGE_ROTATION:"0.020", BULL_OFFENSE:null}`，`max_day_gain` 不变。`v224-*` 账户在当日涨幅检查之后增加一条：`max(日内最高价, 参考价) / 昨收价 − 1 ≥ max_day_high_gain[档位]` 的候选跳过并记 `SKIP_CHASE_DAY_HIGH`；成交前按报价的日内最高价再检查一次，达到上限撤单并释放预占。日内最高价取该轮冻结行情快照中与候选报价同一观测时刻的 `high_cny`，由 `publish_round` 随 `v22_context.market_quotes` 交给账户事件投影；取不到时放行并记 `CHASE_HIGH_UNKNOWN`。弱势档和强势档不设这条上限。`ratchet_v22.is_v221/is_v222/is_v223` 对 `v224-*` 为真，升级路径新增 `→ v224-*` 与 `v224-* → 较晚 v224-*`。公式见[现行策略 5.1、5.3 和 6.14](strategy-and-architecture.md)。
- **依据**。2023-02-10 至 2026-12-10 共 931 个交易日，每日涨幅最强的 8 个指数组按收盘价买入，持有 3 日并带 −3.15% 止损，只看买入时涨幅低于上限的部分：
  - 震荡档（上限 2.0%）：日内最高也未到上限 1,242 条，3 日 −0.20%，止损 16%；日内最高到过上限 523 条，3 日 −0.30%，止损 31%。2026 年两者为 −0.22%、止损 22% 对 −0.77%、止损 49%。改按日内最高判断后，保留下来的买入由 −0.23%、止损 21% 变为 −0.20%、止损 16%，买入机会减少约 30%。
  - 弱势档（上限 2.5%）：未到上限 +0.03%、止损 18%；到过上限 +0.15%、止损 31%。收益不支持拦截，故不设。
  - 这条上限与 `max_day_gain` 性质相同：降低止损频率，对平均收益基本没有影响。统计用收盘价买入，与盘中买入不完全对应。
- **影响范围**。只影响修订为 `v224-*` 的账户在震荡档的新开仓。已有持仓、退出规则、档位、名额与资金上限、红灯、日线多头过滤和 `max_day_gain` 均不变；`v223-*` 及更早修订的事件不带日内最高价，行为不变。实盘跟随按模拟周期下单，模拟账户不开仓即不发实盘买单。
- **对历史的影响**。用执行服务器 67 份已发布报告、冻结输入和冻结行情快照逐份回放入场检查（每份报告从空账户开始）：`v223-20261216` 下通过入场检查 65 只次，`v224-20261217` 下 56 只次；新增拒绝 9 只次，全部在震荡档（48 中 9），当日涨幅检查的 46 次拒绝两者相同，其余完全一致，日内最高价缺失 0 次。新增拒绝中有 2 只次当时实际成交：12-15 14:05 512480.SH（参考价 +1.76%，日内最高 +2.39%；该周期 12-16 首次止盈减半后移动止盈清仓）和 12-16 13:05 588200.SH（持仓中）。
- **入口**。`modules/strategy_hermes/ratchet_v22.py`（`CHASE_GUARD_V224_DEFAULTS`、`chase_high`、`is_v224`、修订校验）、`modules/strategy_hermes/account_v22.py`（`report` 入场条件、`buy_quote` 成交前复核、`chase_evidence`）、`modules/strategy_hermes/stage2/v22_inputs.py`（`v224-*` 事件带 `day_high`）、`modules/strategy_hermes/stage2/worker.py`（`v22_context.market_quotes`）、`v22_execution_notices.py` 与 `notifications.py`（撤单和跳过原因文案）、`web/app.js`（原因标签）；测试 `tests/test_v224_chase_high.py`。
- **验证**。
  - 调测服务器回归（`/opt/workspace/v224-high-1216`，`9ca9617` 加本次代码改动）：迁移升级通过；后端 `Ran 1399 tests in 388.868s OK (skipped=11)`；ETF 验收 `OK`；前端 51 项通过、0 项失败。`test_v224_chase_high.py` 13 项全部通过，其中 `v223 → v224` 待切换启动、盘前切换、重启与拒绝回退一项在隔离 PostgreSQL 上运行。
  - 生产数据回放：上述 67 份报告全部无异常。2026-12-16 两笔实际买入用报告加生产库实际报价回放：`v223-20261216` 下两笔成交的价格、份额、金额和费用与生产实际成交逐项相同；`v224-20261217` 下 588200.SH 记 `SKIP_CHASE_DAY_HIGH`（日内最高涨幅 2.63%，上限 2.00%），159613.SZ（日内最高 +1.86%）成交不变。
  - 生产冻结行情中 TickFlow 报价的 `high_cny`：12-14 至 12-16 各轮 1,647–1,652 只产品里，10:35 及以后的轮次有 1,634–1,644 只带该字段，09:35 轮为 1,491–1,553 只；账户成交报价带 `high_cny`。
  - 用生产账户副本预演：2026-12-17 09:00 写入 `strategy_revision` 事件后修订变为 `v224-20261217`，除修订、修订历史和审计外其余字段不变，两只持仓仍绑定 `v223-20261216`；把 12-16 13:05 报告改到 12-17 重放，588200.SH 记 `SKIP_CHASE_DAY_HIGH`，515880.SH、159530.SZ 仍记 `SKIP_CHASE_DAY_GAIN`。
- **回退**。09:00 盘前切换之前可恢复 `.env` 后按发布手册回退镜像。切换之后账户修订为 `v224-*`，此前的镜像不认识该系列，不能直接回退；需要放宽或关闭时发布新的 `v224-*` 修订（对应档位置为 `null` 即不设限）。
- **说明文档**。[现行策略与系统架构](strategy-and-architecture.md)（版本升为 v1.2）、[v2.2 模拟账户](hermes-simulation-v2_2.md)、[项目首页](../README.md)。分析脚本和原始输出留在本机 `ops/overextended-entry-20261216`，未入库。

## 2026-12-16 · 红灯期间入场的周期：通知、实盘记账标签与研判对比（系统架构）

- **阶段**。已于 2026-12-16 18:10 收盘后发布到执行服务器。应用 `35eccb6`（[构建 49769163043](https://github.com/NAXI947/stock_rebuild/actions/runs/49769163043)，[审批 49771222172](https://github.com/NAXI947/stock_rebuild/actions/runs/49771222172)，发布记录 `38c16d7e…`，backend `sha256:5f648335…`，web `sha256:b9afe03d…`，迁移仍为 `0030`）。主机 `/opt/hermes-signal-bridge/sync_to_workspace.py` 已换成本版（SHA-256 `6c90eeee…`，原文件留底为同目录 `sync_to_workspace.py.bak-20261216`），`hermes-qmt-position-sync` 于 18:10:46 重启。本机、调测服务器与执行服务器三端对齐。
- **发布核对**。发布前 `release.sh check` 通过，后台任务与手动回测队列为空，没有未终结的研判任务和待投递 Outbox。发布前后模拟账户（现金 27,296.07 元、76 张订单、0 张在途、2 只持仓及其止损线）和实盘账本（无未终结父单、无待发撤单、回执 96 条、588200.SH 归属 19,000 份）逐项相同；三个容器健康，冻结回放 `OK`，实盘跟随服务保持运行，OCTOP 容器访问后端 MCP 返回 401（未带令牌的探测）。同步服务重启后先按原有逻辑幂等补传近几日的收盘快照（成交全部按已存在跳过，没有新增入账），随后 `SYNC_HTTP status=200`，`stale_ignored=false`。发布目录 `red-light-35eccb6-1216`，实盘账本备份在其 `backup/`。
- **起因**。2026-12-16 13:32 红灯点亮（B 类）后，14:30 轮的 159613.SZ 在模拟账户 14:38:47 成交，持仓带 `sys_risk_at_open=true`；实盘跟单 14:38:48 按规则记 `SKIP_CYCLE`（`SKIP_INTRADAY_SYS_RISK`），没有发指令。这是该规则第一次触发，暴露出三处缺口：QQ 成交通知不提红灯入场和实盘不跟；工作台「实盘记账」把它归入「目标待核对」，与缺系数、周期冲突等需要处理的情况无法区分；没有任何页面比较这些周期的模拟结果与实盘少做的部分。
- **变更**。都只读，不改买卖和跟单规则。
  - QQ：红灯期间入场的买入成交行末加「红灯期间入场，实盘不跟」。成交回执的结构化明细在这类买入上多一项 `sys_risk_at_open=true`，其余回执不变。
  - 实盘记账：新增状态 `RED_LIGHT_SKIPPED`（「红灯未跟」）。模拟仍持有、QMT 与实盘成交账本都没有该标的、且模拟周期带 `sys_risk_at_open` 时使用，跟单目标一栏写「不跟（红灯期间入场）」，不计入目标偏差；账户里有该标的份额时仍按原规则显示。
  - 研判对比：页面底部新增「红灯期间入场：模拟买了、实盘没跟的周期」，逐笔列出模拟份额、买入价、盈亏、收益率，以及按周期开仓日实盘基准本金折算的系数、份额、金额和盈亏，并给出合计。接口 `GET /api/v2/workspace/red-light-skips`。
  - 持仓同步：`hermes-qmt-position-sync` 从跟单账本只读取出 `skipped_cycle`（最近 200 条）和对应开仓日的基准本金，随快照以 `skipped_cycles` 上报；`POST /qmt-sync` 接受并校验该可选字段，随最新快照保存。旧 API 拒绝该字段时，同步服务不带该字段重发并在重启前停止发送，持仓和成交入库不受影响。
- **影响范围**。模拟账户状态、成交、撤单、策略参数、实盘跟单服务（`live_follow`）、Windows 控制台和 QMT 模型均不变；无数据库迁移。「研判对比」的新旧规则对比不变。与最初的设想不同，折算所需的当日实盘本金工作台里没有历史记录，只能由持仓同步服务从跟单账本读取，因此本次改动包含主机上的 `sync_to_workspace.py`。
- **口径**。`系数 = 开仓日实盘基准本金 / 模拟本金`，`估算份额 = floor(模拟买入份额 × 系数 / 100) × 100`（与跟单服务相同），`估算金额 = 模拟买入时卖一价 × 估算份额`，`估算盈亏 = 模拟盈亏 × 估算份额 / 模拟买入份额`。不含实盘自身的成交价差与费用差异。详见[研判对比](candidate-validation.md#红灯期间入场的周期实盘未跟)。
- **入口**。`modules/strategy_hermes/account_v22.py`（`finish`）、`modules/strategy_hermes/stage2/v22_execution_notices.py`、`modules/strategy_hermes/qmt_position_sync.py`（`_skipped_cycles`、`_strategy_open_targets`、`read_sync_view`）、`modules/strategy_hermes/red_light_skips.py`（新增）、`modules/strategy_hermes/workspace_web.py`、`qmt_bridge/sync_to_workspace.py`（`skipped_context`）、`web/app.js`。
- **发布顺序**。先发布 API 与网页，再把主机 `/opt/hermes-signal-bridge/sync_to_workspace.py` 换成本版并重启 `hermes-qmt-position-sync`，等下一帧核验 `SYNC_HTTP status=200`。回退顺序相反。
- **验证**。
  - 调测服务器回归（`/opt/workspace/stock-v4-wip-red-light`，`217ff6d` 加本次改动）：迁移升级通过；后端 `Ran 1386 tests in 394.885s OK (skipped=11)`，含新增 6 项；ETF 验收 `OK`；前端 51 项通过、0 项失败，含新增 2 项。
  - 新增用例覆盖：真实引擎在红灯下由 14:30 轮开出的周期，成交通知带标记和「红灯期间入场，实盘不跟」，同一笔买入在非红灯下两者都没有；该周期经 `POST /qmt-sync` 上报后，`/red-light-skips` 返回的系数、份额、金额、盈亏与公式逐项相等，上报前只有模拟一侧；`/qmt-sync` 对应行为 `RED_LIGHT_SKIPPED` 且不计目标偏差，账户里出现该标的份额后不再使用该状态；`skipped_cycles` 的非法行被丢弃、非法本金置空，不影响快照入库；同步服务按周期开仓日取基准本金，基准不可用时为空，旧账本和缺文件返回空；API 以 400 拒绝该字段时改为不带字段重发。
  - 执行服务器只读核对：用本版 `skipped_context` 读取正式跟单账本，得到 `v22:159613.SZ:2026-12-16`、本金 75,411.10 元，与同日 588200.SH 冻结的系数 1.508222 一致。按此折算该周期为 21,400 份。
  - 发布后真实数据：`GET /red-light-skips` 返回 1 个周期 `v22:159613.SZ:2026-12-16`，模拟 14,200 份、买入价 0.817 元、入场成本 11,607.56 元、按收盘采样价浮亏 48.76 元（−0.42%）；实盘折算本金 75,411.10 元、系数 1.508222、21,400 份、17,483.80 元、估算浮亏 73.48 元。`GET /qmt-sync` 中 159613.SZ 为 `RED_LIGHT_SKIPPED`，588200.SH 为 `T1_LOCKED`（目标 19,000 份与实持一致），目标偏差和账本偏差均为 0。网页已提供新版脚本。QQ 新文案要到下一次红灯期间入场的成交才会出现，当日已发出的通知不补发。
- **说明文档**。[QMT 实盘链路](qmt-live-shm.md)、[研判对比](candidate-validation.md)、[现行策略与系统架构](strategy-and-architecture.md) 6.9、[QQ 通知模板](qq-message-templates.md)。

## 2026-12-16 · ETF 关联事实计算提速：个股行情对齐与涨跌幅解析各做一次（系统架构）

- **阶段**。已于 2026-12-16 16:26 收盘后发布到执行服务器。应用 `801fda9`（[构建 49750502036](https://github.com/NAXI947/stock_rebuild/actions/runs/49750502036)，[审批 49752328682](https://github.com/NAXI947/stock_rebuild/actions/runs/49752328682)，发布记录 `dd1b6626…`，backend `sha256:6e38c939…`，web `sha256:b9dd4673…`，迁移仍为 `0030`）。首个生效轮次为 2026-12-17 09:35。本机、调测服务器与执行服务器三端对齐。
- **发布核对**。发布前 `release.sh check` 通过，后台任务与手动回测队列为空，没有未终结的研判任务和待投递 Outbox。发布前后模拟账户（现金 27,296.07 元、76 张订单、0 张在途、2 只持仓及其止损线）和实盘账本（无未终结父单、无待发撤单、回执 96 条、588200.SH 归属 19,000 份）逐项相同；三个容器健康，冻结回放 `OK`，实盘跟随与持仓同步服务保持运行，OCTOP 容器访问后端 MCP 返回 401（未带令牌的探测）。发布目录 `etf-facts-801fda9-1216`，实盘账本备份在其 `backup/`。
- **起因**。2026-12-16 13:05 轮的 `prepare_seconds` 显示准备 227 秒中 `etf_facts` 占 200.3 秒，即 `penetration.prepare_etf_facts`；该轮从提交到发布约 3 分钟，发布阶段的 `evaluate_recommendations` 走同一段计算。用该轮冻结输入（1,637 只产品、247 个有权重的指数、5,582 条个股行情、保留后的 16 个板块）在调测服务器离线剖析：16 个板块共评估 11,771 只次产品，`prepare_etf_facts` 用时 39.6 秒，时间集中在两处。
  - `_usable_stock_quotes` 按 ETF 报价时钟逐一缓存对齐结果，缓存上限 16 项，而该快照有 281 个不同的 ETF 时钟，约六成调用未命中，每次未命中都对 5,582 条个股行情重新比较时间。
  - `_metrics` 每评估一只产品，就把所跟踪指数全部成分股的行情时间和涨跌幅重新解析一遍，共约 250 万次。
- **变更**。结果不变，只减少重复计算。
  - 个股行情对齐改为按「时间窗口纳入的行情范围」缓存：先把通过截止时间检查的个股行情按时间排序，ETF 时钟前后 120 秒的窗口对应排序后的一段，纳入范围相同的时钟共用一份对齐结果。判定条件与原来的 `|个股时间 − ETF 时钟| ≤ 120 秒` 等价，对齐结果仍保持原行情顺序，缓存上限仍为 16 项。
  - 个股涨跌幅在每个快照解析一次并随对齐缓存保存，`_metrics` 对已对齐的行情直接取用；未提供时仍按原方式逐条解析（`explain_sector` 等调用不变）。
  - 权重求和只遍历指数自身的成分股，顺序仍按代码排序；指数外的代码原本只加零，不影响结果。
- **影响范围**。研判冻结输入、ETF 选项、发布阶段的推荐结果和所有校验不变；策略、阈值和提交契约不变。无数据库迁移，无配置变化。
- **入口**。`modules/strategy_hermes/stage2/penetration.py`（`_usable_stock_quotes`、`_aligned_returns`、`_metrics`、`_recommend_sector`）。
- **验证**。
  - 13:05 轮冻结输入：`prepare_etf_facts` 由 39.6 秒降到 12.8 秒，输出 JSON 逐字节相同（SHA-256 `a333d70b…`，686,603 字节）。
  - 同一快照对全部 104 个板块直接调用 `_recommend_sector`，覆盖三种调用方式（方向政策加共享缓存；发布精度下带核心股、事件成员的旧政策；不带共享缓存），共评估 54,004 只次产品，新旧输出逐字节相同（SHA-256 `d201a3ce…`，约 350MB）；三种方式用时由 179.8、53.6、12.7 秒降到 60.2、18.4、5.1 秒（新旧并行运行）。
  - 调测服务器回归（`/opt/workspace/stock-v4-wip-etf-facts`，`44e4fcd` 加本次改动）：迁移升级通过；后端 `Ran 1380 tests in 391.511s OK (skipped=11)`，含新增 2 项（纳入范围相同的时钟共用一份对齐结果及 120 秒边界；预解析涨跌幅与逐条解析的指标逐项相同）；ETF 验收 `OK`；前端 49 项通过、0 项失败。
  - 执行服务器发布后复核：取 14:30 轮的冻结输入（保留后的 19 个板块，评估 13,817 只次产品），在执行服务器上分别用上一版镜像 `5bfe643` 和本版镜像 `801fda9` 以独立进程、无网络方式运行 `prepare_etf_facts`：164.0 秒降到 53.7 秒，输出逐字节相同（SHA-256 `01f18b2e…`，839,706 字节）。
- **预期与待核对**。当日 13:05、14:05、14:30 三轮在 worker 内的 `etf_facts` 为 200.3、196.2、203.2 秒，三轮均在第四次状态查询取得证据并发布，距期限 79、55、78 秒。按执行服务器的独立进程结果，发布后 `etf_facts` 约 55–65 秒、准备约 80 秒；实际数值以 2026-12-17 起各轮的 `prepare_seconds` 为准。同一计算在执行服务器上约为调测服务器的 3.5 倍（旧版独立进程 164.0 秒，调测服务器按 19 个板块折算约 47 秒）；独立进程与 worker 内的用时同量级，差别应来自主机单核性能。
- **回退**。按发布手册回退镜像；无数据需要恢复。
- **说明文档**。本条。现行策略与各专项说明不涉及这段内部缓存。

## 2026-12-16 · 研判技能 r1.3：准备等待放宽到五次；worker 输出准备分步耗时（系统架构）

- **阶段**。技能 r1.3 已于 2026-12-16 10:57 写入执行服务器 OCTOP 工作区。应用 `5bfe643` 已于 2026-12-16 11:32 午间休市时发布到执行服务器（[构建 49708437637](https://github.com/NAXI947/stock_rebuild/actions/runs/49708437637)，[审批 49709514503](https://github.com/NAXI947/stock_rebuild/actions/runs/49709514503)，发布记录 `81a10929…`，backend `sha256:b33e8924…`，web `sha256:44cb6526…`，迁移仍为 `0030`）。首个生效轮次为当日 13:05。本机、调测服务器（`/opt/workspace/stock-v4-source`）与执行服务器（`/opt/stock-v4-source`）三端对齐。
- **发布核对**。发布前 `release.sh check` 通过，后台任务与手动回测队列为空，没有未终结的研判任务和待投递 Outbox。发布前后模拟账户（现金 44,669.98 元、73 张订单、0 张在途、1 只持仓及其止损线）和实盘账本（无未终结父单、无待发撤单、回执 90 条、512480.SH 归属 10,900 份）逐项相同；三个容器健康，冻结回放 `OK`，实盘跟随与持仓同步服务保持运行，OCTOP 容器访问后端 MCP 返回 401（未带令牌的探测）。发布目录 `prepare-laps-5bfe643-1216`，实盘账本备份在其 `backup/`。
- **起因**。2026-12-16 10:35 轮未发布。任务 10:35:03 入库，10:38:31 进入 `READY`，准备用时 208 秒。专家按 r1.2「最多三次等待」，在约 10:38:29 结束第三次 `stock_hermes_status` 后停止（prepare 与每次 status 各长轮询 50 秒，合计约 200 秒），会话以 `STOCK_NATIVE_ROUND_NOT_COMMITTED` 结束；任务 10:45:03 记 `NATIVE_ROUND_DEADLINE`，阶段 `ANALYZE`。该轮供应商采集 14 秒完成，其后 194 秒用于证据冻结。12-14 至 12-16 的 12 轮中，TickFlow 全市场个股行情拉取失败的 4 轮在约 100 秒内就绪，拉取成功的 8 轮为 150–260 秒；12-14 10:35、14:30 和 12-15 09:35、10:35 四轮在 206–258 秒就绪，专家查了第四次才得以发布。同期冻结映射由 5.6MB 增至 8.4MB。worker 每轮只有一行日志，无法确定耗时步骤。
- **变更**。
  - 技能升至 r1.3：状态为 `PREPARING` 时最多查询五次 `stock_hermes_status`（原三次），其余条款不变。工作区技能 SHA-256 `3d260807f75729aad22612520b790e1769c24eebc4555b6e9ed23931ee4c50dd`，改前全文留底为同目录 `SKILL.md.before-wait5-20261216105727`（SHA-256 `6767ce3b…`）。仓库技能文件正文与工作区一致。`scoped-facts-v2.txt` 是旧提示版本的冻结指令，保持原样。
  - worker 在 `NATIVE_READY` 或准备阶段失败的轮次日志行输出 `native.prepare_seconds`：供应商采集、账户输入、映射叠加、方向筛选、前序报告、板块证据、ETF 政策与配对事实、事实目录、方向保留、紧凑请求冻结、模型视图和保存各步骤的耗时（秒）。
- **影响范围**。专家可等待的准备时间由约 200 秒增至约 300 秒；轮次期限仍为 600 秒，准备超过约 300 秒的轮次仍会以同样方式失败，就绪越晚留给研判、提交和发布的时间越少。研判规则、提交契约、冻结输入、专家读到的状态回执和发布流程不变。无数据库迁移。10:35 轮当日无法补发：再次 prepare 返回已有的失败记录，恢复授权只覆盖 `PUBLISH` 阶段失败。
- **入口**。`skills/a-share-hotspot-scout/SKILL.md`；`modules/strategy_hermes/stage2/octop_analyst.py`（`Laps`、`OctopAnalyst.prepare`）、`modules/strategy_hermes/stage2/native_rounds.py`（`_prepare_context`、`native_tick`）、`modules/strategy_hermes/stage2/schedule.py`（轮次日志行）。
- **验证**。执行服务器 `tools/check_octop_research_skill.py`：`SKILL.md` 检查通过，SHA-256 同上。调测服务器回归（`/opt/workspace/stock-v4-wip-prepare-laps`，`390187d` 加本次改动）：迁移升级通过；全量 `Ran 1378 tests in 382.044s`，1 项失败、11 项跳过，失败项为 `test_ready_input_near_the_limit_queues_one_alert_and_leaves_the_input_alone`，它断言 worker 轮次结果的字段集合，本次新增 `prepare_seconds` 后不再相等；该断言已改为「worker 轮次结果多出 `prepare_seconds`，专家读到的 `status` 回执字段集合不变」，修改后 `test_native_*.py` 49 项、`test_stage2_postgres.py` 18 项及方向保留、发现、事实目录、历史共 26 项通过；ETF 验收 `OK`；前端 49 项通过、0 项失败。含上述修改的 GitHub 验收构建 49708437637 通过。
  - 发布后真实轮次：12:58 新闻窗口 N3 于 12:58:41 发布。13:05 轮守卫记录 `STOCK_NATIVE_SKILL slot=13:05 sha256=3d260807…  source=workspace`；任务 13:05:03 入库，13:08:50 进入 `READY`（227 秒），专家在第四次 `stock_hermes_status` 取得冻结证据，13:10:42 提交，13:13:44 发布报告 `octop-81cb0f7cfeb3ce31e40a4575e25f`，QQ 已投递，距期限 79 秒。按原「最多三次等待」该轮会在约 13:08:29 停止。
  - 该轮 `prepare_seconds`：`etf_facts` 200.3、`supplier_refresh` 10.8、`overlay_mapping` 5.8、`save` 1.9、`pair_facts` 1.3、`sector_evidence` 1.2、`inputs` 1.2，其余各步不超过 0.4。准备耗时集中在 `penetration.prepare_etf_facts`。
- **回退**。技能：把留底全文写回工作区 `SKILL.md` 并运行检查脚本。应用：按发布手册回退镜像，日志行恢复为不含 `prepare_seconds`。
- **待办**。定位并压缩 `penetration.prepare_etf_facts` 的耗时（13:05 轮 200.3 秒，占准备的 88%）；同一轮从提交到发布用了约 3 分钟，一并核对发布阶段的耗时构成。
- **说明文档**。[OCTOP 原生研判](octop-native-automation.md)。

## 2026-12-16 · 实盘策略 v1.1（`v223-*`）：弱势、震荡档禁追高

- **阶段**。已于 2026-12-16 03:01 发布到执行服务器。应用 `a093e51`（[构建 49619270348](https://github.com/NAXI947/stock_rebuild/actions/runs/49619270348)，[审批 49621405787](https://github.com/NAXI947/stock_rebuild/actions/runs/49621405787)，发布记录 `25395020…`，backend `sha256:d2df6ee4…`，web `sha256:ef91d545…`，迁移仍为 `0030`）。生产 `.env` 的 `MODEL_STRATEGY_REVISION_CONFIG` 已改为 `v223-20261216`，worker 以待切换启动：账户存量修订仍为 `v222-20261214`，无待买单和排队候选，待 2026-12-16 09:00 盘前事件前切换。本机、调测服务器（`/opt/workspace/stock-v4-source`）与执行服务器（`/opt/stock-v4-source`）三端对齐。
- **发布核对**。发布前 `release.sh check` 通过；新 backend 镜像校验通过目标修订并允许 `v222-20261214 → v223-20261216`，原镜像拒绝该修订。发布前后模拟账户（现金 14,874.96 元、68 张订单、0 张在途、3 只持仓及其止损线）和实盘账本（无未终结父单、无待发撤单、回执 75 条、三只持仓归属份额）逐项相同；三个容器健康，冻结回放 `OK`，实盘跟随与持仓同步服务保持运行。原 `.env` 备份在发布目录 `chase-guard-a093e51-1216/backup/env.before`。用生产账户副本在本机预演：09:00 写入 `strategy_revision` 事件后修订变为 `v223-20261216`，除修订、修订历史和审计外其余字段不变，三只持仓仍绑定 `v222-20261214`。
- **起因**。2026-12-15 华安国证机器人产业ETF（159039.SZ）10:35 首次被选中时已上涨 2.23%，当时被红灯拦截；13:05 因名额已满被拒；14:04 腾出名额后，14:08 以 0.832 元成交，较昨收上涨 2.97%，收盘 0.824 元。入场条件里没有当日涨幅上限，价格带只相对同一轮的冻结参考价。11-25 至 12-15 的 117 条 AI 选中信号中，47 条（40%）出现时 ETF 当日涨幅已不低于 2%。
- **变更**。新增修订系列 `v223-YYYYMMDD`，结构 `{id, fallback_atr, sys_risk, weak_policy, chase_guard}`，`chase_guard={max_day_gain:{BEAR_DEFENSE:"0.025", RANGE_ROTATION:"0.020", BULL_OFFENSE:null}}`。`v223-*` 账户增加一条入场条件：`参考价 / 昨收价 − 1 ≥ max_day_gain[档位]` 的候选跳过并记 `SKIP_CHASE_DAY_GAIN`；成交前按报价最新价和昨收价再检查一次，达到上限撤单并释放预占。强势档不设限，没有放行条件。昨收价缺失时放行并记 `CHASE_GAIN_UNKNOWN`。拒绝记录保存当日涨幅、上限、档位和当时的盘中广度样本。`ratchet_v22.is_v221/is_v222` 对 `v223-*` 为真，`v223-*` 持仓沿用 `v222-*` 的全部退出规则；升级路径新增 `v22-freeze/v221-*/v222-* → v223-*` 与 `v223-* → 较晚 v223-*`。公式见[现行策略 5.1、5.3 和 6.14](strategy-and-architecture.md)。
- **依据**。
  - 长历史：2023-02-10 至 2026-12-10 共 931 个交易日，每日涨幅最强的 8 个指数组按收盘价买入，持有 3 日并带 −3.15% 止损。震荡档非普涨日按当日涨幅分段：1.5%–2.0% 为 −0.35%（3 日内触及止损 29%），2.0%–2.5% 为 −0.43%（41%），2.5%–3.0% 为 −0.69%（44%），不低于 4% 为 −1.11%（62%）。弱势档止损比例在 2.5% 处由 29% 升到 43%，1.5%–2.0% 一段为 +0.36%。
  - 加上限后保留下来的全部买入：震荡档 2.0% 上限由 −0.19%、止损 29% 变为 −0.23%、止损 21%；弱势档 2.5% 上限由 +0.03%、止损 27% 变为 +0.05%、止损 21%。上限降低止损频率，对平均收益基本没有影响。
  - 弱势档当日涨幅不低于 2.5% 的强势组，之后 20 日相对全部指数组的超额为 −0.09%；20 日内涨超 10% 的占 17%，这部分在第 3 日收盘再买仍可得到其后 16.9% 的涨幅。弱势档持有上限为 3 个交易日。
- **取舍**。
  - 未采用「持仓只数增加、单笔金额不变」：震荡档加一只即占用本金 93%（现 70%），弱势档加一只为 60%（现 40%）；这些因名额被拒的候选在震荡档按当时价格买入，次日平均 −1.12%（收涨 4/23）。
  - 未设「普涨日放行」：震荡档涨幅不低于 2% 的追高在普涨日的 3 日结果按年份为 2023 年 −0.56%、2024 年 +0.77%、2025 年 +0.46%、2026 年 −0.68%；12-01 之后发布时上涨家数占比不低于 70% 的 21 条同类信号，次日收涨 1 条。
  - 未以「板块深度、广度较上一轮未减弱」作为放行条件：被选中的均为新增或加强板块，有上一轮可比的 77 条信号板块涨幅全部不降；板块上涨占比和涨幅中位数在 117 条信号中有 58 条于买入当轮缺失。
- **影响范围**。只影响修订为 `v223-*` 的账户的新开仓。已有持仓、退出规则、档位、名额与资金上限、红灯和日线多头过滤均不变；`v22-freeze-20261127`、`v221-*`、`v222-*` 的事件不带昨收价，行为不变。实盘跟随按模拟周期下单，模拟账户不开仓即不发实盘买单。
- **对历史的影响**。用执行服务器 63 份已发布报告及其冻结输入逐份回放入场检查（每份报告从空账户开始）：`v222-20261214` 下通过入场检查 100 只次，`v223-20261216` 下 63 只次，拒绝 37 只次（弱势档 30 中 13，震荡档 70 中 24），除被拒者外两者完全相同，昨收价缺失 0 次。被拒的 37 只次中有 6 只次当时实际成交：11-27 159805.SZ（已平仓净收益 +2.88%）、11-30 159530.SZ（+0.74%）、11-30 515880.SH（−0.33%）、12-02 515880.SH（−0.04%）、12-08 159325.SZ（−1.28%）、12-15 159039.SZ（持仓中）。
- **入口**。`modules/strategy_hermes/ratchet_v22.py`（`CHASE_GUARD_DEFAULTS`、`chase_gain`、`is_v223`、修订校验）、`modules/strategy_hermes/account_v22.py`（`report` 入场条件、`buy_quote` 成交前复核、`chase_evidence`）、`modules/strategy_hermes/stage2/v22_inputs.py`（`v223-*` 事件带 `prev_close`）、`v22_execution_notices.py` 与 `notifications.py`（撤单和跳过原因文案）、`web/app.js`（原因标签）；测试 `tests/test_v223_chase_guard.py`。
- **验证**。
  - 调测服务器回归（`/opt/workspace/v223-chase-1216`，`47adcdb` 加本次改动）：迁移升级通过；后端 `Ran 1378 tests in 377.074s OK (skipped=11)`；ETF 验收 `OK`；前端 49 项通过、0 项失败。`test_v223_chase_guard.py` 13 项全部通过，其中 `v222 → v223` 待切换启动、盘前切换、重启与拒绝回退一项在隔离 PostgreSQL 上运行。
  - 生产数据回放：上述 63 份报告全部无异常。2026-12-15 14:05 报告加生产库 14:08 的实际报价：`v222-20261214` 下两笔成交的价格、份额、金额和费用与生产实际成交逐项相同（159039.SZ 14,000 份 0.8320832 元，512480.SH 14,400 份 0.8080808 元）；`v223-20261216` 下 159039.SZ 记 `SKIP_CHASE_DAY_GAIN`（当日涨幅 2.72%，上限 2.00%），512480.SH 的成交不变。
  - 生产冻结输入中 `etf_options.products[].quote.prev_close` 自 12-08 起 873 条全部有值；账户报价 `prev_close` 自 12-10 起 19,344 条全部有值。
- **回退**。09:00 盘前切换之前可按发布手册回退镜像并恢复 `MODEL_STRATEGY_REVISION_CONFIG`。切换之后账户修订为 `v223-*`，此前的镜像不认识该系列，不能直接回退；需要放宽或关闭上限时发布新的 `v223-*` 修订（`max_day_gain` 置为 `null` 即不设限）。
- **说明文档**。[现行策略与系统架构](strategy-and-architecture.md)（版本升为 v1.1）、[v2.2 模拟账户](hermes-simulation-v2_2.md)、[项目首页](../README.md)。分析脚本和原始输出留在本机 `ops/overextended-entry-20261216`，未入库。

## 2026-12-15 · 工作台新增「ETF 数据采集」页与日线手动补采（系统架构）

- **原因**。「数据更新与补采」只管个股侧的 11 类数据，「ETF 映射与白名单」只展示映射结果，板块穿透到 ETF 用到的数据入库情况没有地方查看。12-10 至 12-15 ETF 日线大面积缺失期间，页面上看不出来；维护回执只列汇总和前 8 只待补产品。
- **变更**。工作台「系统管理」新增「ETF 数据采集」页（`GET /api/v2/workspace/etf-collection`，[etf_collection.py](../modules/strategy_hermes/etf_collection.py)、[页面](../web/etf-collection.js)），只读已入库数据：
  - 数据集概览 10 行：ETF 日线与除权因子、交易读数（ATR20 与日线过滤）、可开仓池与近 5 日成交额、板块成员、指数权重、ETF 目录与准入、规模与份额、盘中红灯分钟数据、定时维护任务、交易日历，各有“正常／需关注／需处理”状态和判定说明。
  - ETF 逐只明细：20 日窗口覆盖、六种日线状态（区分采集缺口与来源受限）、最新日线与入库时间、实测 ATR20、日线过滤可用性、最近一次采集回执；可按范围和状态筛选并导出。
  - 近 5 个交易日三个维护窗口的执行情况，窗口已过没有任务记录的标为“没有执行”；最近 30 个维护任务的结果摘要。
  - 「补采缺口日线」：`POST /api/v2/workspace/etf-collection/backfill` 向维护队列提交 `operator_history` 任务，由 worker 按 `eod_history` 的规则补采一次，不受窗口时间限制，不做资料与映射维护，不发 QQ。定时窗口内、已有维护任务未完成、当日满 6 次、发布暂停时拒绝。
- **代码**。`maintenance_policy.OPERATOR_MODES`；`MaintenanceQueue.backfill_gate`、`history_backfill` 与 `execute_job` 的手动补采分支；`etf_statistics.stored_rows`（从 `overlay_mapping` 提出，研判与页面共用同一读取）、`listing_date`、`select_targets(stored=)`、`account_products`（原 `_account_products`）。镜像、nginx、验收脚本加入两个新静态文件和前端用例。
- **对交易的影响**。入场、退出规则和参数没有改；`overlay_mapping` 的查询与结果不变。手动补采只写 ETF 日线与除权因子批次，与定时任务写入的内容相同。无数据库迁移。
- **说明文档**：[ETF 资料维护](etf-reference-maintenance.md#工作台etf-数据采集)、[数据更新与补采](data-updates.md)、[现行策略与系统架构](strategy-and-architecture.md)。
- **验证**。提交前把新模块放进与生产 API 相同的镜像、对生产库以只读事务空跑：1,589 只产品，20 日齐全 1,435 只、新上市 8 只、来源少于窗口 1 只、尚无回执的无数据产品 145 只；可开仓池、持仓与待买 427 只中 423 只有实测 ATR20；盘中分钟样本 248/248；响应约 536 KB，映射统计缓存有效时 3.4 秒。调测服务器全量回归：迁移升级通过；1,365 项通过、11 项跳过，用时 385 秒；ETF 验收通过；前端 49 项通过、0 项失败。上线后的页面读数与一次手动补采的回执记录在执行服务器当次发布目录。

## 2026-12-15 · ETF 日线改用 TickFlow，停用 Tushare 逐只日线（数据源与采集）

- **原因**。12-10 产品准入改为按目录和交易所规则表判定后，可开仓白名单从 26 只变为 1,209 只（12-14 起 1,334 只）。ETF 日线仍是 Tushare `fund_daily`、`fund_adj` 逐只请求，每个交易日最多 72 只；排队规则把持仓、待买和整个白名单放在同一档并按“上次采集最早”排序，从未采过的产品永远排在前面。结果是 12-11 起的 5 轮采集全部是首次采集的新代码，持仓的 512480、515880 自 12-10 起没有再刷新，至 12-15 只采过 391 只。12-15 有可执行配对的 148 只 ETF 里只有 2 只 20 日齐全，震荡档日线多头过滤自 12-10 生效以来放行“未知” 27 次、拦截 1 次，ATR 多数使用档位回退值。采集请求本身没有失败。
- **变更**。ETF 日线改取 TickFlow `/v1/klines/batch`（不复权日 K）与 `/v1/klines/ex-factors`，每次请求 200 只，两次请求覆盖一批；05:00 的 `eod_history` 一轮补齐全部目录产品，10:00 和 14:15 只补不完整或失败的产品，不再有名额上限和轮换。前收由前一根收盘价除以当日除权因子、按 0.001 元取整得到；复权因子行改为除权因子的按日累乘值并包含下一交易日。每只产品仍各存一份日线批次和复权批次（`provider=tickflow`，历史版本 `etf-history-v2`，新增 `open_cny`），ATR20、日线多头过滤、成交额统计的读取方只改了来源，公式和时点规则不变。研判对比的 T+1 结果改读同一份日线，不再单独拉取 Tushare 整日日线。维护回执里的历史统计由逐只列出改为一行汇总加前 8 只待补产品。新增运维补采入口 `python -B -m modules.strategy_hermes.stage2.etf_statistics <名称>`。细节见 [ETF 资料维护](etf-reference-maintenance.md#etf-日线与除权因子tickflowetf-history-v2)、[现行策略 4.2 与 5.1](strategy-and-architecture.md)、[研判对比](candidate-validation.md)。
- **数据口径**。已存的 Tushare 日线批次（`etf-history-v1`、`fund_daily_market`）保留但不再被交易路径和研判对比读取，两种来源不混用。月度复盘和 `tools/exit_observation.py` 回看历史时同时读两种批次（12-15 之前只有 Tushare）。
- **对交易的影响**。入场、退出规则和参数都没有改。自首次采集完成后的轮次起，绝大多数候选有实测 ATR20 和 20 日收盘：价格带、硬止损、保本、首次止盈和移动回撤按实测 ATR 计算，不再普遍落到档位回退值；震荡档日线多头过滤对这些候选实际生效，非多头的候选会被跳过。已有持仓沿用开仓时绑定的口径。上市不足 20 个交易日的产品和 TickFlow 不提供日线的产品（约 124 只，主要是 LOF 与联接基金，至今未进入过可执行配对）仍为“未知”并按现行规则放行。
- **未切换**。月度复盘工具对缺口日期的盘后补拉（`tools/monthly_daily.py`）和离线工具 `etf_daily_history.py` 仍使用 Tushare `fund_daily`；个股日线、复权和 LEFT/RIGHT 盘后数据不在本次范围。ETF 目录、指数权重和规模仍来自 Tushare。
- **核对**。用生产库已存的 Tushare 日线与 TickFlow 逐根比对：12,065 根日线的开高低收和成交额全部一致；按新规则推算的前收 12,061 根全部一致，其中 11 次除权事件；165 只 ETF 在相同 20 日窗口上算出的 ATR20 完全相同。提交前把新模块放进生产 worker 容器、用现有密钥空跑一批 200 只（不写库）：195 只就绪、5 只来源无数据（当日上市 1 只、LOF 等 4 只），两次请求加归一化约 5 秒。
- **测试**。`tests/test_etf_statistics.py` 改写为 TickFlow 口径：归一化与前收、上市首日、异常日线、除权因子与累乘行、一批两次请求与按产品入库、新上市产品、窗口与运维补采、单只异常不影响整批、整批无数据按来源故障、失败请求不重发且下一窗口重试、目标选择。`test_candidate_outcomes.py`、`test_rule_engine.py` 改为从按产品存放的日线打标签；`test_etf_maintenance.py` 核对一批一次调用与汇总回执。调测服务器全量回归：迁移升级通过；1,347 项通过、11 项跳过，用时 380 秒；ETF 验收通过；前端 45 项通过、0 项失败。上线后的补采与读数核对记录在执行服务器当次发布目录。

## 2026-12-15 · 实盘记账页自动刷新（前端，待发布）

- **变更**。实盘记账页原先只在进入页面或点击「刷新」时读取一次数据；持仓同步服务每 5–6 秒写入一次快照，页面需切换后才能看到。现在 `web/app.js` 的 `renderTrades` 在页面停留期间自动重新读取 `/trades` 与 `/qmt-sync`：在线或盘中延时每 10 秒一次，休市或未同步每 60 秒一次。弹窗打开、输入框有焦点、标签页在后台时暂停，切回前台立即读取；后台读取失败或 `qmt-sync` 不可用时保留当前页面并重试；保留滚动位置、页签和成交筛选。状态条新增刷新间隔和最近更新时间。后端接口、策略、下单、记账均不变。说明见 [QMT 实盘链路](qmt-live-shm.md#实盘记账中的策略退出指标)。
- **测试**。`tests/test_backtest_trades_ui.mjs` 新增自动刷新用例（10 秒刷新、弹窗暂停且保留草稿、休市 60 秒、读取失败保留页面、离开页面停止），测试环境可注入计时器并在每个用例后停止定时刷新；`tests/test_data_coverage_ui.mjs` 的实盘数字格式用例补上计时器并在渲染后停止刷新。
- **验证**。执行服务器 `node:22-alpine` 跑前端检查：5 个脚本语法检查通过，网页用例 45 项通过、0 项失败。用生产 Web 镜像只读挂载改动后的 `web/` 起临时预览容器，连接生产后端，Edge 无头浏览器实测：每约 10 秒读取一次 `trades` 与 `qmt-sync`，快照时间随之更新，滚动位置保持；录入弹窗打开 22 秒内无读取且输入保留，关闭后恢复；后台标签页 22 秒无读取，切回立即读取；离开页面后不再读取；无脚本错误；1440 与 390 像素宽度状态条显示正常。临时容器已删除。待授权后提交并按发布流程上线。

## 2026-12-14 · 调测服务器回归环境整理（运维与文档）

- **回归脚本纳入仓库**。`deploy/test-rig/ci.sh`、`t.sh` 由原先放在任务目录里的同名脚本整理而来：默认测试 `/opt/workspace/stock-v4-source`，可用 `SRC` 指向其他检出；前端检查补上 `web/etf-mapping.js` 和 `tests/test_etf_mapping_ui.mjs`，与 GitHub 验收一致；加了运行锁。位置和用法见[调测服务器回归](../deploy/README.md#调测服务器回归)。
- **调测服务器整理**。`/opt/workspace` 只保留源码 `stock-v4-source`、回归环境 `ci-rig` 和 `stock-v4-runtime`。22 个 11 月 26 日至 12 月 5 日的旧测试容器和 1 个 11 月 21 日启动的规则预览进程已停用，容器和数据卷保留，重启策略改为 `no`。相关目录和原任务目录 `octop-v221-1208` 移入 `/opt/stock-v4-test-archive-20261214/`，停用清单和恢复方法在其中的 `MANIFEST.txt`。继续运行的是回归用的 `octop221-pg`、`octop221-redis` 和 1Panel 管理的 PostgreSQL、Redis。
- **验证**。在 `93e6869` 上用新脚本跑完整回归：迁移升级通过；全量 1,342 项通过、11 项跳过，用时 379 秒；ETF 验收通过；前端 44 项通过、0 项失败。

## 2026-12-14 · 影子跟单纳入仓库并与正式同版，镜像同步收盘快照；清理旧通道残留

- **影子跟单纳入仓库**。镜像和重置基线两个脚本、四个 systemd 单元原先只存在于执行服务器，现保存为 `tools/live_follow_shadow_mirror.py`、`tools/live_follow_shadow_rebaseline.py`、`deploy/hermes-live-follow-shadow*.service|timer`，示例配置为 `qmt_bridge/live_follow_shadow.example.json`。除下一条的镜像改动和单元描述去掉提交号外，内容与服务器原文件相同。说明见 [QMT 实盘链路 · 影子跟单](qmt-live-shm.md#影子跟单)。
- **镜像同步收盘快照**。镜像原先只复制心跳、实时快照和回执。影子换成带收盘检查的跟单版本后，每天会记 `MISSING_CLOSE_1505`、`NO_CLOSE_SNAPSHOT`，本金基准也只能取开盘快照。现在镜像每秒把 `snapshot/close/*.json` 复制到影子队列（按大小和修改时间跳过未变化的文件），影子与正式使用同一份开盘核对和本金基准。正式队列仍为只读，正式跟单、策略和订单协议不变。
- **影子升级**。影子的 `qmt_bridge/live_follow.py` 由 `75c51cf` 的版本换成与正式相同的版本（含 `c43183c` 的交收、撤单和回执加固），其余四个文件原本一致。旧文件和旧单元备份在执行服务器 `/opt/archive/hermes-live-follow-shadow-pre-a0007ad-20261214/`。
- **旧通道残留**。执行服务器 `/opt/hermes-signal-bridge/qmt_bridge/` 下的 `signal_bridge.py`、`transport.py`（2026-12-05 已从仓库删除的旧通道，无进程使用）已删除；停用的 `hermes-signal-bridge.service` 及其专用 `config.json` 移到 `/opt/archive/hermes-signal-bridge-retired-20261214/`。
- **三端对齐**。本机、调测服务器 `/opt/workspace/stock-v4-source` 和执行服务器 `/opt/stock-v4-source` 对齐到同一提交。调测服务器 `/opt/workspace` 下内容已全部在 `main` 中的 27 个旧检出删除，其余 33 项历史目录移到 `/opt/stock-v4-test-archive-20261214/retired-workspace/`，在用的 4 个目录保留。
- **验证**。`python -B -m unittest tests.test_live_follow_shadow` 4 项通过（收盘快照复制与变更重拷、无收盘目录、回执按已发父单投递）。提交前在执行服务器用临时影子目录空跑新镜像一轮：5 份收盘快照与正式逐字节一致，目录 `root:hermes_shadow 750`、文件 `640`，正式快照目录指纹不变。影子换版后服务正常运行、无异常重启，账本含 `cancel_outbox` 表和 `sellable_from` 列。

## 2026-12-14 · 实盘策略 v1.0 定版（仅文档）

- 把执行服务器 2026-12-14 收盘后的状态定为**实盘 v1.0**：`main@4d65173`，策略修订 `v222-20261214`，止盈止损门限版本 1，`hermes-live-follow` 为 `full_auto`，QMT 下单模型 `HSHM-2.0.4`。策略规则、参数和代码不变。
- [实盘策略 v1.0](strategy-and-architecture.md) 由原「现行策略与系统架构」改题重排：第 1 节改为版本口径和交易流程；新增 5.1 入场条件清单；第 6 节按硬止损、保本、首次止盈减半、移动止盈、时间退出、AI 研判退出、红灯分别写明公式、时点和示例，门限表改用生产版本 1，原 6.5、6.6 的 v2.2.1、v2.2.2 规则并入对应小节，修订差异收在 6.14；新增第 7 节实盘跟随；原第 7–9 节顺延为第 8–10 节。
- 精简：[v2.2 模拟账户](hermes-simulation-v2_2.md)删去与策略文档重复的 v2.2.1、v2.2.2 两节，改为指向 5.1、6.8、6.9、6.14；[QMT 实盘链路](qmt-live-shm.md)去掉 HSHM-2.0.4 的「待发布」「获批后执行」标注；[研判到买卖](hermes-研判到买卖链路.md)和 [README](../README.md) 更新章节引用。
- 「动态利润保护升级」评审稿（提前保本、分段收窄、ATR 自适应三组候选保护线）审核后未立项，文稿删除，未产生代码。2026-12-12 实盘下单审核报告的整改与保留边界见下方 HSHM-2.0.4 条目，报告不存入仓库。
- 核对：执行服务器 API、worker、Web 容器于当日 18:30 重建，`ratchet_v22.py`、`account_v22.py`、`risk_v22.py`、`v22_views.py`、`qmt_position_sync.py`、`stage2/outbox.py`、`web/app.js`、`web/style.css` 以及主机上的 `live_follow.py`、`sync_to_workspace.py` 的 SHA-256 与 `4d65173` 一致；本机 12 月 13、14 日订单链日志的模型版本为 `HSHM-2.0.4`。因此下方 12 月 12 日至 14 日标为「待发布」的同板块开仓限制、HSHM-2.0.4、跟单目标核对和策略退出基础线已在生产版本中。门限表与生产库 `exit_parameter_sets` 版本 1 逐项一致；6.1 的三行示例和 6.3–6.6 的示例价位用 `ratchet_v22.levels/open_position/arm/trailing` 复算，并与生产账户 159207.SZ 持仓保存的各条线一致。纯文档改动，未运行测试套件。
## 2026-12-14 · 实盘记账展示策略退出基础线（调测通过，待发布）

- 在 `055bfa1` 上补齐策略持仓和偏差列表的退出指标。原表只有持仓与账本核对信息。`modules/strategy_hermes/v22_views.py` 补充周期成本和策略状态，`qmt_position_sync.py` 复用跟单目标的周期匹配，`web/app.js` 与 `web/style.css` 展示基础线、采样时间、临近提示与详情。策略参数、信号、下单、成交记账和既有持仓保持原样。见[架构总览](strategy-and-architecture.md)及[指标与回退](qmt-live-shm.md#实盘记账中的策略退出指标)。
- 以北京时间 10:33:33 的 159207.SZ、512690.SH、515880.SH 持仓和策略价格为冻结输入，使用测试账户、合成批次和成交，后两只系数设为 1。SQLite → HTTP → PostgreSQL → 网页回放得到首次止盈价 1.261956、0.498248、0.417736。重复提交新增成交 0 笔。515880.SH 按策略成本 0.404 计算，券商成本单列 0.414。
- Windows 与调测机网页各 44 项通过，Edge 检查 1440 和 390 像素宽度。调测机迁移 1 项、持仓同步 11 项通过，后端回归共 1,338 项，1,327 项通过、11 项跳过。用 `ratchet_v22.on_price` 逐只验证止损、保本激活与保护、首次止盈和移动止盈边界。ETF 专项与全量测试并发时 T26c 未领到任务，改在空闲隔离库串行执行后 38 项连续两轮通过。待授权后提交并按发布流程复核执行环境快照。

## 2026-12-14 · 工作台按开仓冻结系数核对跟单目标（调测通过，待发布）

- 原工作台直接拿模拟份额与实持比较。以 09:38:14 的 159207.SZ 为例，模拟 9,400 份，开仓系数 1.5284058，向下取整到 100 份后目标为 14,300 份，与实持一致。原页面误报差额 −4,900 份。
- `qmt_bridge/sync_to_workspace.py` 只读提取仍持仓或有在途父单的周期系数。`modules/strategy_hermes/workspace_web.py` 和 `qmt_position_sync.py` 接收并按周期、标的换算。`web/app.js` 同时显示模拟份额、冻结系数和跟单目标。缺少可信目标时显示待核对，保留独立账本差异。跟单服务和订单协议保持原样。详见[架构总览](strategy-and-architecture.md)及[同步顺序与回退](qmt-live-shm.md#工作台跟单目标核对)。
- 在 6c45b16 上调测。隔离 PostgreSQL 迁移 1 项通过，后端 1,328 项中跳过 11 项、其余通过，ETF 验收 38 项、网页 42 项通过。完善测试建表和交易日历后复测同步与接口 16 项通过。用上述冻结份额、系数和合成成交记录回放 SQLite → HTTP → PostgreSQL，重复提交仅记账一次，三方均为 14,300 份。待收盘授权后发布并复核生产新快照。

## 2026-12-13 · 大板块产业归属扩容、过期/非准入待补清理与「ETF 映射与白名单」硬门槛降噪

- **阶段**：已于 2026-12-13 13:57 正式发布到执行服务器（`36.134.112.19`）。应用 `7c534cd`（[构建 49070921090](https://github.com/NAXI947/stock_rebuild/actions/runs/49070921090)，[审批 49073670416](https://github.com/NAXI947/stock_rebuild/actions/runs/49073670416)，发布记录 `4f7302f6…`，backend `sha256:99268be5…`，web `sha256:9c000e10…`，迁移仍为 `0030`）。已在生产容器内发布 `candidate-pool-d4-20261213`（`taxonomy-6ab284464a2a6ae5ff14ed115704bb09`，45 配对 / 15 板块）并执行 `reference_pending_container_script` 清理（最终生效映射 `maintained-4229adf9d0d0b7b745ba7468a6df11b8`），线上 HTTP 全链路验收通过且模拟账户基线（现金 `38,300.71` 元、持仓 `159207.SZ`、委托 `61`、成交 `49`）保持一致。本机、调测服务器（`/opt/workspace/stock-v4-source`）与执行服务器（`/opt/stock-v4-source`）三端对齐。
- **起因**：工作台「ETF 映射与白名单」上线后，生产环境显示 42 项 `HIGH` 人工核验待办，其中包含三类系统硬门槛下无需人工干预的噪声，以及 7 个真实行业大板块尚缺官方编制方案登记：
  1. 已通过 `etf_taxonomy` 开放的大板块（如 `算力`、`芯片`、`锂电池`）仍因其他跨行业指数重合 ≥15% 被重复标红；`<500 万` 低成交额标的、状态/宽基板块标签（`超跌`、`并购重组`、`股权转让`、`外贸`、`华为概念`、`科创板`）及已审阅无同口径行业 ETF 的跨行业板块（`核电`、`商业航天`、`数字经济`）亦计入 `HIGH` 待办。
  2. `reference_maintenance.pending` 中积压了 8 条早于最新已核验 `aum_as_of=2026-12-10` 的历史规模失败项、2 条非准入债券/港股指数（`H00140.CSI`、`930840.CSI`）以及 12 月 10 日 Tushare 权重规则上线前留存的 6 只已达 100% 权重和但仍标 `complete=False` 的国证指数。
  3. 实盘桥接 `sync_to_workspace.py` 按 `live_follow.sqlite` 活跃周期动态并入 `allowed_etfs`，仅配置 `10` 只且无活跃持仓/非策略持仓冲突时无需报 `HIGH`。
- **变更**：
  - **大板块产业归属清单 `tools/etf-taxonomy-d4-20261213.json`（`candidate-pool-d4-20261213`）**：完整保留原 `candidate-pool-d3-20261124` 的 23 条归属及原 `available_at`/`evidence_refs`，逐条核验中证官网（`oss-ch.csindex.com.cn`）与国证官网（`cnindex.com.cn`）官方中文编制方案 PDF 及 SHA-256，新增 22 条归属（合计 45 条 / 15 个大板块），涵盖 7 个未归属行业大板块（`医药`、`医疗器械`、`人工智能`、`电力`、`化工`、`基础建设`、`农业`）及 4 个已开放大板块旗舰指数扩容（`芯片` `980017.SZ`、`锂电池` `930997.CSI`、`机器人概念` `H30590.CSI`、`AI应用` `H30202.CSI`）。
  - **离线清理与权重调度守卫**：`modules/strategy_hermes/stage2/mapping_maintenance.py` 的 `_weight_targets` 跳过已由产品规则明确拒绝且未持仓的非债券指数；新增 `tools/clean_reference_pending.py` 与 `tools/reference_pending_container_script.py`，在不发外部请求的前提下清理已被更新 `aum_as_of` 覆盖的历史 `aum` 待补、清理非准入指数待补，并将存量权重和在 `100%±0.5%` 内的指数离线重判为 `complete=True`、`completeness_basis='TUSHARE_INDEX_WEIGHT'`。
  - **工作台概览与前端降噪**：`modules/strategy_hermes/etf_mapping_overview.py` 对大板块阻塞候选先做近 5 日均额 `≥500 万` 过滤与中文指数名称兜底（避免 `（—）`），对已 `ENTRY_READY` 板块、非行业/宽基标签及已审阅跨行业板块写入 `governance_note` 并从 `HIGH` 移出，过滤过期 `aum` 与非准入 `weights` 待补，且仅在 `active_missing_qmt > 0`、`non_strategy_overlap > 0` 或存在 `QMT_NOT_ADMITTED` 时生成 `QMT_WHITELIST_SCOPE_DIFF` `HIGH` 告警；`web/etf-mapping.js` 干净展示 `governance_note`（无内联 `style`）。
- **入口**：`tools/etf-taxonomy-d4-20261213.json`、`tools/clean_reference_pending.py`、`tools/reference_pending_container_script.py`、`modules/strategy_hermes/stage2/mapping_maintenance.py`、`modules/strategy_hermes/etf_mapping_overview.py`、`web/etf-mapping.js`；测试 `tests/test_clean_reference_pending.py`、`tests/test_etf_mapping_overview.py`、`tests/test_etf_mapping_ui.mjs`。
- **调测机真实快照验证（`stock-v4:test:etf-verify-20261213`）**：
  - `tools.publish_etf_taxonomy`（`--dry-run` → `DRY_OK`，发布 → `PUBLISHED`，`taxonomy-6ab284464a2a6ae5ff14ed115704bb09`，`45` 配对 / `15` 板块）。
  - `tools.clean_reference_pending`（`--dry-run` → `DRY_OK`，发布 → `PUBLISHED`，`maintained-65e30f0897e127b357babe02bc43ec9f`）：清理 8 条历史 `aum`、2 条非准入权重（`930840.CSI`、`H00140.CSI`），离线补齐 7 个满额指数权重（`399266.SZ`、`399275.SZ`、`399389.SZ`、`930840.CSI`、`980017.SZ`、`980022.SZ`、`980092.SZ`），`weights.complete` 由 `121/128` 升至 `128/128`（`partial: 7 → 0`）。
  - 全量概览对比：可开仓 ETF 由 `273` 增至 `290`；可开仓板块由 `36` 增至 `43`（7 个行业大板块全部转为 `ENTRY_READY`：`人工智能` 22、`医药` 12、`电力` 10、`化工` 9、`农业` 6、`医疗器械` 4、`基础建设` 1；另 `芯片` 20→24、`机器人概念` 7→17、`AI应用` 9→13、`锂电池` 10→11）；`HIGH` 人工待办由原生产 `42`（降噪后 `14`）降至 `2`（仅余真实成员异常 `members:kaipanla:801909` 与 `members:kaipanla:803041`）。
- **说明文档**：[ETF 资料维护](etf-reference-maintenance.md)、[大板块产业归属登记](etf-taxonomy-registration.md)。
- **待办**：用户确认后推送 `main` 触发构建，在执行服务器容器内依次执行 `etf_taxonomy_container_script` 与 `reference_pending_container_script` 发布并部署新版页面。

## 2026-12-12 · 实盘桥接 HSHM-2.0.4（开发验证，待批准发布）

- 针对 515880.SH 的旧仓可卖额度与撤单异常，执行端 `qmt_bridge/live_follow.py` 校验批次及父单，冻结本链可卖日，未终结撤单落盘失败按原文补发。坏回执逐件隔离，Redis 读取失败仍处理超时撤单。新增收盘缺失、前收过旧和未完成退出次数耗尽的日志告警。模拟账户交易规则、T9 放行规则和行情采集保持原样。`modules/strategy_hermes/stage2/outbox.py` 让持仓与收益投影携带同一交易日历。
- `qmt_bridge/pending_relay.py` 核对查询健康度，转发已有撤单后每隔至少 20 交易秒按柜台状态最多补撤两次。`qmt_bridge/shm_reader_model.py` 的两层去重均识别尝试号，保留实时 ContextInfo，日志补行号。未形成终态的旧指令和持仓须在切换时逐项核对。
- Windows 桥接与对账 pytest 104 项通过，另 3 个子测试通过。调测机专项 unittest 共 189 项，跳过 10 个 Windows 用例，其余通过。12 月 8–11 日 17 个正式父单的 51 份回执去账户别名后在临时账本回放两遍，每轮均匹配 17 笔，未结 0，净余 14,300 份。使用 12 月 10 日模拟批次、实际缩放系数和 11:04:39 持仓帧回放，待退出等待、注入提前关闭时当日拦卖。次日 09:30:00 无冻结帧允许退出，已有父单后 09:30:05 不重报。实际柜台撤单和新版 INIT 留待批准实装后核验。
- 回放 12 月 11 日 09:30:10–09:31:20 原始 Q02 帧，使用临时 SQLite 与内存发布器，515880.SH 原委托持续为 50。09:30:11 首撤，09:30:35 和 09:30:55 分别产生第 1、2 次补撤，之后仅一条耗尽告警。若在没有本链在途记录时孤立使用 09:30:05 帧，旧委托已冻结 43,400，算法仍按账户剩余可卖量 100 份封顶。切换时必须保留父单和在途状态。
- [架构总览](strategy-and-architecture.md)、[升级、数据库兼容、已知风险与回退](qmt-live-shm.md)、[Windows 安装说明](../deploy/windows/README-安装说明.md)。上线前核实当前在途与备份，旧版不消费新增撤单表，回退前先排空。

## 2026-12-12 · v2.2 模拟账户同板块开仓限制（待发布）

- 12 月 9 日同一份报告在 `kaipanla:801657` 同时生成两笔模拟买单。原逻辑按 ETF 代码去重，同板块可按提交顺序同时预占资金。本次在 `modules/strategy_hermes/account_v22.py` 的 `report` 中按暴露度、成交额和代码取每板块第一名，`allocate` 在建单前排除已有持仓或待买的板块。首选落选或撤单后不替补。
- 仅影响本版本新处理的模拟报告、排队建单和冻结回放。存量持仓、已发订单及退出规则保留。沿用原审计，无数据库迁移、无配置开关。独立跟单服务沿用模拟成交目标。回退按发布流程恢复原代码版本。
- 调测机用 12 月 9 日报告原顺序和订单候选，在空模拟账户分别复核三档市场状态。旧版均建两单，新版均只建 `159050.SZ`，`158037.SZ` 只记审计。新增用例见 `tests/test_engine_v22.py`。
- 验收通过。调测机按 CI 环境运行 `python -B -m unittest discover -s tests -v` 共 1304 项，1293 通过，11 跳过。其中迁移用例单独在空库通过，Windows 专属 10 项在本机 `python -B -m unittest discover -s tests -p test_shm_reader_model.py -q` 中通过。另有 `PYTHONPATH=tests python -B -m unittest tools.etf_v32_acceptance -q` 38 项、前端 41 项及 `python -B -m modules.strategy_hermes.runtime smoke --offline` 通过。待提交、构建与发布。
- 说明见[策略与架构](strategy-and-architecture.md)、[模拟账户](hermes-simulation-v2_2.md)、[研判到买卖链路](hermes-研判到买卖链路.md)。

## 2026-12-12 · 工作台新增「ETF 映射与白名单」可视化统计、重点人工核验标记与 CSV 导出专页

- **阶段**：已于 2026-12-12 14:27 发布到执行服务器。应用 `fa240f8`（[构建 48940288376](https://github.com/NAXI947/stock_rebuild/actions/runs/48940288376)，[审批 48941022316](https://github.com/NAXI947/stock_rebuild/actions/runs/48941022316)，发布记录 `22aea28f…`，backend `sha256:d5e271ca…`，web `sha256:0f645c8e…`，迁移仍为 `0030`）。本机、调测服务器（`/opt/workspace/stock-v4-source`）与执行服务器（`/opt/stock-v4-source`）三端对齐。
- **起因**：工作台此前仅在单份研判报告详情展示当轮涉及板块的穿透结果，缺少全局视图核查：哪些 ETF 在策略准入白名单及 QMT 实盘 `allowed_etfs`、哪些板块已完成穿透、哪些大板块（≥300 成员）或持久失败维护项需要人工介入处理。
- **变更**：
  - 后端新增只读汇总与导出模块 `modules/strategy_hermes/etf_mapping_overview.py`（`read_overview`、`export_dataset`），在 `workspace_web.py` 注册 `GET /api/v2/workspace/etf-mapping` 与 `GET /api/v2/workspace/etf-mapping/export?dataset=manual_actions|sectors|whitelist|qmt_whitelist` 及静态资源 `/etf-mapping.js`、`/etf-mapping.css`；采用倒排索引加速板块—指数交集判定，并按映射版本/行情批次/快照版本缓存，零外部回源、无数据库迁移。
  - 前端在「系统管理」导航新增「ETF 映射与白名单」专页（`web/etf-mapping.js`、`web/etf-mapping.css`、`web/index.html`、`web/app.js`），严格遵循无内联 `style` CSP 约束，使用纯 SVG 渲染 4 张环形仪表盘、6 级白名单转化漏斗图、未准入/受限原因分布图、板块穿透五态比例条与分布图、人工核验待办分类图；对产品规则待复核、QMT 活跃持仓/白名单冲突、大板块待登记产业归属、维护超 4 次重试上限等重点人工核验项进行置顶警示与行级高亮，并提供 4 类 UTF-8 BOM CSV 明细一键下载。
  - 同步更新 `Dockerfile`、`web/Dockerfile`、`web/nginx.conf` 与 `.github/workflows/verify-build.yml`。
- **影响范围**：仅新增只读管理视图与导出接口，无数据库迁移，不改变研判、准入、模拟或实盘交易逻辑。
- **入口**：`modules/strategy_hermes/etf_mapping_overview.py`、`modules/strategy_hermes/workspace_web.py`、`web/etf-mapping.js`、`web/etf-mapping.css`、`web/index.html`、`web/app.js`；测试 `tests/test_etf_mapping_overview.py`、`tests/test_etf_mapping_ui.mjs`。
- **验证**：
  - 本地与 `node:22-alpine` 容器：`node --check` 与前端单测 `41/41` 全部通过（含 `test_etf_mapping_ui.mjs` 零内联 style CSP 断言与 CSV 下载校验）。
  - 调测机隔离库容器（`octop221-backend:prod-efc0e3e`）：`test_etf_mapping_overview.py`（1/1 OK）、`test_etf_maintenance.py`（13/13 OK）、`runtime smoke --offline`（`OK`）；`test_workspace_web.py` 22/23 通过（仅 `test_secondary_views_are_authenticated_and_have_no_synthetic_data` 因共享测试库已有 `2026-11-12` 历史覆盖行未清而报 `['2026-11-12'] != []`）。
  - 生产库 `36.134.112.19` 只读内存导入核验：`cold_ms=1704.5ms`、`cached_ms=125.4ms`、JSON `915.8 KB`，准确返回 1,495 只 ETF（1,209 准入 / 273 动态可开仓 / 10 QMT 白名单）、93 板块（36 可开仓 / 24 大板块存在高重合待登记归属）、52 项人工核验/待补（42 HIGH / 10 MEDIUM），4 类导出行数 52 / 93 / 1,495 / 11。
  - `nginx -t` 校验通过（`syntax is ok` / `test is successful`）。
- **说明文档**：[ETF 资料维护](etf-reference-maintenance.md)、[现行策略与系统架构](strategy-and-architecture.md)。
- **待办**：用户确认后推送 `main` 触发镜像构建并按 [发布手册](../deploy/README.md) 发布生产容器。

## 2026-12-12 · OCTOP v2.2.2（`v222-*`）：尾盘护盘修复消解 `weak_days`

- **阶段**：已于 2026-12-12 12:24 发布到执行服务器。应用 `7d31deb`（[构建 48927553645](https://github.com/NAXI947/stock_rebuild/actions/runs/48927553645)，[审批 48928350715](https://github.com/NAXI947/stock_rebuild/actions/runs/48928350715)，发布记录 `83320aed…`，backend `sha256:243222ce…`，web `sha256:2e5fbcc3…`，迁移仍为 `0030`）。部署环境 `.env` 的 `MODEL_STRATEGY_REVISION_CONFIG` 已更新为极简 `v222-20261214` 并完成容器重建与 `smoke` 验收，worker 以“待切换”态运行：账户 `config/body` 与在途持仓 `159207.SZ`（9,400 股，现金 `38,300.71` 元）保持 `v221-20261210` 隔离，预计 `2026-12-14 09:00` 盘前自动写入 `revision:2026-12-14:v222-20261214` 事件生效。本机、调测服务器（`/opt/workspace/stock-v4-source`）与执行服务器（`/opt/stock-v4-source`）三端对齐。
- **起因**：弱势期上午板块多次转弱、尾盘主力护盘拉升后，`weak_days` 仍保留，次日再弱即触发 `AI_WEAK_CROSS_DAY_2` 清仓，轮动快于大盘节奏。
- **取舍**：四区间真实事件流消融中，早中盘屏蔽转弱并推迟到 `14:05/14:30` 确认、普跌相对抗跌豁免、弱市早中盘禁买三项在无护盘阴跌和全周期区间净负贡献或零触发，已全部放弃；仅保留消解 `weak_days` 一项。
- **变更**：新增修订 `v222-YYYYMMDD`，结构 `{id, fallback_atr, sys_risk, weak_policy}`，`weak_policy={late_repair_slots:["14:05","14:30"], repair_requires_vwap_and_prev_close:true}`。`v222-*` 持仓在 `14:05/14:30` 板块为非重复 `MAINTAIN`、`weak_days` 非空、有效报价（与转弱确认同一时效校验）同时 `price ≥ VWAP` 且 `price ≥ prev_close` 时清空 `weak_days` 并记 `WEAK_CLEARED_LATE_REPAIR`。转弱计数时点、2 个弱日清仓、价格兜底、红灯覆盖层均与 `v221-*` 相同；`ratchet_v22.is_v221` 对 `v222-*` 为真，升级路径新增 `v221-* → v222-*` 与 `v222-* → 较晚 v222-*`。
- **首弱减半边界**：`pos.reduced` 在任一减仓成交后永久为真。已首弱减半的持仓经修复清零后，次日再弱仅重新计 `weak_days=1`，不再次减半，第二个不同弱日才清仓（单测锁定）。
- **影响范围**：仅 `v222-*` 账户内新开仓持仓；`v22-freeze-20261127` 与 `v221-*` 行为不变。
- **入口**：`modules/strategy_hermes/ratchet_v22.py`、`modules/strategy_hermes/account_v22.py`；测试 `tests/test_v222_weak_policy.py`。
- **验证**：
  - 调测服务器隔离 CI（`/opt/workspace/octop-v221-1208/v222-weak-1211`）：迁移 `OK`、后端 `Ran 1298 tests in 385.164s OK (skipped=11)`（含 `test_v222_weak_policy.py` 4/4 与 `v22_replay_golden_40ea665.json` 逐字段比对）、ETF v3.2 验收 `OK`、前端 `39/39`（`fail=0`）。
  - 四区间真实事件流回放（执行机 53 份已提交报告的精确事件流，50,000 元 NET，真实 `v222-20261214` 与 `v221-20261210` 对比）：Window A（12-08～12-11）`-994.17`（`-1.99%`，MaxDD `2.53%`，15 笔/费 75 元）对 `v221` `-1,073.96`（`-2.15%`，`2.63%`）；Window B（12-01～12-07）`-313.46`（`-0.63%`，`1.67%`，16 笔/费 80 元）与 `v221` 完全一致；Window C（11-25～12-11）`+846.66`（`+1.69%`，`2.84%`，41 笔/费 205 元）对 `v221` `+766.87`（`+1.53%`，`2.86%`）；Window D（构造的 5 日单边阴跌）`-571.55`（`-1.14%`，`1.14%`，9 笔/费 45 元）与 `v221` 完全一致。
  - 同一事件流下 `v22-freeze-20261127` 与 `v221-20261210` 的最终账户状态 SHA-256 在改动前后逐位相同（四区间共 8 个哈希）。
- **说明文档**：[现行策略与系统架构](strategy-and-architecture.md)、[v2.2 模拟账户](hermes-simulation-v2_2.md)。
- **待办**：2026-12-14 09:00 盘前核对 `revision:2026-12-14:v222-20261214` 切换事件与 `revision_history` 落库。

## 2026-12-11 · 消除薄盘口（卖一深度不足）QQ 通知与复核标签的金额歧义

- **阶段**：已于 2026-12-11 16:12 发布到执行服务器。应用 `da9ca10`（[构建 48738663668](https://github.com/NAXI947/stock_rebuild/actions/runs/48738663668)，[审批 48742152639](https://github.com/NAXI947/stock_rebuild/actions/runs/48742152639)，发布记录 `ae32d4f4…`，backend `sha256:f04e39a9…`，web `sha256:a8dec864…`，迁移仍为 `0030`；同镜像一并上线 `80b66f3` 的 `qmt_position_sync` 后端 5 位成交时间兼容与单笔异常隔离）。本机、调测服务器（`/opt/workspace/stock-v4-source`）与执行服务器（`/opt/stock-v4-source`）三端对齐。
- **起因（12-11 13:09:06 `517900.SH` 撤单回执）**：震荡档预占 `11,666.66` 元后，卖一 `1.640` 元仅 41 手（`6,724.00` 元），首次加 3 次复查均低于 `20,000` 元，按 `SKIP_THIN_BOOK / ASK_DEPTH_TOO_LOW` 撤单。旧文案“卖一挂单金额 6724.00 元低于 20,000 元｜释放预占 11,666.66 元”未说明前者是交易所盘口对手盘厚度、后者是流动性门槛，易误读为档位资金限制。
- **变更后**：`v22_execution_notices.py` 撤单原因改为“盘口卖一总挂单 X 元低于流动性门槛 20,000 元”（千分位、两位小数），买入成交回执同步改为“盘口卖一总挂单 X 元”；`notifications.py` 的 `ASK_DEPTH_TOO_LOW` 等待标签改为“盘口卖一总挂单低于流动性门槛20,000元，等待盘口复核”。撮合公式、阈值、数据结构和历史回放不变。
- **入口**：`modules/strategy_hermes/stage2/v22_execution_notices.py`、`modules/strategy_hermes/stage2/notifications.py`；测试 `tests/test_v22_execution_notices.py`（新增 `test_ask_depth_cancellation_wait_label_and_fill_wording`）。
- **验证**：调测服务器隔离 CI 镜像：迁移 `OK`、后端 `Ran 1294 tests in 430.003s` 全部通过（`OK (skipped=11)`）、ETF v3.2 验收 `OK`、前端 39/39（`fail=0`）；定向 `test_v22_execution_notices.py` 5 项 `OK`（含新增用例）。
- **说明文档**：[v2.2 模拟账户](hermes-simulation-v2_2.md)、[QQ 消息模板](qq-message-templates.md)、[现行策略与系统架构](strategy-and-architecture.md)。

## 2026-12-11 · QMT 模型 `HSHM-2.0.3` 实时 `ContextInfo` 栈绑定撤单修复与 `status.json` 写锁重试

- **阶段**：已于 2026-12-11 收盘后推送 main，本机、调测服务器（`/opt/workspace/stock-v4-source`）与执行服务器（`/opt/stock-v4-source`）三端对齐同一提交；本机中继空闲进程已刷新待下次连接加载新代码，QMT 下单模型待下次开盘前粘贴更新为 `HSHM-2.0.3`（实盘模式）。
- **起因（12-11 13:00:00 实盘撤单日志复核）**：`HSHM-2.0.2` 于 `13:00:00` 携带 `sysid=114311` 触发 `cancel()` 时仍抛 `QMT_CANCEL_SKIP reason=ERROR_AttributeError` 并立即移出 `_cancels`。核对 QMT `se_base.dll` 与 `_PyContextInfo.py` 确认：`cancel`/`can_cancel_order`/`get_trade_detail_data` 在 C++ 侧沿调用栈 `f_back` 扫描 `f_locals` 中的实时 `__PyContext` 对象，而 `_tick(*args)` 将回调 `ContextInfo` 裹在 `args` 元组中，导致栈上无直接局部变量且沿用 `init()` 退出后已置空的旧 `_CTX`。另 `pending_relay._write_status` 在控制台并发读 `relay\status.json` 时偶发 `PermissionError: [WinError 5]`。
- **变更后**：
  - `qmt_bridge/shm_reader_model.py`（`HSHM-2.0.3`，纯 ASCII）：`_tick(ContextInfo=None, ...)` → `_handle(ContextInfo, ...)` → `_order(ContextInfo, ...)` / `_try_cancel(ContextInfo, ...)` / `_find_order(ContextInfo, ...)` 全链路显式传递 `ContextInfo` 作为顶层局部变量并刷新 `_CTX`；`cancel()` 抛异常或返回 `False` 时保留在 `_cancels` 内按 `CANCEL_RETRY_SECONDS` 重试，并由实时 `handlebar(ContextInfo)`（`is_last_bar()`）兜底执行；兼容无 `WinDLL` 的 Linux 环境导入以便 CI 跨平台运行栈绑定单测。
  - `qmt_bridge/pending_relay.py`：`_write_status` 改用 PID 临时文件并重试 `PermissionError` 3 次，消除并发读取 `WinError 5` 噪声。
- **入口**：`qmt_bridge/shm_reader_model.py`、`qmt_bridge/pending_relay.py`；测试 `tests/test_shm_reader_model.py`（新增 `ContextLifecycleTests`）、`tests/test_pending_relay.py`。
- **验证**：本机隔离单测 61 项全部通过（`OK`）；调测服务器 `/opt/workspace/octop-v221-1208/cancel-ctx-1211` 定向 64 项（跳过 10）`OK`；全量镜像 CI：迁移 `OK`、后端 `Ran 1293 tests in 428.842s` 全部通过（`OK (skipped=11)`）、ETF v3.2 验收 `OK`、前端 39/39（`fail=0`）。
- **说明文档**：[QMT 实盘链路](qmt-live-shm.md)、[现行策略与系统架构](strategy-and-architecture.md)。

## 2026-12-11 · 实盘链路：修复 QMT 撤单查询异常、清仓卖单实时阶梯追单与解冻等待、券商端手工撤单自动锁定及外部平仓同步

- **阶段**：已于 2026-12-11 午盘休市窗口推送 main，本机、调测服务器（/opt/workspace/stock-v4-source）与执行服务器（/opt/stock-v4-source）三端对齐同一提交；执行服务器 `hermes-live-follow`、`hermes-live-follow-rebase` 与 `hermes-live-follow-shadow` 已同步更新并重启；本机待 13:00 开盘前在 QMT 粘贴更新 `SHM_READER_MODEL`（`HSHM-2.0.2`）并重连控制台。
- **起因（12-11 早盘 `515880.SH` 实盘现场）**：① 模拟周期处于 `WAIT_EXIT` 时 `live_follow` 在 `09:30:00` 提前触发 `CLOSE_ALL`，取昨日参考价算得地板 `0.402` 并锁死不随盘口下调，早盘实际低开至 `0.391~0.392` 导致挂单无法成交；② 服务器 8 秒超时发出 `CANCEL`，但 QMT 下单模型内调用 `get_trade_detail_data` 连续抛 `QUERY_AttributeError`（且 `pending_relay` 正则将 `CANCEL_SKIP` 误匹配为 `CANCEL`），自动撤单失效；③ `09:42:51` 人工在券商 APP 撤单后，`live_follow` 未区分外部人工撤单与系统超时撤单，趁持仓快照尚未解冻在 `09:42:53` 按 `sellable=100` 重报了 `100` 股 @ `0.402` 碎单。
- **变更后**：
  - `qmt_bridge/pending_relay.py` 与 `qmt_bridge/shm_reader_model.py`（`HSHM-2.0.2`，纯 ASCII）：修正 `CANCEL_SKIP` 正则顺序；`pending_relay` 从 `HERMES_POS` 帧记录柜台 `sysid` 并在共享内存 `CANCEL`（含事后补发）中直接携带，`HSHM-2.0.2` 拿到 `sysid` 直接调用 `cancel()`，绕开下单模型内 `get_trade_detail_data` 异常；无服务器撤单或距撤单超 45 秒的撤成回执标记 `reason_code="EXTERNAL_CANCEL"`。
  - `qmt_bridge/live_follow.py`：模拟 `WAIT_EXIT` 期间记 `SIM_WAIT_EXIT` 等待模拟成交 `CLOSED` 后再触发 `CLOSE_ALL`；`CLOSE_ALL` 首次取实时快照市值均价与模拟价较小值、重报跟随实时快照均价并每次递减 `0.5%` 地板（`0.980 -> 0.975 -> ...`，下限 `0.90`）；撤单重报前若快照早于前单终结时刻或仍在 15 秒解冻窗口且可卖不足则等待（`WAIT_UNFREEZE`），避免报出碎单；识别 `EXTERNAL_CANCEL` 写入 `manual_lock`（`MANUAL_INTERVENTION`），当日暂停该标的自动下单；锁定或退出中周期检测到快照内非本链路外部手工 `SELL` 成交时幂等核销 `live_cycle.owned`（`EXTERNAL_SELL_SYNC` / `external_fill`），核销至 0 自动解锁。
  - `tools/live_follow_rebase.py` 与 `qmt_bridge/relay_control.py`：对账纳入 `external_fill`；即使当日开盘核对已通过，存在 `manual_lock` 时也可通过「一键对账」确认解除（记 `MANUAL_LOCK_CLEARED`）；控制台补充中文状态提示。
  - `tests/test_shm_reader_model.py` 与 `tests/test_shm_roundtrip.py`：共享内存测试段名改为按 PID 隔离，杜绝本机测试触碰现役 `hermes_signal_v2` 段。
- **入口**：`qmt_bridge/live_follow.py`、`qmt_bridge/pending_relay.py`、`qmt_bridge/shm_reader_model.py`、`qmt_bridge/shm_protocol.py`、`qmt_bridge/relay_control.py`、`tools/live_follow_rebase.py`；测试 `tests/test_live_follow.py`、`tests/test_pending_relay.py`、`tests/test_shm_reader_model.py`、`tests/test_shm_roundtrip.py`、`tests/test_live_follow_rebase.py`。
- **验证**：本机隔离单测 57 项 OK + `test_shm_roundtrip.py` 4 项 OK；调测服务器 CI 容器迁移 OK、全量 1289 项中 1288 项通过（跳过 11 项；推送对齐 Git LF 检出后在 `/opt/workspace/stock-v4-source` 复测 `test_native_configuration` + 实盘链路单测全部 OK）、`test_live_follow_rebase.py` 16 项 OK、12/11 `515880.SH` 全链路回放 OK、ETF v3.2 验收 OK、前端 39/39 OK。
- **说明文档**：[QMT 实盘链路](qmt-live-shm.md)、[现行策略与系统架构](strategy-and-architecture.md)。
- **待办（午盘休市通知后执行）**：① 提交并推送 GitHub `main`；② 执行服务器更新 `/opt/hermes-signal-bridge/qmt_bridge/` 与 `/opt/hermes-live-follow-rebase/live_follow_rebase.py` 并重启 `hermes-live-follow`、`hermes-live-follow-rebase`；③ 本机控制台先断开重启中继，并在 QMT 模型编辑器粘贴更新 `SHM_READER_MODEL`（`HSHM-2.0.2`，确认实盘模式）。

## 2026-12-11 · 修复 QMT 早盘 5 位成交时间导致实盘记账 400 漏记，并补同步收盘快照成交

- **阶段**：宿主机 `hermes-qmt-position-sync`（`/opt/hermes-signal-bridge/sync_to_workspace.py`，原文件备份为 `.bak-20261211`）已于 2026-12-11 09:08 热更并重启，完成 12-09、12-10 共 14 笔成交回填；后端、本机上传器与 QMT 只读模型的代码改动已提交仓库，容器镜像待非交易时段按发布手册发布，QMT 模型待下次粘贴更新。
- **起因**：QMT `m_strTradeTime` 在 10:00 前返回 5 位（如 `93009`）。后端 `_normalize_deal_time` 只接受 6 位，抛 `ValueError`，接口返回 400。快照已先提交、成交循环中断：12-09 起累计约 5.4 万次 400，12-09 漏 3 笔早盘卖出，12-10 的 11 笔全部漏记。当日实时快照不含前几日成交，同步恢复后也无法自愈。「实盘记账」5 只策略 ETF 全部显示 `LEDGER_DIFF`。实盘下单链路（`live_follow`）账本不受影响。
- **变更后**：
  - 中继 `sync_to_workspace.py`：推送前把 5 位成交时间补成 6 位；启动后按 `--backfill-close-days`（默认 7，0 为关闭）回放 `snapshot/close/*.json` 中有成交的快照，非 200 时下一轮重试；成交按 `request_id` 幂等，旧 `snapshot_at` 不覆盖最新持仓。
  - 后端 `qmt_position_sync._normalize_deal_time` 兼容 5 位时间；`ingest_snapshot` 对单笔成交做异常隔离，非法成交计入返回值 `deals_invalid`，不再中断同快照其他成交。
  - 本机 `tools/qmt_pos_sftp_sync.py` 与 `qmt_position_readonly_model.py`（纯 ASCII）上传前同样补零。
- **入口**：`qmt_bridge/sync_to_workspace.py`、`modules/strategy_hermes/qmt_position_sync.py`、`tools/qmt_pos_sftp_sync.py`、`qmt_bridge/qmt_position_readonly_model.py`；测试 `tests/test_qmt_position_sync.py`、`tests/test_sync_to_workspace.py`。
- **验证**：线上回填日志 12-09 记 3 笔、12-10 记 11 笔，均 200；对账视图 `ledger_diff_count=0`、`incomplete_count=0`，`actual_trades` 共 22 笔，各标的 QMT 与账本股数差为 0。本机 56 项（含 live_follow、pending_relay、shm）OK；调测服务器隔离 PostgreSQL：迁移 OK，`test_qmt_position_sync`、`test_sync_to_workspace`、`test_workspace_web` OK。
- **说明文档**：[QMT 实盘链路](qmt-live-shm.md)、[现行策略与系统架构](strategy-and-architecture.md)。
- **待办**：容器镜像已随 `da9ca10` 发布；QMT 只读模型重新粘贴；「目标偏差」未按实盘系数 k 换算，未在本次处理。

## 2026-12-10 · 指数权重以 Tushare 为唯一来源；目录无指数行不再“待人工整理”；规模采集部分行不再按失败重试

- **阶段**：已于 2026-12-10 22:12 发布到执行服务器。应用 `e7c9ba9`（[构建 48561305728](https://github.com/NAXI947/stock_rebuild/actions/runs/48561305728)，[审批 48563503734](https://github.com/NAXI947/stock_rebuild/actions/runs/48563503734)，发布记录 `0e685d60…`，backend `sha256:2308e88b…`，web `sha256:9c36334a…`，迁移仍为 `0030`）。生产映射里 7 个 `SOURCE_WEIGHTS_UNVERIFIED` 权重的总和均在 100%±0.5% 内，12-11 10:00 主维护即按新口径转为完整；其余 311 个指数按每轮 24 个补齐。调测服务器 CI 容器：迁移 OK、全量 1274 例 OK（跳过 9）、ETF v3.2 验收 OK、前端 39/39。
- **起因**：生产映射 1443 只在市 ETF 跟踪 395 个指数，有权重的只有 84 个（完整 76），只覆盖 392 只；14:30 轮 21 个板块的 `coverage_gaps` 全是 `WEIGHTS_UNVERIFIED: indexes 313, products 1054`。权重拿到后还要下载中证 `cons.xls` 成份清单（国证另要历史权重文件）完全一致才算“完整”，月末换样与清单发布时点错开即 `FIELD_MISMATCH`，7 个有 30–100 行权重的指数因此不能用；每轮只有 8 个指数名额、2 个轮换位，已有指数每 7 天复查又占名额。目录回执每天写“465 条产品范围或指数关联待人工整理”，实为 291 条 Tushare 尚未填 `index_code` 的行（新上市 ETF、货币基金），没有任何人能整理。`etf_share_size` 批次只要有一个产品行缺规模就按 `FIELD_MISMATCH` 重试到 4 次，11-16 起每天一条挂在待补队列。TickFlow 已核对：只有标的元数据、申万行业池和 ETF 池（`CN_ETF`/`CN_ETF_KCB`/`CN_ETF_HK`），没有 ETF→指数关系和指数成份权重，不能替代 Tushare。
- **变更后**：
  - `weight_basis`：权重和在 100%±0.5% 内即 `complete=True, completeness_basis=TUSHARE_INDEX_WEIGHT`；否则 `SOURCE_WEIGHTS_UNVERIFIED`。删除 `_maintain` 里的官方成份清单/历史权重核对块、`_official_bytes/official_url/_NoRedirect`、`cni_weights` 的 `historical_*`；`_absolute_weight_proof` 只剩 `COMPLETE_SOURCE_SET` 与按登记样本数的 `OFFICIAL_COUNT_SUBSET`。`MAX_INDEXES` 8 → 24，轮换位 2 → 12（`WEIGHT_ROTATION_SLOTS`），复查 7 天 → 28 天（`WEIGHT_RECHECK_DAYS`）。按每日两轮估算，311 个未覆盖指数约 7 个交易日补齐。
  - 目录：`_catalog_review` 只校验批次形状，不再生成 `catalog_review`（映射与回执中均删除）；无指数的行在 `catalog` 条目里计 `unmapped_rows`。
  - 规模：`etf_share_size` 批次只要有产品更新即 `UPDATED`，缺规模的行计入 `rejected`，不再重试、不进待补队列。
- **影响范围**：板块暴露的计算口径不变，只是能计算的指数变多；研判上下文每板块仍最多 8 只候选 + 8 只观察。原 `CSI_SET_MATCH` 的 75 个权重保持有效（`complete=True` 不因 basis 字段变化而失效）。
- **入口**：`stage2/mapping_maintenance.py`、`stage2/cni_weights.py`、`qq_message_fields.py`；测试 `tests/test_mapping_maintenance.py`、`tests/test_reference_cadence.py`、`tests/test_index_constituent_evidence.py`、`tests/test_qq_message_fields.py`。
- **说明文档**：[ETF 资料维护](etf-reference-maintenance.md)、[ETF 代表性](etf-v3.2.md)、[现行策略 3](strategy-and-architecture.md)。

## 2026-12-10 · 产品准入改为目录 + 交易所规则表自动判定；删除逐只官方材料审阅（product_verification / product_materials）

- **阶段**：已于 2026-12-10 21:05 发布到执行服务器。应用 `54bcabf`（[构建 48549270795](https://github.com/NAXI947/stock_rebuild/actions/runs/48549270795)，[审批 48551159486](https://github.com/NAXI947/stock_rebuild/actions/runs/48551159486)，发布记录 `0f6dd923…`，backend `sha256:a3c78a04…`，web `sha256:1e3380ca…`，迁移仍为 `0030`，自动化设置与 `f9037cf` 相同）。21:08 运行 `product_admission --apply`：映射 `maintained-78044ac…` → `maintained-48d5cd6b…`，1209 只可准入 / 286 只未准入，`product_entry_reason` 实测 1209 只为空（234 只 `PRODUCT_RULE_UNVERIFIED`、52 只 `PRODUCT_NOT_LISTED`）。OCTOP 维护专家 `ATAPBR` 系统提示与标记经 API 更新为 v2（10:00、14:15 任务不变），守卫挂载切到 `.stock-qq/54bcabf/`，OCTOP 容器 21:11 重建后 healthy。12-11 09:35 为首个按新准入运行的轮次。
- **起因**：逐只审阅招募说明书的准入流水线运行三周，1495 只产品只发布 31 只、可开仓约 25 只；队列 129 待审阅 / 40 需复核，日均发布 1 只。审阅六个字段里三个（交易单位、涨跌幅、T+1）是交易所级常量却要求每只单独引用原文，22 条需复核卡在这三项；身份与跟踪指数在 Tushare `etf_basic` 目录里本来就有。没有人工补材料或人工审核渠道。
- **变更前**：`catalog_updates` 给新产品写 `PRODUCT_REFERENCE_REQUIRES_VERIFICATION`；材料由 `official_product_sources.json` 种子 + 交易所自动发现抓取，OCTOP 维护专家用 `stock_etf_verification_context/submit` 审阅并提交申请，`verify` 任务回核后在发布事务里置 `PUBLISHED`；已发布规则每 7 天哈希巡检文档，变化即 `review_required`。
- **变更后**：
  - 新增 `modules/strategy_hermes/stage2/product_admission.py`：纯函数按目录行判定准入（`etf_type=纯境内`、在市、有指数、名称不含增强/主动/量化/QDII/跨境/港股/沪港深/沪深港/港深/恒生/北证/北交/债/货币/黄金/白银/原油/期货/商品），写入 `rule`（`scope=domestic_passive_sector`、`settlement_cycle=T+1`、`price_limit_ratio` 默认 `0.1`，代码 588 开头或名称含创业/科创/双创/创成长/创蓝筹/创价值为 `0.2`、`verified_at/available_at`=目录取得时间、`effective_at`=2026-07-06、`verification_method=CATALOG_EXCHANGE_RULES_V1`、`rules_version=exchange-rules-v1`、`basis`）和 `trade_unit=100`；未准入的记 `reason`。`catalog_updates` 每行调用；`maintain()` 开头对全部有目录来源的产品重判；`eod_history` 任务在规则表变化时也重新发布映射；运维入口 `python -B -m modules.strategy_hermes.stage2.product_admission --apply`。没有目录来源字段（`source_classification`）的产品保留原规则。
  - 下游 `product_entry_reason`、下单数量、T+1、ATR 回退表、退出线的 20% 系数均不改，直接读同一组 `rule` 字段。
  - 按生产映射 `maintained-78044ac…`（1495 只）干跑：准入 1209（10% 983、20% 226）；未准入 286：港股 85、增强 56、未上市 50、债 40、沪港深/沪深港 39、QDII 13、黄金产业股票 6（含港股通成分）、退市 2、大宗商品股票 1。原 31 只已发布产品全部仍准入。
  - **删除**：`product_materials.py`、`product_verification.py`、`official_product_sources.json`、`etf_material_seeds.json`；`etf_maintenance.py` 的 `materials`/`verify` 模式、`_prepare_materials`/`_resume_material_sources`/`_prepare_verify`/`context`/`submit_review`、PRODUCT_MATERIALS/PRODUCT_VERIFICATION 阶段与核验队列回执；`mapping_maintenance.py` 的每周规则文档哈希巡检与材料种子优先级；`native_mcp.py` 的 `stock_etf_verification_context/submit` 工具及 `request_ids/target_codes` 参数；`deploy/octop_native_guard.py` 的审阅进度守卫；`qq_message_fields.verification_lines`；测试 `test_product_materials.py`、`test_product_verification.py` 及其他文件中的相关用例；文档 `docs/etf-product-verification.md`。`maintenance_policy.MANUAL_MODES` 移除，`verify`/`materials` 归入 `LEGACY_MODES`（旧任务记录仍可读）。
  - 数据库 `product_verification_targets/requests/documents` 三张表与历史记录保留，不写删表迁移；31 条 PUBLISHED 申请作为历史证据留存。
  - OCTOP 维护专家重新安装：标记 `stock-v4-etf-maintenance-v1` → `v2`，系统提示只保留 prepare/status 两个工具；`tools/configure_octop_maintenance.py`、`tools/octop_native_local.py` 同步。
- **影响范围**：可开仓产品从约 25 只扩大到约 1200 只，研判上下文不变（每板块仍最多 8 只候选 + 8 只观察，由 `prepare_etf_facts` 限幅），变化只在候选的 `execution_eligibility`；ETF 历史统计第一层白名单随之扩大，按已存历史最旧者优先轮换，缺 20 日历史的候选在震荡档按 `DAILY_TREND_UNKNOWN` 放行。QQ 维护回执不再有“核验队列”段，改为“产品准入：N 只可准入 / M 只未准入”。模拟账户、实盘、月报不变。
- **入口**：`stage2/product_admission.py`、`stage2/mapping_maintenance.py`（`catalog_updates`、`maintain`、`official_url`）、`etf_maintenance.py`、`native_mcp.py`、`qq_message_fields.py`、`maintenance_policy.py`、`deploy/octop_native_guard.py`、`tools/configure_octop_maintenance.py`；测试 `tests/test_product_admission.py`、`tests/test_mapping_maintenance.py`、`tests/test_etf_maintenance.py`、`tests/test_native_mcp.py`、`tests/test_maintenance_guard.py`、`tests/test_native_configuration.py`、`tests/test_qq_message_fields.py`、`tools/etf_v32_acceptance.py`。
- **说明文档**：[CLAUDE.md](../CLAUDE.md)、[ETF 资料维护](etf-reference-maintenance.md)、[ETF 代表性](etf-v3.2.md)、[OCTOP 自动化](octop-native-automation.md)、[现行策略 3](strategy-and-architecture.md)、[README](../README.md)。
- **待办**：交易所公布 20% 名单或修订规则时手工更新 `product_admission.py` 的规则表并提升版本；目录 `etf_type` 为空的产品（目录 291 条，当前映射内 0 条）待 Tushare 补字段后自动准入。

## 2026-12-10 · Tushare 日线采集改到次一交易日 05:00；候选日线空页不再记作“无日线”

- **阶段**：`dc8c121` 随 `54bcabf` 于 2026-12-10 21:05 发布到执行服务器（见上条）。候选日线 12-09 缺口在发布后首个 tick（12-10 21:06）补齐，40 条 `NO_BAR` 已重标为 COMPLETE/PARTIAL。12-11 05:00 的首个 `eod_history` 新窗口为 PARTIAL、0 次物理请求：其 `RequestLog` 键按（资料日 2026-12-10, eod_history）生成，与 12-10 15:40 旧窗口同键，48 次预算已被旧窗口用掉，96 次调用全部 `logical collection budget exhausted`。这是切换日一次性的键碰撞，12-12 起资料日不同不再发生；当日 12-10 日线由 10:00 主维护按 `market` 键补 24 只，其余按研判冻结报价昨收回补 C20。
- **起因（执行服务器首个 `eod_history` 交易日 12-10 的观察）**：15:40 任务 `lr-backfill-93f0288…` 48 只 `fund_daily`/`fund_adj` 全部返回 24 行（11-06～12-09），缺 12-10 当天，48/48 PARTIAL，96 次物理请求对当日覆盖无增量，并发出 48 行“部分完成”的 QQ 回执；16:56 同一凭据实测两接口已有 12-10。候选日线 `fund_daily_market` 同日 16:30 请求：12-04、12-07、12-08、12-10 在 16:30–16:33 有数据，12-09 在 16:34:58 返回 0 行。Tushare 当日日线在收盘后数小时、时间不固定才入库。
- **第二个缺陷**：`candidate_outcomes.bars_complete` 把“任一页行数 < 2000”当作该日完整，12-09 的 0 行首页被当成“完整且无任何 ETF 日线”，之后不再补取；12-10 16:58 打标签时 12-08 轮次 34 条、12-07 轮次 4 条、12-04 轮次 2 条共 40 条 `candidate_outcomes` 被写成 `NO_BAR`（终态，原逻辑不再为 NO_BAR 补取日线）。
- **变更后**：
  - `eod_history` 窗口 15:35–16:30 → 次一交易日 05:00–05:45，worker 05:00 后提交，`business_date` 为前一已收盘交易日，选品、预算（48 只 / 96 次）、通知规则不变；在 06:00 数据更新与 LEFT/RIGHT 补采之前完成。`maintenance_attempt` 在交易日 15:35 之后不再返回任何模式。
  - 候选日线：某交易日的日线从次日 05:00 起才可取（`BARS_READY`=05:00，当日 ≥05:00 取到昨日，<05:00 取到前日）；刷新线程交易日在 09:00 前和 15:10–23:30 运行。首页 0 行不算完整，`missing_bar_page` 从第 0 页重取；`NO_BAR` 候选保留在补取与重标范围内，对应日线补齐后自动重标。发布后 12-09 日线会在首个 05:00 槽补齐并重标上述 40 条，不需要手工改数据。
- **影响范围**：ETF 历史统计与候选日线的采集时点；研判、模拟账户、实盘、月报采集器不变。月报采集器（`tools/monthly_daily.py`）16:10 仍会对当日提出请求，缺失日次日自动补，本次未改。
- **入口**：`modules/strategy_hermes/maintenance_policy.py`、`etf_maintenance.py`（`EodHistoryTrigger.SUBMIT_FROM`）、`stage2/etf_statistics.py`、`stage2/candidate_outcomes.py`、`runtime.py`；测试 `tests/test_maintenance_policy.py`、`tests/test_etf_statistics.py`（`AfterCloseHistory`）、`tests/test_etf_maintenance.py`（`eod_run` 三例）、`tests/test_candidate_outcomes.py`。
- **说明文档**：[ETF 资料维护](etf-reference-maintenance.md)、[数据更新](data-updates.md)、[研判对比](candidate-validation.md)、[现行策略 P0-B](strategy-and-architecture.md)。
- **同日核对的非缺陷状态**：核验队列 129 待审阅 / 40 需复核 / 1 待材料，自 11-20 累积，日均新增 3–14 个目标、发布约 1 个；人工补材料与人工审核目前只有运维 CLI `product_verification import`（需自备官方文件与完整 dossier）和 OCTOP 模型工具，工作台无入口，待另行设计。

## 2026-12-10 · OCTOP 模型源切换为 Magpie → Trae CN `deepseek-v4.1-flash-max`；13:05 轮因输出截断未提交

- **起因**：10:35 轮在供应商「汇飞智能」（sapis.cn）失败（上游「服务暂时不可用」），11:37 停用 sapis.cn 两个供应商，11:43 四个专家切到新供应商 `magpie_tel`（调测服务器 Magpie 网关 `http://106.53.186.201/v1` → Trae CN）的 `trae-cn/deepseek-v4.1-flash`。13:05 轮 READY 后的研判调用输出到 16,000 tokens 即 `finish_reason=length`（其中思考 13,473），`stock_hermes_submit` 未发出，守卫以 `STOCK_NATIVE_ROUND_NOT_COMMITTED` 结束，后台 run `18be2e31` 停在 READY 至 13:15 过期；QQ 收到「原生会话异常」状态通知。该轮无决策，不满足发布失败恢复条件，当日 13:05 报告缺失。
- **定位**：Magpie 直连实测 `trae-cn/deepseek-v4.1-flash` 带 `max_tokens=32000` 仍在 16,000 处截断（13:53、13:58 两次），是上游对该模型 ID 的硬上限；OCTOP 供应商条目的 `max_tokens` 只用于界面与输入预算，不进请求。`deepseek-v4.1-flash-max`（上游输出 64,000）实测 20,528 tokens `finish_reason=stop`。
- **变更后**：Magpie 的 Trae CN 只勾选 `deepseek-v4.1-flash-max`；OCTOP `magpie_tel` 启用 `trae-cn/deepseek-v4.1-flash-max`（`context_window=1000000`、`max_tokens=32000`），停用 `-flash` 条目；研判、ETF 资料维护、热点新闻研判、投研小助手默认模型均为 `magpie_tel/trae-cn/deepseek-v4.1-flash-max`。14:05 轮在新模型下研判调用输出 18,823 tokens（思考 16,301）后正常提交，`PUBLISHED`，报告 `octop-da0032d8b9e0b87e2696aef1516e`。
- **仓库同步**：`tools/configure_octop_native.py` 默认 `--model-ref` 改为新引用，`MAX_OUTPUT_TOKENS` 28,000 → 32,000；`tools/configure_octop_news.py` 供应商/模型常量改为 `magpie_tel` / `trae-cn/deepseek-v4.1-flash-max`；`tests/test_native_configuration.py` 同步；文档 [OCTOP 原生研判](octop-native-automation.md)、[新闻流水线](news-pipeline.md)。`tests.test_native_configuration` 3 项在调测服务器 `octop221-backend:prod-efc0e3e` 镜像内通过。工具只改常量，未对 OCTOP 执行 `--apply`。
- **待办**：新闻专家在新供应商条目下没有 `reasoning_config`（关闭思考），12-10 12:58、13:58 窗口打分调用仍有思考 token；需运行 `tools/configure_octop_news.py --apply` 或在 OCTOP 条目手工补上。定时任务三层（OCTOP cron、守卫、后端轮次）均无失败自动重试，见 [OCTOP 原生研判](octop-native-automation.md)。

## 2026-12-09 · 实盘链路：控制台「一键对账」与服务器对账应答 `hermes-live-follow-rebase`

- **起因**：12/07、12/08 未上传收盘快照，12/09 开盘核对拿 12/05 收盘快照比对，12/08 本链路买入的 `159325.SZ` 17900 股被判 `POSITION_MISMATCH`，当日新买入暂停；09:38 人工核对后直接改服务器账本恢复。现役代码无对账入口。
- **变更后**：控制台通道②新增「一键对账」。请求经受限 SFTP 账号写入 `rebase_req/`，独立服务 `hermes-live-follow-rebase`（`hermes_bridge`，systemd 沙箱只可写账本目录与两个请求目录）按「参照收盘快照 + 其后本链路成交 = 期望」逐只核对最新快照，答复 `rebase_result/`。确认后服务器重新核对，通过才写 `basis:<日>`（`ok=true`，本金按最新快照扣除非本链路市值）并记 `DAY_BASIS_MANUAL_REBASE`，写前做 SQLite 在线备份。
- **门限**：快照 60 秒内、尾号一致，这两项不可强制。有在途委托时控制台每 5 秒重试，最多 60 秒。人工买卖差异、份额短缺（账户持股少于本链路持有）或没有收盘快照时可「强制恢复买入」（二次确认）：只把 `basis:<日>` 写为通过，本链路持股账本不改，卖出仍受账户可卖数约束，事件记 `DAY_BASIS_MANUAL_FORCE`，控制台当日持续提示短缺标的。请求须作用域一致、当日且 120 秒内，强制只能随 `apply` 提交；成功写入后 10 秒内重复提交拒绝。
- **不变项**：现役 `hermes-live-follow`（12/06 版）代码、开盘核对规则、卖出与撤单流程、v2.2 策略与参数均不变；影子服务 `hermes-live-follow-shadow` 不受影响（其队列为 `shadow-mirror`）。仍需每个交易日 15:01 后上传收盘快照。
- **入口**：`tools/live_follow_rebase.py`（`evaluate`、`serve_once`）、`qmt_bridge/relay_control.py`（`RebaseClient`）、`qmt_bridge/transport.py`（`publish_request`）、`qmt_bridge/sync_panel.py`（「一键对账」）、`deploy/hermes-live-follow-rebase.service`。
- **验证**：`tests/test_live_follow_rebase.py` 14 项（只读、写入与备份、人工差异、份额短缺不强制即拒绝、强制短缺不改持股、无收盘快照强制、过期/尾号/在途不可强制、强制须随 apply、控制台往返、在途等待后强制并持续提示、作用域/过期/限流拒绝、应答超时）；与 `test_live_follow.py`、`test_pending_relay.py`、`test_qmt_position_sync.py`、`test_compact_transport.py` 在执行服务器镜像的断网一次性容器中 60 项通过、2 项跳过。真实环境：12/09 全天 5 笔本链路成交逐只核对通过（只读）；本机经 `sftp_qmt_auto` 往返 3.6 秒得到答复（盘后快照过期，按规则拒绝）。尚未在真实环境执行写入。
- **回退**：`systemctl disable --now hermes-live-follow-rebase`；控制台按钮在服务停用时提示超时，不影响交易链路。
- **说明文档**：[QMT 实盘链路](qmt-live-shm.md)。

## 2026-12-09 · 盘后发布 `f9037cf`：v2.2.1 修复合集、13:05 覆盖明细修复，`v221-20261210` 待切换

- **发布内容**：应用 `f9037cf`（包含 `eb3c032`、`060a304`、`f3a3ae4`、`658439b` 与 13:05 覆盖明细修复）。[构建 48266455547](https://github.com/NAXI947/stock_rebuild/actions/runs/48266455547)（`verify`/`publish` 通过），[审批 48268559189](https://github.com/NAXI947/stock_rebuild/actions/runs/48268559189)；backend `sha256:eb103391…3a73929`，web `sha256:7d7129d8…1fec53b`；发布记录 `4321598a…`，迁移仍为 `0030`。自动化设置与 `84fb162` 相同。`deploy/`、`skills/`、迁移与 `qmt_bridge/` 自 `84fb162` 起无改动，OCTOP 守卫挂载与技能资产不变。
- **发布前验证**：调测服务器隔离 PostgreSQL/Redis 按 CI 方式运行：迁移 OK、后端 1334 项 OK（跳过 9）、ETF v3.2 验收 OK、前端 39 项通过；`tests_octop/` 60 项在 OCTOP 1.0.2 同摘要镜像（`c15e792f…`，断网、源码只读）中通过。
- **修订切换**：部署环境 `MODEL_STRATEGY_REVISION_CONFIG` 改为 `v221-20261210`（`fallback_atr` 与 `v22-freeze-20261127` 相同，`sys_risk` 为 6.5 节参数全表，经新镜像 `validate_revision`/`revision_upgrade_allowed` 校验）。worker 以“待切换”启动：账户 `body/config` 仍为 `v22-freeze-20261127`，无待买单与队列，预计 2026-12-10 09:00 盘前写入 `strategy_revision` 事件。
- **数据库凭据**：发布前轮换 `stock_v4_prod` 口令（SCRAM 摘要经 stdin 写入，口令不出现在命令行或日志），更新部署 `.env`（0600），并按发布脚本的暂停与收尾流程重建当时的 `84fb162` 容器，随后正式发布。轮换后 `stock_v4_prod` 连接均为重建后建立，数据库无认证失败；两份旧口令登录均被拒绝。6 个含旧口令的备份已 `shred` 删除。1Panel 未登记该库口令。
- **月报容器**：按新 worker 镜像与新口令重新部署，源码目录 `monthly-review/releases/f9037cf-v221`，`test` 30 项通过，`status` 正常。
- **实盘旁路**：现役 `hermes-live-follow`（12/06 版）不变。新增隔离旁路 `hermes-live-follow-shadow`（专用用户 `hermes_shadow`，`f9037cf` 的 `qmt_bridge`，`full_auto`），`queue_root` 为无人读取的 `prod/live/shadow-mirror`，账本为现役账本 17:23 的只读备份副本；`hermes-live-follow-shadow-mirror` 每秒单向复制心跳与账户快照。systemd 沙箱与文件权限双重禁止其读写现役 `pending/`、`control/`、`receipts/` 与现役 SQLite；启动后现役队列与账本指纹不变，Redis `snap:hermes:intraday_risk` 读取正常。12/10 全天影子观测，替换现役服务须另行批准。

## 2026-12-09 · OCTOP 原生研判：板块覆盖不符时返回可修正明细

- **阶段**：已于 2026-12-09 17:19 随 `f9037cf` 发布到执行服务器（见上条发布记录）。不改 `deploy/octop_native_guard.py`、研判技能或提交契约，OCTOP 守卫挂载与技能资产无需同步。首个生效轮次为 2026-12-10 09:35。
- **起因**：2026-12-09 13:05 轮（`9f306f97-c4ec-4488-9664-85cb1dcecaf3`）READY 返回 20 个板块，模型 7 次提交均只含 `research_sector_ids` 中的 10 个板块。后端以“每个输入板块恰好一项”拒绝，但 MCP 只返回 `TOOL_ARGUMENT_OR_BUSINESS_RULE_REJECTED`，模型无法定位缺项，13:15:10 记为 `NATIVE_ROUND_DEADLINE / ANALYZE`。
- **变更前**：覆盖缺失、多出或重复时抛出普通文本错误，MCP 统一隐藏为 `TOOL_ARGUMENT_OR_BUSINESS_RULE_REJECTED`。
- **变更后**：后端抛出 `DECISIONS_SECTOR_COVERAGE_MISMATCH`。`stock_hermes_submit` 的 `TOOL_ERROR` 增加 `details`：`expected_count`、`submitted_count`、`missing_sector_ids`、`extra_sector_ids`、`duplicate_sector_ids`；返回的 ID 只保留 `[A-Za-z0-9_.:-]{1,128}` 格式，每类至多 300 项，被省略时给出 `omitted_counts`。`next_action` 明确 `research_sector_ids` 只限定可附 `research` 的板块。
- **不变项**：校验规则、提交字段、调用预算、READY 有效期、报告发布与恢复条件均不变；其他业务错误仍按原规则返回。
- **入口**：`modules/strategy_hermes/stage2/native_rounds.py`（`DecisionCoverageError`、`_validate_decisions`）、`modules/strategy_hermes/native_mcp.py`（`tool_error`）。
- **验证**：`tests/test_native_rounds.py` 覆盖缺失、多出、重复和非安全 ID；`tests/test_native_mcp.py` 覆盖 MCP 返回明细与修正提示；原生研判测试与完整回归在调测服务器隔离 PostgreSQL/Redis 中运行。
- **说明文档**：[OCTOP 原生研判](octop-native-automation.md)。

## 2026-12-09 · OCTOP v2.2.1：041 分页去重与转弱确认按轮询时刻判时效（并入 `v221-*`）

- **阶段**：调测服务器通过后推送 GitHub；执行服务器未发布（与 `eb3c032`、`060a304`、`f3a3ae4` 一并待批）。
- **起因（12/09 影子观测）**：
  - 041 同一分钟 5 页中 45 个分钟出现 3–5 个重复板块（排行在翻页间变动），原规则整分钟弃用 `board_up_ratio`，连续缺失使红灯状态 7 次短暂变为 `DATA_STALE_SILENT`（共 12 个分钟，含红灯期间 10:15、10:18）。
  - 转弱确认的 120 秒时效按 `observed_at`（最后成交时刻）计算；`159253.SZ` 当日 25 次成交间隔超过 120 秒，14:05、14:30 两轮报告时最新成交分别已过 186、243 秒，`f3a3ae4` 会记 `SKIP_WEAK_QUOTE_UNAVAILABLE`。
- **变更后**：
  - `intraday_breadth.board_ratio`：同分钟分页按采集顺序合并、按板块编号去重（保留最后一次出现）；仍要求报告总数与交易日一致；去重后涨跌幅有效板块 `≥ MIN_BOARDS=200` 才计算，否则本分钟无效。
  - 转弱确认：`observed_at` 为当日且不晚于报告、`tradeable=true`、`price>0`、`state.paused` 为假；120 交易秒时效改按 `pos.quote_polled_at`。该字段只写入 `v221-*` 持仓，由 `account_v22.quote()` 在每个有效的 `snapshot`/`quote` 事件中写为事件 `at`（ETF 可交易时，即使 `observed_at` 未推进；不可交易时清空），报告处理不读取 `QuoteMonitor` 内存态。旧修订持仓没有该字段。
- **真实数据复测（执行服务器只读，临时容器、未改生产容器）**：
  - 041：用 12/09 全部 1240 页重放，弃用分钟由 45 降为 0，`DATA_STALE_SILENT` 由 12 个分钟降为 0（7 次闪烁全部消除）。补回的分钟使条件 A 在 09:34:01 点亮（09:32–09:34 连续 3 个样本 `up_ratio` 17.5%–19.7%、板块上涨比例 4.5%–5.0%，其中 09:34 原被弃用），09:57 解除（`up_ratio` 35.6%）；10:06 条件 B 再次点亮（解除后窗口内板块上涨比例回落超过 20pp 至 14.8%），10:32 升级 A+B，收盘未解除。原规则因缺失分钟打断连续计数，09:34 这一轮未点亮。线上版与重锚版状态机对去重后样本给出同一时间线。
  - `159253.SZ` 14:05/14:30：用当日 2015 个真实行情帧接收时刻与 137 条成交变化重建快照流，假设持仓于 12/08 开出（当日可卖）、两轮均为 `WEAK`。`f3a3ae4`：两轮 `SKIP_WEAK_QUOTE_UNAVAILABLE`；新规则：轮询时刻距报告 3–4 秒，进入量价判断，现价 1.073/1.071 高于 VWAP 1.0702，两轮记 `SKIP_WEAK_ABOVE_VWAP`。
- **影响范围**：只影响 `v221-*` 账户与持仓；`v22-freeze-20261127` 与无修订账户的固定事件流回放逐字段不变。红灯在全市场普跌早盘会更早点亮，影响红灯期间的买入撤单与覆盖层卖出。
- **入口**：`modules/strategy_hermes/stage2/intraday_breadth.py`（`board_ratio`、`MIN_BOARDS`）、`account_v22.py`（`quote`、`weak_v221`）、`ratchet_v22.py`（`weak_confirmation`）；测试 `tests/test_sys_risk_state.py`（`BoardRatio`）、`tests/test_intraday_breadth.py`（翻页重复）、`tests/test_engine_v22.py`（稀疏成交按轮询判时效、停牌帧清空、账户暂停、旧修订无该字段）。
- **说明文档**：[现行策略 6.5](strategy-and-architecture.md)、[v2.2 模拟账户](hermes-simulation-v2_2.md)、[数据更新](data-updates.md)。

## 2026-12-09 · OCTOP v2.2.1：AI 转弱双重确认与早盘/隔夜防误杀（并入 `v221-*`）

- **阶段**：调测服务器通过后推送 GitHub；执行服务器未发布（与 `eb3c032`、`060a304` 一并待批）。只对 `pos.strategy_revision` 为 `v221-*` 的持仓生效，生产账户仍为 `v22-freeze-20261127`。
- **复盘依据（执行服务器只读核对）**：`159325.SZ`（主板块 `kaipanla:801001`）12/08 13:05 轮 `UP` 买入 11700 份（13:10 成交）；14:05 轮（14:07:50 发布）判 `WEAK`，T+0 锁仓下挂出 `AI_FIRST_WEAK_REDUCE`（触发价 0.843，`WAIT_T1`）；`overnight()` 对非 `EXIT` 隔夜单直接放行，12/09 09:30:06 减半 5800 份（约 0.840）。09:35 轮（09:39:34 发布，截点 09:35:08）再判 `WEAK`，当日记为第 2 个转弱日，`AI_WEAK_CROSS_DAY_2`（触发价 0.849）于 09:40:56 清仓 5900 份（约 0.847）。09:39:30 报价 0.849，高于 VWAP 0.8427。
- **变更前**：任何轮次的 `WEAK` 都计入 `weak_days` 并直接下单，包括买入当日与 09:35 轮；隔夜首弱减半单开盘无条件成交。
- **变更后**（`v221-*` 持仓）：
  - T+0 锁仓日的 `WEAK` 记 `SKIP_WEAK_T0_LOCKED`，09:35 轮的 `WEAK` 记 `SKIP_WEAK_MORNING_SLOT`（按 `event.slot` 判定），不计转弱、不卖；09:35 轮的 `UP` 也不清零 `weak_days`。`EXIT`（`AI_RETREAT`）各轮不变。
  - 10:35 起会新增转弱日或生成卖单的 `WEAK` 需程序量价确认：报价为当日、不晚于报告、距报告 ≤120 交易秒（午休剔除）、`tradeable=true`、`price>0`，否则 `SKIP_WEAK_QUOTE_UNAVAILABLE`；`price<VWAP` 通过，否则 `SKIP_WEAK_ABOVE_VWAP`；VWAP 无效时以 `prev_close`/`pre_close_cny` 为线，否则 `SKIP_WEAK_ABOVE_PREV_CLOSE`。不改变持仓状态的 `WEAK` 不确认、不记审计。拦截保留已有 `weak_days`，同日后续轮次可补记。
  - 顺延到次日的 `AI_FIRST_WEAK_REDUCE` 次日首个复核报价撤单（`OVERNIGHT_REVIEW_CANCELLED`），保留已启动的 `trailing_price`，`reduced`/`weak_days` 不变；`AI_WEAK_CROSS_DAY_2` 等 `EXIT` 维持原隔夜复核（非急跌 09:35 前等待）。
  - `trading_seconds` 移到 `ratchet_v22`，`intraday_breadth` 改为引用（行为不变）。
- **已知后果**：价格全天站稳 VWAP 时转弱计数推迟，期间由 5 秒价格通道（硬止损、保本、目标减半、移动止盈、14:05 时间退出、红灯覆盖）兜底；报价断流超过 120 交易秒的轮次转弱不计。
- **验证**：`tests/test_engine_v22.py`（`V221Engine` 新增 11 例：T+0、09:35 `WEAK`/`UP`/`EXIT`、10:35 起 `UP` 清零、10:35 拦截后 13:05 补记（首弱与跨日两种）、等于 VWAP 拦截、昨收两种字段回退、120 秒边界与跨午休、不可交易/晚于报告/缺失/隔日报价、无状态变化不审计、隔夜首弱撤单与旧修订照常成交、隔夜跨日清仓仍按原复核、旧修订 09:35 照常计数）；`tests/test_v22_freeze_rules.py` 新增 v221 下的转弱事件流与切换后旧持仓按旧规则退出。固定回放 `tests/fixtures/v22_replay_golden_40ea665.json` 增加 `freeze_weak`/`legacy_weak`（买入当日转弱、隔夜首弱减半、09:35 转弱跨日清仓、09:35 `UP` 清零后再转弱），由 `40ea665` 生成，新代码逐字段一致，原 `freeze`/`legacy` 两例内容不变。生产 12/08 13:09–12/09 09:40 的 1014 笔真实 5 秒报价（`v22_quotes`，盘口按最新价补齐）加 4 轮真实板块方向回放：旧修订复现减半与跨日清仓，新修订两次 `WEAK` 分别记 `SKIP_WEAK_T0_LOCKED`、`SKIP_WEAK_MORNING_SLOT`，持仓保持 11700 份。
- **入口**：`modules/strategy_hermes/account_v22.py`（`weak_v221`、`report`）、`ratchet_v22.py`（`weak_confirmation`、`trading_seconds`、`WEAK_QUOTE_MAX_AGE`、`overnight`）、`stage2/intraday_breadth.py`、`tools/v22_replay_golden.py`。
- **说明文档**：[现行策略 2.3、6.2、6.5](strategy-and-architecture.md)、[v2.2 模拟账户](hermes-simulation-v2_2.md)、[研判到买卖链路](hermes-研判到买卖链路.md)。

## 2026-12-08 · ETF 日线覆盖：盘后 `eod_history` 维护窗口与白名单优先选品

- **阶段**：调测服务器通过后推送 GitHub；执行服务器未发布（随 `eb3c032` 一并待批）。
- **变更前**：ETF 历史统计只在 10:00 主维护按“持仓 → 待买 → 推荐 → 轮换”取 24 只，14:15 只补失败项。已发布映射 1495 个产品中当前可开仓的 25 只，完整 20 日覆盖 3 只、零覆盖 12 只；近 7 日只覆盖 102 只。
- **变更后**：
  - 选品第一层为当前持仓、待买单与当前可开仓白名单（`product_entry_reason` 为空），三者并列、按已存历史最旧者优先（同样新旧时持仓、待买在前）；其次为最近一个交易日的报告推荐，再次为常规轮换。
  - 新维护模式 `eod_history`（窗口 15:35–16:30），worker 每个交易日 15:40 后向同一维护队列提交一次（`EodHistoryTrigger`，经 `runtime.py` 注册，官方采集开启且外部调用允许时运行）。任务只补 ETF 日线与复权因子，最多 48 只、96 次物理请求（任务预算与 `RequestLog` 双重计数），不做资料、材料与映射维护；全部成功不发 QQ，部分完成或失败按维护回执通知。无需改 OCTOP 定时任务。
- **Tushare 额度核实（执行服务器只读）**：两份 Tushare 配置（`tushare-eod.json`、`etf-statistics.json`）为同一凭据，经同一中转地址；均未配置 `rate_limits`，共享传输按凭据在 Redis 统一限速，默认全局 45 次/分钟、同时 1 个请求，worker、月报容器与 CLI 共用同一限速键。配置与仓库文档都没有日额度字段。近 10 日物理请求：LEFT/RIGHT 与数据更新每日约 160–416 次（集中在 06:00–08:30、10:00、14:15），ETF 统计约 50 次（10:00），候选日线约 2 次（16:30）；14 日内无 429 或额度类失败（失败为 `SourceFailure`/`HTTPError`/`TimeoutError`）。新增窗口每日最多 96 次，按 45 次/分钟约 2–3 分钟完成（15:40 起，在月报 16:10 与候选日线 16:30 之前）；15:35 的 LEFT/RIGHT 盘后刷新只取单一代码。月报盘后补采按“当日 `tushare:etf_statistics_daily` 次数 + 自身次数 ≤ 24”计预算，交易日 10:00 主维护已用满，本次改动不改变其结果，月报所需日线可直接读取 `eod_history` 已存批次。
- **影响范围**：只影响 ETF 历史统计的采集时点与范围；行情、研判、模拟账户与实盘不变。
- **入口**：`modules/strategy_hermes/maintenance_policy.py`（`eod_history` 窗口）、`etf_maintenance.py`（`EOD_MAX_REQUESTS`、`execute_job` 只补历史、`EodHistoryTrigger`）、`stage2/etf_statistics.py`（`entry_ready`、`select_targets`、`ATTEMPT_PRODUCTS`）、`runtime.py`；测试 `tests/test_etf_statistics.py`（`AfterCloseHistory`）、`tests/test_etf_maintenance.py`（盘后任务 3 例）。
- **待办**：发布后观察首个交易日 15:40 任务的物理请求数、Tushare 当日日线是否已发布及白名单覆盖率；日额度以供应商实际返回为准，出现额度类失败时下调 `eod_history` 上限。
- **说明文档**：[ETF 资料维护](etf-reference-maintenance.md)、[数据更新](data-updates.md)、[现行策略 6.5](strategy-and-architecture.md)。

## 2026-12-08 · OCTOP v2.2.1 修订前修复：条件 B 解除后重锚、T-1 收盘回补、月报采集器换版

- **阶段**：调测服务器通过后推送 GitHub；执行服务器未发布（12/09 维持 `84fb162`，修订仍为 `v22-freeze-20261127`）。月报采集器已于 2026-12-08 23:00 换版。
- **变更前**：红灯由条件 B 点亮、按“最低点+10pp”解除后，若 `up_ratio` 仍低于当日峰值 25pp，下一样本立即再次点亮，形成亮 15 分钟、灭 1 分钟的循环；板块 30 分钟窗口可回溯到上一轮红灯。震荡档日线过滤在 09:35 普遍只有 19 日（T-1 收盘次日约 10:05 才入库），按 `UNKNOWN` 放行。
- **变更后**：
  - `RED→NORMAL` 时 `peak_up_ratio` 重置为解除样本的 `up_ratio`，板块窗口起点为 `max(当前−30 交易分钟, 最近一次解除时刻)`；快照指标增加 `released_at`。
  - 仅缺 T-1 时用研判截点前同日 TickFlow 冻结报价的 `pre_close_cny` 作为 C20（报价间昨收不一致、当日已知复权因子变化、昨收非正或偏离 C19 超过涨跌幅限制时不回补），`daily_trend` 记 `c20_basis`、`unknown_reason`。
  - 月报采集器：版本目录 `releases/3c75806-v221`、worker 镜像 `f7401546`，大类映射与共用 `daily_trend` 生效，12 月表重新生成后无“待核大类”。
- **影响范围**：均只在 `v221-*` 账户生效（红灯快照为影子观测）；旧修订与回放不变。
- **入口**：`modules/strategy_hermes/stage2/intraday_breadth.py`（`evaluate`）、`stage2/daily_trend.py`（`stored_closes`）、`stage2/v22_worker.py`（`stored_daily_closes`）、`stage2/v22_inputs.py`；测试 `tests/test_sys_risk_state.py`（重锚与无闪烁 3 例，旧状态机下 3 例均失败）、`tests/test_daily_trend.py`。
- **验证**：生产 12/08 五轮 21 个候选：完整 20 日 4 个、T-1 回补 4 个（原为 4 个 READY），其余 13 个缺 2 日以上仍为 `UNKNOWN`；159253.SZ 回补值 1.082 与次日入库的 12/07 收盘一致。已发布映射 1495 个产品中当前可开仓（准入 READY）25 只，完整 20 日覆盖 3 只、零覆盖 12 只；`etf_statistics` 每个交易日仅 10:00 窗口一批 24 只（近 7 日覆盖 102 只）。
- **待办**：`etf_statistics` 采集改动按方案另行确认后实施；修复随下次发布进入执行服务器。
- **说明文档**：[现行策略 6.5](strategy-and-architecture.md)、[月度复盘](monthly-review.md)。

## 2026-12-08 · OCTOP v2.2.1：震荡档日线多头过滤、盘中系统性风险红灯与实盘熔断（代码就绪，修订未切换）

- **阶段**：阶段 A 调测通过（调测服务器独立 PG/Redis 容器 `octop221-pg/octop221-redis`，生产同款后端镜像 `e554a84a`）；2026-12-08 22:45 发布到执行服务器：应用 `84fb162`（[构建 48081184706](https://github.com/NAXI947/stock_rebuild/actions/runs/48081184706)，[审批 48083882320](https://github.com/NAXI947/stock_rebuild/actions/runs/48083882320)，发布记录 `e4e66e6b…`，迁移 `0030`）。部署环境仍为 `v22-freeze-20261127`，模拟账户行为不变；分钟采集、红灯快照与页面展示随 worker 生效，`sys_risk` 账户事件只在账户切到 `v221-*` 后写入。`hermes-live-follow` 不随容器更新。方案依据 `octop_v2_2_1_final.md`（P0-A 门限已于 12/09 盘前按版本 1 生效，不在本次代码内）。
- **变更前**：只接受 `v22-freeze-20261127`；震荡档不看日线趋势；盘中只有 900 秒一次的 018 展示数据，无系统性风险判断；实盘跟单不感知盘中风险。
- **变更后**：
  - 修订 `v221-YYYYMMDD`（含 `sys_risk` 参数全表）与旧修订并存；`initialize()` 待切换启动，下一交易日 09:00 盘前 `strategy_revision` 事件同事务更新 body/config 并记 `revision_history`；两处 `published()` 使用账户已生效修订。
  - P0-B：`daily_trend` 纯函数（线上与月报共用），震荡档 `READY` 非多头 → `SKIP_NON_BULLISH_DAILY_IN_RANGE`，`UNKNOWN` 放行记 `DAILY_TREND_UNKNOWN`。
  - P1：worker 独立线程每分钟采开盘啦 018/041（`scope.purpose=intraday-breadth/intraday-boards`，`RequestLog` 记账），纯状态机 `NORMAL/RED/DATA_STALE_SILENT`，`snap:hermes:intraday_risk` 经 `snapshot_state`+Outbox 发布；账户事件 `sys_risk`；卖出覆盖层、减半 `trigger_target` 复核与移动止盈保留、买入撤单/禁买/`fast_exit`、FAST_EXIT 次日套弱势档；`live_follow` 红灯撤在途买单并暂停新买、状态未知 fail-closed、`skipped_cycle` 永久跳过；「大盘全景」显示红灯快照。
  - 全景 018、新闻板块榜、LEFT/RIGHT 盘后 041 读取排除分钟批次；迁移 `0030` 增加 `supplier_market_batches(provider,endpoint,collected_at)` 索引。
  - P2：`tools/sector_families.json` 补登稀土永磁、大飞机、燃气轮机、卫生护理（12/08 月表实际为 4 条待核，方案写 3 条）。
- **影响范围**：旧修订账户、持仓、订单和历史回放不变（`tests/fixtures/v22_replay_golden_40ea665.json` 由 `40ea665` 生成，新代码逐字段一致）。切到 `v221-*` 后：震荡档入场减少；红灯期间早午盘不买、尾盘买入持仓按弱势档退出；覆盖卖出与减半复核整仓退出会提高卖出频率。实盘跟单更新后，worker 未发布红灯快照时会暂停全部新实盘买单。
- **入口**：`modules/strategy_hermes/ratchet_v22.py`（`validate_revision`、`revision_upgrade_allowed`、`SYS_RISK_DEFAULTS`、`overlay_lines/overlay_reason`、`overnight`）、`account_v22.py`（`report`、`quote`、`book_buy_fill`、`book_sell_fill`、`sys_risk`、`switch_revision`）、`risk_v22.py`（`premarket`）、`stage2/intraday_breadth.py`、`stage2/daily_trend.py`、`stage2/v22_replay.py`、`stage2/v22_worker.py`、`stage2/v22_inputs.py`、`stage2/market_snapshots.py`、`runtime.py`、`v22_views.py`、`qmt_bridge/live_follow.py`、`tools/monthly_daily.py`、`web/app.js`、迁移 `0030.sql`；测试 `tests/test_sys_risk_state.py`、`tests/test_intraday_breadth.py`、`tests/test_engine_v22.py`（`V221Engine`）、`tests/test_v22_freeze_rules.py`（`V221Revision`、`V221Switch`）、`tests/test_live_follow.py`（`SysRiskTests`）、`tests/test_monthly_daily.py`。
- **验证（调测服务器）**：基线 `40ea665` 全量 1250 例 OK（9 跳过）；`84fb162` 迁移测试 OK、全量 1298 例 OK（9 跳过）、ETF v3.2 验收 OK、前端 39 项通过；GitHub 验收与镜像构建通过。发布后执行机核对：模拟账户现金 36788.12、档位、两笔持仓、1 笔待处理订单、修订与回执数与发布前一致，全景接口返回 `intraday_risk`，worker 心跳含 `intraday_sys_risk`。真实开盘啦 018/041 采集一分钟：018 `5235/312`（与生产 21:09 记录一致），041 5 页 243 个板块完整，物理请求 6 次与 `collection_requests` 6 行一致，快照写入 `stock-v4:test:v221-real:snap:hermes:intraday_risk`。全链路回放（真实代码路径、供应商应答为构造的分钟序列、产品准入门控在回放中旁路）：待切换启动→盘前切换→515220.SH 震荡档非多头跳过（真实日线 `MA20_now 1.15825 < MA20_prev 1.15925`）→红灯 B/升级 AB→待买撤单、10:35 禁买→解除→次日红灯 B→覆盖减半（`trigger_target 0.022`）并初始化移动止盈→14:30 红灯买入 `fast_exit`→次日盘前套弱势档（止损 0.020）→Redis 两个快照→`live_follow` dry_run 记录 RED、状态未知、`DATA_STALE_SILENT` 与永久跳过；132 分钟物理请求 792 次与请求记录一致。
- **日线覆盖（生产 12/08 数据）**：12/08 五轮 21 个候选中只有 4 个 `READY`。`etf_statistics_daily` 每次最多 24 只轮转，且前一交易日收盘行在次日约 10:05 才入库，09:35 轮次多为 19 日覆盖，按方案记 `UNKNOWN` 放行。
- **待办**：执行机跑满 v2.2 最后 2 笔已核费用周期并导出基线后，按发布步骤 B3 改 `MODEL_STRATEGY_REVISION_CONFIG` 为 `v221-*`；`hermes-live-follow` 单独更新并 dry_run 至少 1 个交易日后经人工批准恢复 `full_auto`；月报采集容器需按新脚本版本重新部署后，大类映射与共用纯函数生效；P1 阈值尚无历史分钟回测；B 条件解除后若仍低于峰值 25pp 会在下一样本重新点亮，需决定是否接受。
- **说明文档**：[现行策略 6.5 与 8](strategy-and-architecture.md)、[v2.2 模拟账户](hermes-simulation-v2_2.md)、[QMT 实盘链路](qmt-live-shm.md)、[月度复盘](monthly-review.md)、[数据更新](data-updates.md)。

## 2026-12-07 · 研判技能改为在 OCTOP 技能列表维护并由守卫逐次注入

- **阶段**：已发布到执行服务器（2026-12-07 收盘后）。OCTOP 守卫挂载 `.stock-qq/efc0e3e/`，专家系统提示改为标记（原全文备份在工作区 `.octop/system-prompt.before-marker.md`），上次可用版本由当前 r1.2 技能初始化（SHA-256 `6767ce3b…`）；应用 `efc0e3e`（构建 47786316576，发布记录 `417e5aa9…`）。
- **生产验证**：经 OCTOP 后台对话执行 14:30 任务，守卫记录 `STOCK_NATIVE_SKILL slot=14:30 sha256=6767ce3b… source=workspace`，模型调用的系统提示由 3,277 tokens 加 2,502 tokens 技能列表变为 3,768 tokens 且无技能列表，服务端按幂等返回已发布回执。经界面同一保存接口写回技能后，工作区文件即被更新。
- **发布过程**：第一次 `release.sh apply` 在停止旧 worker 后因 `OOMKilled=true` 中止（15:28 worker 内一个 Python 子进程用到约 3 GB，超出 3,072 MB 限额被内核结束；12-03 09:48 有同类记录），已用 `release.sh recover` 恢复上一版本，再次发布成功。该内存问题与本次改动无关，待单独排查。
- **变更前**：研判规则是专家数据库中的 `system_prompt`，由 `tools/configure_octop_native.py` 写入，OCTOP 界面不可查看或编辑。界面「技能列表」中的 `a-share-hotspot-scout` 是工作区副本，因缺少文件头被技能加载器跳过，修改不生效。READY 指令带仓库技能的 SHA-256，运行时无程序核对。
- **变更后**：
  - 专家系统提示改为标记 `<<STOCK_NATIVE_RESEARCH_SKILL>>`。守卫在每次研判调用模型前读取工作区技能全文替换标记，并移除专家无法使用的技能列表说明；资料维护与新闻专家不受影响。
  - 技能检查：UTF-8、2,000～64,000 字节，包含 `stock_hermes_submit`、`etf_choices`、`evidence_refs`。通过的版本另存为 `stock-native-skill.last-good.md`；当前技能不可用时使用该版本并记 `STOCK_NATIVE_SKILL_FALLBACK`，都不可用时本轮以 `STOCK_NATIVE_SKILL_UNAVAILABLE` 失败。
  - 每轮记录所用技能的 SHA-256、字节数和来源（`STOCK_NATIVE_SKILL`）。READY 指令不再带摘要。
- **影响范围**：研判规则内容不变（r1.2）。此后在 OCTOP 界面修改技能即作用于下一次研判调用；提交字段或契约变化仍需后端同步发布。仓库技能文件作为初始安装与存档。
- **入口**：`deploy/octop_native_guard.py`（`research_skill`、`_with_research_skill`）、`modules/strategy_hermes/stage2/research_contract.py`（`native_system_prompt`、`skill_body`、`compact_instructions`）、`tools/configure_octop_native.py`、`tools/octop_native_local.py`；测试 `tests_octop/test_native_guard.py`、`tests/test_native_configuration.py`、`tests/test_priority_guard.py`。
- **说明文档**：[OCTOP 原生研判](octop-native-automation.md#配置与验收)、[现行策略 2.1](strategy-and-architecture.md#21-冻结输入与发现顺序)、[研判技能维护流程](octop-research-skill-maintenance.md)（含只读核查工具 `tools/check_octop_research_skill.py`）。

## 2026-12-07 · 原生研判按强弱保留板块、紧凑分析视图、顺位检查对齐与单次模型时限

- **阶段**：已发布到执行服务器（2026-12-07 收盘后）。应用 `f10a69e`（构建 47751180701，发布记录 `0f0d091c…`）；OCTOP 守卫挂载 `.stock-qq/f10a69e/`，研判专家系统提示为技能 r1.2（SHA-256 `fd580d86…`），五个研判任务 ID 不变。首个生效轮次为 2026-12-08 09:35，待用真实轮次核对分析包大小、单次耗时、首次提交通过率和移出记录。
- **变更前**：
  - 每轮带入全部活动方向。技能 r1.1 规定只有当轮 `mx:` 新闻条目证伪原逻辑才能判「退潮」，而轮次内新闻检索默认关闭，自 11-26 起「退潮」为 0 次，转弱方向只进不出。12-07 有 43～45 个板块，分析包 294,801～307,000 字节，接近 330,000 字节上限。
  - OCTOP 守卫要求每个选了 ETF 的板块都给全轮唯一 `buy_priority`，与技能 r1.1 及发布逻辑（只有新增、加强可进入买入队列，未给顺位排队尾）不一致。12-02 至 12-04 完成的轮次中 11 次首次提交被 `ETF_FIELDS_INVALID` 打回，被打回的 37 个板块次（维持 14、减弱 11、加强 12）都未给顺位，返工使每轮多 1.5～3 分钟。
  - 守卫单次模型调用上限 120 秒，READY 后的研判调用常用 60～120 秒；12-07 09:35 等轮次因此超时失败（OCTOP 在 120 秒取消请求，供应商侧记录为 `client_gone` / `context canceled`）。
- **变更后**：
  - `strength-retention-v1`（`HERMES_DIRECTION_RETENTION=on`，默认）：原生轮次计算完 ETF 事实后，只保留持仓或待买、当轮新发现、上轮新增或加强、强于全市场板块涨幅中位数、当轮上涨且有 `READY` ETF 的板块。至多 30 个，持仓和待买始终保留，其余按 `READY` ETF、ETF 映射或候选、当轮涨幅排序。ETF 白名单（`etf_taxonomy`）板块强于中位数时新增进入研判。未入选且有当轮观测的活动方向在报告发布的同一事务中移出轮动链，记 `AUTO_RETIRED_NOT_STRONG` 或 `AUTO_RETIRED_CAPACITY`，保留原 phase、streak 和移出报告编号；无观测只跳过；无中位数不筛选。保留明细记在 `input_meta.octop.discovery.retention`，回放按报告重建。
  - 模型视图 `compact-tables-v1`：共用值写入 `shared`，与顶层相同的契约字段不在板块内重复，个股依据和观察 ETF 改为 `columns`/`rows` 表格，观察 ETF 保留代码、代表性状态、档位、已知暴露和持仓标记，名称在 `etf_reference`，空值省略。决策引用的字段名与取值不变，330,000 字节上限不变。
  - 守卫只检查 ETF 字段格式，`buy_priority` 可省略；填写时须为全轮唯一正整数。单次模型调用上限 120 秒改为 240 秒，整轮 600 秒和 20 次调用不变。
  - 技能升至 r1.2（输入格式说明、240 秒）。方向保留由程序完成，技能不另述规则：冻结回放中加入保留说明会改变模型对「加强」的取舍，已删除。`scoped-facts-v2.txt` 是旧提示版本 `scoped-facts-v2` 的冻结指令，按“提示语义变更须用新版本”保持原样；现行轮次使用 `eligible-entries-v1` 指令，不读取该文件。
- **参数与单位**：中位数为截点前当日有效板块 `return_ratio` 的中位数（比例值）；保留上限 30 个板块；单次模型时限 240 秒。
- **影响范围**：只作用于新创建的原生轮次；已冻结的 READY 任务、已发布报告和历史回放不变。持仓退出、待买复核、账户准入、资金与 T+1 规则不变。被移出的方向不再进入 ETF 资料维护的活动方向优先级，工作台在已移出方向中展示。回退：设 `HERMES_DIRECTION_RETENTION=off` 恢复带入全部活动方向；守卫与技能回退到上一版资产。
- **冻结数据验证**（12-01 至 12-07 共 19 轮，执行服务器只读导出）：分析包由 180K～312K 字节降至 83K～152K 字节（原值的 27%～66%）；历史 37 个进入买入队列的板块全部保留；被剔除的可交易板块均为当轮下跌、按规则不能进入买入队列的板块。真实模型回放（`deepseek-v4.1-flash`，与生产同一供应商，执行服务器调用）：
  - 单次研判耗时：12-07 09:35 旧输入 152.4 秒（复现 120 秒超时），新输入 63.4～72.9 秒；12-04 13:05 由 117.6 秒降至 53.2 秒；12-03 14:30 旧输入 76.5～229.3 秒，新输入 52.5～174.1 秒。输入 token 由 7.8 万～10.9 万降至 4.8 万～6.0 万。
  - 全部回放均以 `tool_calls` 结束，覆盖全部输入板块，引用、ETF 代码和顺位格式校验无问题。
  - 共同板块的状态一致：12-07 09:35 25/25（第二次 23/25），12-04 13:05 23/24，12-02 09:35 26～27/28，12-03 14:30 19～22/27。12-03 14:30 旧输入重复 4 次时「加强」为 8、5、3、1 个，新输入各组合为 0～4 个，处于同一波动范围；该波动在旧输入下同样存在，属于现有模型的不稳定性。
- **入口**：`modules/strategy_hermes/stage2/discovery.py`（`market_median`、`etf_mapped_sectors`、`strong_etf_sectors`、`retain_directions`）、`stage2/octop_analyst.py`（`prepare(retain=True)`）、`stage2/native_rounds.py`（`direction_retention_enabled`、`_compact_transport`）、`ledger.py`（`_retire_directions`）、`stage2/postgres.py`（发布事务内移出）、`deploy/octop_native_guard.py`、`skills/a-share-hotspot-scout/SKILL.md`；测试 `tests/test_direction_retention.py`、`tests/test_compact_transport.py`、`tests_octop/test_native_guard.py`。
- **说明文档**：[现行策略 2.1](strategy-and-architecture.md#21-冻结输入与发现顺序)、[研判到买卖链路](hermes-研判到买卖链路.md)、[OCTOP 原生研判](octop-native-automation.md)。

## 2026-12-06 · 解耦 LEFT/RIGHT 原始榜与形态筛选互斥锁并增加形态筛选水印缓存

- **阶段**：开发与隔离验收中，待构建发布并按时间顺序重算近 7 个交易日评分。
- **变更前**：
  - 所有 `/api/v2/workspace/left-right-info` 请求（包括默认的 `structure_mode=ALL` 原始榜）共用 `ScreenReader` 单槽位进程锁（`BoundedSemaphore(1)`）；切换 `STARTUP`/`PULLBACK` 进行全市场扫描期间，切回原始榜、翻页或切换 LEFT/RIGHT 标签页均会被拒并返回 `503 SCREEN_BUSY`。
  - `read_structure` 以 `SCREEN_CHUNK=250` 循环并二次调用 `score_gate`，且翻页、搜索或重复切换同一筛选条件时无结果缓存，每次都完整重算。
  - 前端在 `api()` 中未映射 `SCREEN_BUSY`/`SCREEN_UNAVAILABLE`/`HTTP_BUSY`，发生互斥冲突时仅显示英文错误码或通用“评分读取失败”。
- **变更后**：
  - `workspace_web.py` 按 `left_right_info._query` 区分模式：仅 `structure_mode != "ALL"`（`STARTUP`/`PULLBACK`）走 `ScreenReader` 独立子进程；`structure_mode=ALL` 直接走轻量数据库分页查询，不被形态筛选阻塞。
  - `left_right_views.py` 拆分为 `compute_structure` 与 `finalize_structure`，调整 `SCREEN_CHUNK=1000` 并向 `screen_saved` 复用前置 `score_gate` 判定；`screen_reader.py` 在工作子进程内保留最多 16 项按 LR 相关表水位（`left_right_assessments`、`supplier_batches(api='daily')`、`supplier_market_batches(provider='tushare', endpoint IN ('adj_factor','stock_basic'))`、`snapshot_state(left_right_eod*)` 及种子文件修改时间）校验的 LRU 缓存，避免盘中无关开盘啦 `018`/`072` 采集触发缓存失效，命中时直接切片分页。
  - `web/app.js` 增加 `正在全市场筛选形态（首次计算约需数秒）…` 加载文案与 `SCREEN_BUSY`/`SCREEN_UNAVAILABLE`/`HTTP_BUSY` 中文错误提示。
- **影响范围**：仅优化 `GET /api/v2/workspace/left-right-info` 查询路径与前端提示，不改变 `structure_watch_v2` 筛选条件、评分公式、研判、ETF 准入或模拟/实盘账本，无数据库迁移。
- **入口**：`modules/strategy_hermes/workspace_web.py`、`modules/strategy_hermes/left_right_views.py`、`modules/strategy_hermes/screen_reader.py`、`web/app.js`、`tests/test_market_stream.py`、`tests/test_left_right_ui.mjs`。
- **说明文档**：[LEFT/RIGHT 盘后评分与热门板块](left-right-hot-sectors.md)。

## 2026-12-05 · 止盈止损门限可在工作台修改（门限版本）

- **阶段**：开发完成，发布到执行服务器；尚未提交任何门限修改，账户仍使用版本 0（代码默认值）。
- **变更前**：三档 16 项退出参数写死在 `ratchet_v22.PARAMETERS`，只能改代码发布；每天盘前按档位重算且只收紧。
- **变更后**：
  - 工作台「系统管理 → 止盈止损门限」编辑三档参数，预览对每个持仓的影响（新旧止损价、移动止盈价、目标线、持有上限，按最新价是否立即触发），勾选确认后提交。
  - 提交存为 `exit_parameter_sets` 中的版本（迁移 `0029`，按账户命名空间编号）。交易日 08:55 前提交当天生效，之后提交在下一交易日生效；生效前可撤销，再提交会替换待生效版本。
  - worker 在生效日 09:00 盘前事件里应用：换掉账户里的 `parameters`，记 `parameters_version`，并按新表直接重算已有持仓（硬止损放宽、收紧都直接采用，隔夜复核抬高的 `成本×0.995` 保留；已启用的移动止盈按峰值重算；保本价不变；已完成的减半不重复）。之后每天的盘前重算照旧只收紧。
  - 新开仓和重算后的持仓带门限版本号，已平仓周期按版本分组统计胜率。
  - 接口：`GET /api/v2/workspace/exit-thresholds`、`POST …/exit-thresholds/preview`、`POST …/exit-thresholds`、`POST …/exit-thresholds/cancel`。
- **影响范围**：不提交新版本时行为与之前相同。实盘按模拟账户卖出跟随，门限修改通过模拟账户影响实盘。待卖订单、研判、准入和资金规则不变。账户启动配置不变，重启不受影响。
- **入口**：`modules/strategy_hermes/exit_thresholds.py`、`ratchet_v22.py`（`normalize_parameters`、`apply_parameters`）、`risk_v22.py`、`account_v22.py`、`stage2/v22_worker.py`、`workspace_web.py`、迁移 `0029.sql`、`web/exit-thresholds.js`。
- **说明文档**：[现行策略 6.1](strategy-and-architecture.md)、[v2.2 模拟账户](hermes-simulation-v2_2.md)、[QMT 实盘链路](qmt-live-shm.md)、`CLAUDE.md`（门限修改由系统按版本记录，不必每次改文档）。
- **计划**：实盘策略切换暂缓，写入[未来开发计划](plans/live-strategy-switch.md)。

## 2026-12-06 · LEFT 评分与开盘啦彻底解耦（left_v3.2_tushare_adj）

- **阶段**：开发与隔离验收完成，待镜像构建与生产发布。
- **变更前**：
  - `left_v3.1.2_adj` 的 `relative_strength`（占 LEFT 总分 15%）依赖开盘啦 `046` 前一日主板块与 `041`/`042` 五日涨跌幅，若开盘啦缺数或延迟则导致对应个股 LEFT 评分缺项置空；`_database_context` 需额外读取 `prior` 日期的 `046` 成员。
- **变更后**：
  - 启用新版 `left_v3.2_tushare_adj`（`left_right_info.py` 保留 `left_v3.1.2_adj` 历史读取兼容，RIGHT 保持 `right_v3.1.2_adj`）。
  - 删除弃用的开盘啦板块打分函数 `_sector_inputs` 及 `prior_links` 逻辑，新增 `_tushare_sector_inputs`：使用 Tushare 已入库申万行业成员（`index_member_all`，优先申万二级 `l2_name`，空时回退一级 `l1_name`，按 `in_date`/`out_date`/`observed_at` 时点过滤）与成分股 5 日复权收盘价（`supplier_daily_bars` × `supplier_lr_features.adj_factor`）计算等权平均收益。
  - 开盘啦 `046` 仅按每个板块最新 1 个日期加载并搭配 `_board_display_names` 填充 `links`，供「热门板块」页展示高分股票关联；开盘啦缺失不再阻塞 LEFT/RIGHT 评分。
- **影响范围**：LEFT 评分切换至 `left_v3.2_tushare_adj`（个股 30 日历史曲线在切换日按既定规则断线）；热门板块股票关联功能保留；研判、ETF 准入与模拟/实盘账本不变；无数据库迁移。
- **入口**：`modules/strategy_hermes/stage2/left_right_eod.py`、`modules/strategy_hermes/left_right_info.py`、`tests/test_left_right_eod.py`、`tests/test_lr_context_query.py`、`tests/test_left_right_backfill.py`。
- **说明文档**：[现行策略与系统架构](strategy-and-architecture.md)、[LEFT/RIGHT 盘后评分与热门板块](left-right-hot-sectors.md)。
- **验证**：
  - 调测机隔离 PG+Redis 运行 `test_lr*.py`（65/65）、`test_left_right*.py`（81/81）、`test_hot_sectors_info.py`（12/12）、`test_data_updates*.py`（47/47）与 `tools.etf_v32_acceptance`（42/42）全部通过。
  - 生产库只读基准验证：`index_member_all`（131 个申万二级行业）覆盖 2026-12-04 成交股 `5,577/5,578`（有效成分股 `5,920/5,920`），5 日复权等权计算 SQL 耗时 `2.986s`。

## 2026-12-06 · 优化 LR 盘后 046 板块成员查询，消除 20s statement_timeout（QueryCanceled）

- **阶段**：开发与隔离验收完成，待镜像构建与生产发布。
- **变更前**：
  - `left_right_eod._database_context` 在单条 SQL 内拉取最近 3,000 页开盘啦 `046` 板块成员页（约 400 MB TOAST JSONB、70.3 万行成员）并全量解压展开，实测耗时 18.8–22.7s，频繁触发 `postgres.py` 的 `20s` `statement_timeout`（`QueryCanceled`），导致日更或年更触发的全市场 `daily_assessment` 重算失败。
- **变更后**：
  - 将 `_database_context` 的 046 成员加载拆为两阶段 `_load_membership_rows`：先用 `_MEMBERSHIP_METADATA_QUERY` 读取最多 3,000 条 `(batch_id, scope, collected_at)` 元数据（不触碰 TOAST `body`）；按板块优先选取最近 2 个日期（覆盖 `day` 与 `prior`）的批次，通过主键 `batch_id = ANY(%s)` 每批最多 400 页分块解压（`_MEMBERSHIP_BATCH_QUERY`）。
  - 复用 `_complete_membership_groups` 完整性规则检查已加载批次；仅当个别板块前 2 个日期不完整时，再补拉该板块更早日期的批次，并保持最终输出顺序与原查询一致。
- **影响范围**：只优化 `left_right_eod._database_context` 的数据库读取方式，输出结构与业务语义与原查询完全等价；无数据库迁移，研判、下单与模拟/实盘账本不变。
- **入口**：`modules/strategy_hermes/stage2/left_right_eod.py`（`_MEMBERSHIP_METADATA_QUERY`、`_MEMBERSHIP_BATCH_QUERY`、`_complete_membership_groups`、`_load_membership_rows`）、`tests/test_lr_context_query.py`。
- **验证**：
  - 调测机隔离 PG+Redis 运行 `test_migration_upgrade.py`（1/1）、`test_lr*.py`、`test_left_right*.py`、`test_data_updates*.py`（47/47）及 `tools.etf_v32_acceptance`（42/42）全部通过。
  - 执行机只读基准对比原 3,000 页查询（`20.321s`）与按板块前 2 日分批（514 页，单次解压 `3.932s`），`links`、`names` 与 `prior_links` 逐项完全一致。

## 2026-12-06 · 数据更新适配月更分页上限与新三板代码过滤

- **阶段**：开发与隔离全链路验收完成，待镜像构建与生产发布。
- **变更前**：
  - `dc_member`（概念成分）仅按 `trade_date` 以 `limit=4000` 连续递增 `offset` 翻页；单日成分超过 104,000 行时在 `offset=104000` 触发上游 `offset <= 100000` 限制（`code=50101`）并报错 `SOURCE_REQUEST_FAILED`。
  - `share_float`（限售股解禁）对范围内全部 `ts_code` 强制校验 A 股正则 `[0-9]{6}\.(SH|SZ|BJ)`；上游返回新三板无后缀 `87xxxx` 代码时整批报错 `SOURCE_STOCK_CODE_MISSING`。
- **变更后**：
  - `data_updates_collect.py` 为 `reference_pages` 增加有界分页辅助 `_reference_pages_bounded(..., max_offset=MAX_PROVIDER_OFFSET)`；`dc_member` 在触及 `offset=100000` 截断上限后，先拉取当日 `dc_index` 板块清单：若已翻页结果按 `ts_code` 单调非递减，则丢弃可能截断的末尾板块并仅按 `ts_code` 补拉末尾边界板块与未覆盖板块，否则按 `dc_index` 全量板块拉取，最后按 `(trade_date, ts_code, con_code)` 去重。
  - `share_float` 在规范化前按 `NEEQ_CODE`（`40`/`43`/`83`/`87`/`88` 开头 6 位，含可选 `.NQ`）过滤新三板记录并计入 `details.excluded_out_of_scope` 与 `details.excluded_neeq`；北交所 `.BJ` 代码与非新三板非法代码校验保持不变。
- **影响范围**：只影响工作台「数据更新与补采」月更（`dc_member`、`share_float`）采集与规范化；研判、ETF 准入、模拟账户、实盘跟随与日更/周更/基础资料/年更不受影响，无数据库迁移。
- **入口**：`modules/strategy_hermes/data_updates_collect.py`、`tests/test_data_updates_collect.py`。
- **说明文档**：[数据更新与补采](data-updates.md)。
- **验证**：
  - 调测机隔离 PG+Redis 运行迁移测试 `test_migration_upgrade.py`（1/1 通过）、`test_data_updates*.py`（47/47 通过）、全量单测（1,206/1,206 业务用例通过，另 1 项迁移重入校验已在独立空库单独通过）及 `tools.etf_v32_acceptance`（42/42 通过）。
  - 调测机隔离库对接新数据源 `http://data.000666.site/dataapi` 实测 `2026-12` 月更全链路（`execute_update`）：耗时 `111.01s`，`dc_member`（`2026-12-04`）发出 `70` 次 `dc_member` + `1` 次 `dc_index` 请求，入库 `107,899` 行覆盖全部 `1,094` 个板块；`share_float`（`2026-12`）过滤 `17` 条新三板记录，入库 `21,522` 条。

## 2026-12-05 · 清理弃用方案与文档

- **阶段**：仓库整理，生产容器与实盘服务不变。
- **删除的代码**：
  - 旧 QMT 执行通道：worker 内的 `qmt_sftp` 执行后端（`qmt_bridge/integration.py`、`server.py`、`service.py`、`strategy.py`）、Windows SFTP 接收与原生模型演练链（`runner`、`local`、`paper`、`native`、`native_runner`、`embedded_*`、`first_trial`、`trial_windows`、`auto_windows`、`operator_link`）、旧面板与观察/演练工具（`panel`、`observation*`、`rehearse`、`protect_rehearse`、`batch_*`、`link_alerts`、`probe`、`shm_demo`）、已停用的信号桥 `signal_bridge.py` 及其示例配置，以及对应测试和夹具。`RedisSnapshotStore` 移入 `live_follow.py`。
  - `v22_worker.py` 只接受 `HERMES_EXECUTION_BACKEND=sim`，其他取值启动即报错。
  - 根目录旧面板启动器 `启动交易链路控制台.cmd`、`启动自动联调控制台.cmd`；现行控制台为 `启动全自动交易控制台.cmd` / 安装包。
  - 已完成阶段的一次性脚本：`tools/` 下的首笔实盘、QMT 演练回放、v2.2 切换演练、退出影子回放、P2 成本核对、ATR 重建、Stage2 OCTOP 中继、三日触达导出。
- **删除的文档**：`docs/archive/`、`hermes_qmt_sftp.md`（旧通道主文档）、`qmt-development-log.md`、`qmt_access_review_20261128.md`、`native_runner_auto对接改造方案.md`、`全自动交易蓝图.md` 和 6 份 QMT 验收 JSON。现行协议并入 [QMT 实盘链路](qmt-live-shm.md)。
- **更新的文档**：[现行策略与系统架构](strategy-and-architecture.md)（去掉按日期追加的段落，顺位复核并入 2.2，架构表增加实盘链路）、[发布手册](../deploy/README.md)、[v2.2 模拟账户](hermes-simulation-v2_2.md)、[ETF 代表性](etf-v3.2.md)、`README.md`、`AGENTS.md`、`CLAUDE.md`。本记录中指向已删除文档的链接改为纯文本，原文可在 Git 历史查阅。
- **未改动**：执行服务器上已停用的 `hermes-signal-bridge.service` 和 `/opt/hermes-signal-bridge/qmt_bridge/signal_bridge.py` 仍在，现运行的 `hermes-live-follow` 仍从该目录导入它；下次按 [QMT 实盘链路 §5](qmt-live-shm.md) 安装新版 `live_follow.py` 后即不再依赖。

## 2026-12-05 · 复核报告改为手动生成

- **阶段**：开发完成，发布到执行服务器。
- **变更前**：worker 每 5 分钟检查一次，北京时间每周一 16:00 之后自动把最新一份已发布报告写入 `runtime/tmp/worker/reports/latest-report.json`，每周只写一次。
- **变更后**：
  - 取消定时生成。「轮动与机会」页的「复核报告」卡片新增「生成报告」按钮，点击后调用 `POST /api/v2/workspace/review-report`（不接受请求体，发布暂停时返回 503）。
  - API 只登记请求：`snapshot_state` 中 `dataset='review_report_request'` 的一行，状态为 PENDING / RUNNING / SAVED / FAILED。已有等待或生成中的请求时直接返回该请求（200），新请求返回 202。
  - worker 每 5 秒检查请求，把当时最新一份已发布报告写入原文件，元数据增加 `trigger=MANUAL` 和 `request_id`。没有报告记 `NO_REPORT`；临时空间不足等失败记录错误类型并保留原文件。worker 重启时会用原请求编号重做 RUNNING 状态的请求。
  - `GET /overview` 的 `weekly_report` 改名为 `review_report`，增加 `trigger` 和最近一次请求 `request`。页面在请求未完成时每 3 秒刷新一次。
- **影响范围**：只改复核副本的触发方式；文件路径、格式和报告内容不变。研判、下单、卖出和账本不变。无数据库迁移，沿用已有 `snapshot_state` 表。
- **入口**：`modules/strategy_hermes/review_report.py`（原 `weekly_report.py`）、`runtime.py`、`workspace_web.py`、`web/app.js`。
- **回退**：回退到上一版镜像即恢复每周一 16:00 自动生成；遗留的 `review_report_request` 行不被旧版读取。

## 2026-12-05 · 共享内存实盘链路（live_follow / pending_relay / SHM v2）

- **阶段**：开发完成、离线验证；执行服务器保持 dry_run，实盘由控制台「连接」启用。
- **变更前**：信号桥 `hermes-signal-bridge` 按模拟份额 × 0.01 差分、固定 6 只白名单、从不发撤单、买单失败后可重发；共享内存代码只在本机；控制台通道②锁定。
- **变更后**：
  - 新组件 `qmt_bridge/live_follow.py`：只跟上线后新开的周期；`k = 上一交易日收盘快照的策略可用资产 / 50,000`，周期首次买入冻结；只卖本链路自有份额；撤单由服务器计时发出（买 10 秒、普通卖 8 秒、14:57 清扫、控制台断开）；买单终结后不补买；开盘与收盘快照核对；单笔/单日保险丝。
  - 新组件 `qmt_bridge/pending_relay.py`（Windows）：SFTP → 共享内存 v2 → QMT；QMT 日志 → v2 回执与心跳。
  - 共享内存协议 v2（段名 `hermes_signal_v2`，头部含中转心跳、链路状态、保险丝）；QMT 下单模型 `HSHM-2.0.0` 支持撤单；只读模型 `HPOS-2.0.0` 增加委托明细；持仓同步每日上传收盘快照。
  - 控制台通道②：连接 / 暂停新开 / 断开。
  - `AGENTS.md` 硬约束第 3、7、8 条改为共享内存链路与服务器撤单。
- **影响范围**：不改变 v2.2 研判、准入、档位、预算、止盈止损和模拟账本；策略准入不再受信号桥白名单限制。
- **入口**：`qmt_bridge/live_follow.py`、`qmt_bridge/pending_relay.py`、`qmt_bridge/relay_control.py`、`qmt_bridge/shm_*.py`、`qmt_bridge/qmt_position_readonly_model.py`、`qmt_bridge/sync_panel.py`、`tools/qmt_pos_sftp_sync.py`、`deploy/hermes-live-follow.service`。
- **说明文档**：[共享内存实盘链路](qmt-live-shm.md)。
- **验证**：本机 Windows 单元与端到端用例（含真实共享内存与 QMT 模型）通过；调测服务器全量用例与 `main` 相同（85 个既有环境错误，新增 0）。
- **待办**：券商直连后核对只读模型委托字段与撤单回报；周一首笔买单、首笔撤单实盘验证。

## 2026-12-05 · 「研判对比」页提速与改版

- **问题**：页面打开要等 8 秒以上。原因是新闻接口统计「新闻发现的板块」时逐份读取报告全文（32 份报告共 467 MB），其余接口均在 0.3 秒内。
- **变更**：
  - 报告的 `discovery` 记录在收盘投影时复制到 `candidate_rounds.discovery`（迁移 `0028.sql`），新闻接口改读这一列。
  - 页面只保留收益对比：顶部指标、累计收益对比图（参照「大盘全景」的图表样式）、按队列位置对比、按新闻热度对比。
  - 逐条候选和逐轮对照改为导出 CSV，新增 `GET /candidate-validation/export`。
  - 新闻窗口、新闻时效和板块热度移到「运行状态」页。
- **影响范围**：只改读取和展示；研判、下单、卖出和标签口径不变。
- **入口**：`stage2/candidate_outcomes.py`、`stage2/news_rounds.py`、`stage2/rule_engine.py`、迁移 `0028.sql`、`workspace_web.py`、`web/app.js`、`web/style.css`。
- **说明文档**：[研判对比](candidate-validation.md)、[新闻窗口](news-pipeline.md)。

## 2026-12-05 · 「研判对比」页统一新旧规则称呼

- **变更**：「AI 研判 / 规则引擎」改称「旧规则（AI 研判，现行下单，纯数据不读新闻）/ 新规则（规则打分 + 新闻热度，影子）」，新增「新旧规则的区别」表；新闻热度表注明只看旧规则买入队列，用来检验新闻分是否有效。导出文件的列名同步修改。
- **影响范围**：只改页面文字和导出列名。
- **入口**：`web/app.js`；说明见[研判对比](candidate-validation.md)。

## 2026-12-04 · 新闻发现板块（影子）、时效指标，删除 098 链接

- **阶段**：新闻驱动改造 F3（影子）与 P2 观察指标。
- **变更前**：新闻热度只在新闻页展示；计划书第 6 节的「新闻领先价格」「盘前批价值」没有计算；098 链接文件已放到执行服务器但未使用。
- **变更后**：
  - 轮次准备读取当天最近一次新闻热度，挑出至多 4 个价格发现未选中的热点板块。开关 `STOCK_NEWS_DISCOVERY`：默认 `shadow` 只写进报告 `discovery.news_led`；`on` 加入研判板块；`off` 不读。
  - 「研判对比」页新增「新闻时效」表：新闻领先价格比例、盘前批热度前 10 的当日分位和收涨占比、记录了新闻候选的轮次数。
  - 删除执行服务器上未使用的 098 链接文件。
- **影响范围**：默认 `shadow` 不改变研判输入、顺位、下单和卖出；报告的 `discovery` 多三个字段（`news_mode`、`news_window`、`news_led`）。切到 `on` 会增加当轮研判板块数（至多 4 个）。
- **入口**：`stage2/discovery.py`、`stage2/octop_analyst.py`、`stage2/news_rounds.py`、`web/app.js`、`deploy/docker-compose.automation.yml`、`deploy/release.sh`、`deploy/AUTOMATION.md`、`tests/test_news_pipeline.py`。
- **说明文档**：[新闻窗口](news-pipeline.md)、[研判到买卖链路](hermes-研判到买卖链路.md)、[现行策略与系统架构](strategy-and-architecture.md)、[自动研判部署](../deploy/AUTOMATION.md)、[改造计划说明书](plans/news-etf-plan.md)。
- **验证**：调测机测试覆盖 shadow / on 两种模式和两项时效指标的计数。
- **待办**：观察期结束后根据「新闻领先价格」决定是否切到 `on`。

## 2026-12-04 · 新闻窗口接入 099 文章正文，启用 6 个新闻定时任务

- **变更**：097「明天炒什么」文章用 099（`Topic.InfoGet`）补正文，每窗口至多 3 篇，带 `ZSCode` 时按板块代码直连；096 翻页上限 8 → 12 页（12-04 用真实数据回放 N0 时 8 页未翻到窗口起点）。OCTOP「热点新闻研判」6 个定时任务按用户确认启用，12-07 08:50 起开始 5 个交易日观察。
- **影响范围**：只影响新闻窗口的采集；研判、下单和卖出不读新闻热度。099 原始页同样保留 180 天。
- **入口**：`stage2/news_collect.py`、`stage2/news_rounds.py`、`tests/test_news_pipeline.py`；OCTOP 由 `tools/configure_octop_news.py --apply --enable-cron` 启用。
- **说明文档**：[新闻窗口与板块新闻热度](news-pipeline.md)。
- **验证**：调测机用 12-04 真实数据回放 N0：099 请求 3 次全部成功；N0 盘前批能对应到板块的比例为 35.6%，低于计划的 50%，观察期内跟踪。

## 2026-12-04 · 规则引擎影子对照（新闻驱动改造 P3）

- **阶段**：P3 影子运行，`rule-engine-v1`。
- **变更前**：只能看到 AI 顺位的胜率，没有可复现的程序基准。
- **变更后**：收盘后 worker 用每轮冻结输入和当时的新闻热度按规则重算顺位草案（引擎 `RULE`），与 AI 候选一样打标签；「研判对比」页新增 AI 与规则对照和整页引擎切换。T+1 标签改为对所有引擎统一生成。
- **影响范围**：不进入发布、下单和卖出；不改变 AI 研判。每轮约多 1 次只读查询，交易日只在 15:10 后运行。
- **同批补充（P2）**：新闻窗口断源（`NEWS_SOURCE_DOWN`）和窗口失败（`NEWS_WINDOW_FAILED`）各类每天最多 1 条 QQ 状态通知，不含新闻正文。
- **入口**：`stage2/rule_engine.py`、`stage2/candidate_outcomes.py`、`native_mcp.py`、`qq_task_notices.py`、`stage2/news_rounds.py`、`web/app.js`、`tests/test_rule_engine.py`。
- **说明文档**：[研判对比](candidate-validation.md)、[现行策略与系统架构](strategy-and-architecture.md)。
- **验证**：执行服务器用 11-30 至 12-04 的 19 轮冻结输入试算（未写库）：状态一致约 72%，第 1 顺位相同 4 轮。
- **待办**：积累 10 个交易日后按标签校准阈值与权重；P4 再决定是否切换。

## 2026-12-04 · 新闻窗口与板块新闻热度（新闻驱动改造 P2）

- **阶段**：新闻驱动 ETF 穿透改造 P2；打分契约 `news-score-v1`，热度版本 `news-heat-v1`。
- **变更前**：P0 起轮次内不再查妙想，系统没有任何新闻输入；技能里的“新闻催化”无数据来源。
- **变更后**：
  - OCTOP 新专家「热点新闻研判」（`octop新闻分析/deepseek-v4.1-flash`，关闭思考）与 6 个定时窗口 N0–N5（08:50、09:28、10:28、12:58、13:58、14:23），调用新增的 `stock_news_prepare/status/submit`。
  - worker 新闻线程抓开盘啦 096（翻页）、095、097，妙想每日硬上限 40 次；程序预筛并按板块代码或 046 成员对应板块；专家逐条打分；程序计算并保存每个窗口的板块新闻热度快照。
  - 守卫识别新闻窗口指令，只放行新闻工具，每窗口最多 8 次模型调用。
  - 「研判对比」页新增新闻热度分组对比、新闻窗口时效表和板块热度表；接口 `GET /news-windows`。
  - 新闻数据和原始页保留 180 天，worker 每天 15:30 后清理。
- **影响范围**：研判、开仓顺位、下单、卖出和历史回放都不读取新闻热度，行为不变。新增迁移 `0027.sql`。OCTOP 需要更新守卫挂载并重建容器。
- **入口**：`stage2/news_collect.py`、`stage2/news_rounds.py`、迁移 `0027.sql`、`native_mcp.py`、`runtime.py`、`stage2/schedule.py`、`deploy/octop_native_guard.py`、`tools/configure_octop_news.py`、`skills/news-event-scorer/SKILL.md`、`workspace_web.py`、`web/app.js`。
- **说明文档**：[新闻窗口与板块新闻热度](news-pipeline.md)、[OCTOP 自动化](octop-native-automation.md)、[现行策略与系统架构](strategy-and-architecture.md)、[数据更新](data-updates.md)、[研判对比](candidate-validation.md)、[研判到买卖链路](hermes-研判到买卖链路.md)。
- **验证**：调测机隔离库用 12-04 真实开盘啦数据回放 N5 窗口：12-03 15:00 至 12-04 14:23 抓到 571 条，预筛保留 360 条，65.6% 能对应板块；用「octop新闻分析」真实打分 3 个 part，360 条全部有效、0 条驳回，热度前列为芯片、算力、存储、人工智能、通信。实测该供应商部分请求不遵守关闭思考（3 个 part 中 2 个返回思考 token）。
- **待办**：5 个交易日观察期后统计第 6 节的时效指标，再决定 P3 新闻分权重；098/099 接口待补正确链接。

## 2026-12-04 · 候选记录与 T+1 校验（新闻驱动改造 P1）

- **变更前**：没有记录每轮候选 ETF 的后续表现，无法判断 AI 的选择和顺位是否提高胜率。
- **变更后**：
  - 收盘后把每轮「新增」「加强」板块的候选 ETF 投影入库，包括选中、入队、对照组、顺位和降级原因。
  - 用 Tushare `fund_daily` 按交易日补齐日线，按 `touch-2.2-2.0-3d` 写入 T+1 和 3 日结果，并附账户是否成交。
  - 工作台新增「研判对比」页和 `GET /candidate-validation` 接口。
- **影响范围**：只新增表、后台任务和页面；研判、下单、退出和历史回放不变。每个交易日新增约 2 次 Tushare 请求。
- **入口**：`stage2/candidate_outcomes.py`、迁移 `0026.sql`、`runtime.py`、`workspace_web.py`、`web/app.js`、`web/index.html`。
- **说明文档**：[研判对比](candidate-validation.md)、[现行策略与系统架构](strategy-and-architecture.md)、[数据更新](data-updates.md)。
- **验证**：调测机隔离数据库跑通投影、标签和汇总；在执行机用生产 Tushare 配置实测 12-03 日线共 2 页、2,194 只基金。
- **待办**：发布后回填 11-27 以来的报告，并核对页面数据。

## 2026-12-04 · 开仓顺位一致性降级与研判输入精简（新闻驱动改造 P0）

- **阶段**：新闻驱动 ETF 穿透改造 P0，规则版本 `priority-demotion-v1`。
- **变更前**：AI 给出的顺位直接生效；每轮只有 6 个板块能写研判理由；READY 回执重复下发整份技能；10:35 等轮次在准备阶段同步查妙想。
- **变更后**：
  - 发布前复核顺位：未给顺位、缺理由、理由与结论矛盾，或所选 ETF 载体全部偏弱的「新增」「加强」板块降到队尾并记录原因，仍可买入。**顺位只决定先后，不决定能否买入。**
  - 研判名单扩到 10 个，持仓、待买和有可执行 ETF 的板块优先。
  - READY 只发契约和技能 SHA-256。
  - 轮次内默认不查妙想（`HERMES_ROUND_MX_QUERY`）。
  - 技能更新为整改版 r1.1。
- **原因**：AI 判断与自身理由矛盾，顺位缺理由；在不削弱现有开仓机制的前提下记录这些问题，为 P1 的「按顺位统计 T+1 胜率」提供标签。
- **影响范围**：新冻结的轮次。历史报告、已有订单与持仓、退出规则不变。
- **入口**：`modules/strategy_hermes/stage2/priority_guard.py`、`compact_research.py`、`octop_analyst.py`、`research_contract.py`、`native_rounds.py`、`web/app.js`、`skills/a-share-hotspot-scout/SKILL.md`。
- **说明文档**：[现行策略与系统架构](strategy-and-architecture.md)、[研判到买卖](hermes-研判到买卖链路.md)、[OCTOP 自动化](octop-native-automation.md)。
- **验证**：
  - 调测机隔离 PostgreSQL / Redis 上跑通全量单测与前端检查。
  - 18 轮真实报告离线回放：41 个排队板块全部保留，35 个降级，3 轮前 3 名顺序变化。
- **待办**：专家系统提示的安装与读回在发布时完成；P1 起记录每只候选 ETF 的顺位、降级原因和 T+1 结果。

## 2026-12-02 · Web 实盘展示数值统一保留两位小数

更新 `web/app.js` 中概览实盘摘要与“实盘记账”页对总资产、可用资金、市值、浮盈、已实现盈亏、费用、现价及 QMT 浮点成本价（如 `0.4480001`、`38.9250001`）的渲染格式，统一使用 `decimalText` / `pct` 保留两位小数展示；底层 `actual_trades` 精度及“实盘费率设置”输入精度（如 `0.00025`）保持不变。

## 2026-12-02 · 实盘持仓同步、费率核销与对账台账前端打通

基于仅增不删原则新增数据库迁移 `0023.sql`（`actual_fee_rules` 表，不影响 `v22_accounts`、`events`、`runs`、`outbox` 等模拟数据），并升级 `actual_trades.py`、`qmt_position_sync.py`、`workspace_web.py` 与 `web/app.js`：默认按实盘 ETF 费率（万 2.5、无 5 元最低、无印花税）为同步成交计算费用并支持网页保存/逐笔核销（`MANUAL_CONFIRMED`）；提供仓位占比、成本/现价/收益率、历史买入缺失定位（`MISSING_PRIOR_BUY`）与一键补录预填、盘中/休市状态区分（`LIVE_ONLINE`/`LIVE_STALE`/`MARKET_CLOSED`），以及概览页实盘持仓摘要跳转卡片。`stock-v4-worker` 与 `hermes-signal-bridge` 仍保持 `sim`/`dry_run` 只读零下单。

## 2026-11-30 首次实盘单笔验收入口

新增独立、默认未登记的首笔验收账本和执行机入口，Windows 在模型交易会话中先做鉴权只读采集。人工审核的同一份单笔条款绑定到两端，沿用原 SFTP、面板门禁、成交核对与本地持久化。本次只开通独立传输权限。12 月 1 日操作清单、运行命令和实测范围见第 18.9 节。


## 2026-11-30 常驻 QMT 模型自动处理两笔指令

同一次模型研究会话、一次面板放行，执行机发出的买单与保护卖单分别触发一次 QMT 内置委托函数。执行机已归档两份调试终态回执，真实柜台报撤待验。参数、代码、命令和逐笔结果见开发文档第 18.8 节及核对记录。


## 2026-11-29 · 调测桥接清仓接续和委托对账

基于生产模拟发布版本 `e9f521ff` 修复两项桥接缺陷。减仓升级清仓后，终态改按策略周期剩仓接续，尾盘延至次日复核；恢复时对旧记录按周期去重。原对账只检查资金、持仓和成交，现对独立执行器的委托逐项核对，保存差异并熔断。调整位于 `account_v22.py`、`qmt_bridge/integration.py`、`server.py`、`runner.py`、`local.py` 及 `paper.py`。调测已复现并修正减仓全成、尾盘撤余和未匹配在途委托三个异常。真实报告与券商接口的分阶段验收口径见专项说明。

## 2026-11-28 · QMT 隔离演练

新增可选执行分派、事务 outbox、Windows 演练执行器、SFTP 和回执对账。生产模拟路径沿用原配置。版本基线、历史来源、测试结果和待验项目见开发记录。

按日期从新到旧追踪策略版本、架构演进和验证进度。维护规则见 [CLAUDE.md](../CLAUDE.md#策略与架构变更记录)，此前的方案和验收记录见历史档案。

## 2026-11-28 · 建立变更记录

- 项目原有专项说明和历史档案。此次补充了策略、架构说明与代码或配置同步交付的规则，并建立统一的进度记录入口。
- 现行策略从 [Hermes 研判到买卖](hermes-研判到买卖链路.md)、[ETF 代表性](etf-v3.2.md)和 [v2.2 模拟账户](hermes-simulation-v2_2.md)查阅。系统运行从[数据更新与补采](data-updates.md)、[OCTOP 自动化](octop-native-automation.md)和[发布手册](../deploy/README.md)查阅。
- 纳入[现行策略与系统架构](strategy-and-architecture.md)，并与 [v2.2 模拟账户](hermes-simulation-v2_2.md)、[研判到买卖](hermes-研判到买卖链路.md)同步。覆盖 `6abdfc6` 在执行机生效的 `v22-freeze-20261127`，补齐六格 ATR、入场与退出公式、NET 费用及旧周期的规则适用、数据流和测试入口。
- 11 月 28 日从执行机只读核实镜像版本、账户实际参数、五轮发布结果、旧持仓补刷和切换回执。现行修订上线后的真实盘中验收依后续交易日事件记录。[完整策略与验证口径](strategy-and-architecture.md)

### 2026-11-28 · QMT 内置模型交接试验

测试工作树引入 1.25 秒起点轮询、模拟提交边界复核、隔离模型接收凭据及心跳。历史纸面账户的委托语义沿用原配置。调测数据来自 11 月 25 日冻结报告；QMT 普通运行返回 Forbidden FileIO，缺模型凭据路径按过期结算。当前阶段和执行机记录

### 2026-11-28 · 本地交易链路控制台

新增账户绑定的面板、持久开启状态、独立在途查撤及心跳状态。首次接入默认停止，暂停拦截新报单，停止登记撤余，恢复仅接收新授权。演练首报与重报均受控。旧独立纸面账户沿用原入口；真实账户启用须另行验收。测试入口与运行规则

### 2026-11-28 · QMT 主线交付，生产沿用模拟执行

主线镜像纳入 QMT 演练组件。服务端默认后端为 `sim`。11 月 25 日同一历史输入在合入前后的默认路径生成逐字节相同的账本。测试机交易方案保留独立分支。生产版本、健康核对与模拟账户对比见[发布记录](https://github.com/NAXI947/stock_rebuild/releases/tag/qmt-dry-run-20261128)。

### 2026-11-29 · QMT 演练面板退出保护

本机和服务器授权新增 EXIT_ONLY，窗口关闭改收至托盘，确认退出进入全暂停。新增心跳转移记录及执行机 QQ 观察进程，沿用既有持仓的退出规则。代码入口为 qmt_bridge/panel.py、operator_link.py、runner.py、server.py、strategy.py、link_alerts.py。迁移、回归和部署记录见开发文档第 14 节。

该面板版本已纳入 main，Windows 与执行机使用 exec-paper 隔离演练配置。此次同步沿用原生产模拟容器。具体版本、验证和服务器目录见开发文档第 15 节。

2026-11-30 新增隔离 QMT 仅收件入口。跨机继续走 SFTP，Windows 本机向模型提供 HTTP 原文并持久化实际映射回执。默认模拟策略、账户和在途单沿用原执行入口。测试及回退

### 2026-11-30 · 仅收件账户的连续快照与批量联调

观察账户从按消费时刻对比终态改为按本地举证的心跳序号对比对应回执。执行入口为 qmt_bridge.observation_account、batch_observe 和 batch_evidence。该模式只用于隔离空队列新注册会话，回退可停用该会话，保留原 SQLite 和 PostgreSQL 归档。调测机复核了两份既有备份，执行机与 Windows/QMT 的 40 笔收盘后样本通过；盘中与重连另验。步骤与结果

### 2026-12-01 · QMT 境内 ETF 盘口状态

首单模型读取实际账户时，159805.SZ 的合约静态可交易标志为空。模型结合实时连续交易状态和合约状态确认盘口；明确停牌、未知实时状态以及无效盘口继续拒收。原签名与首单授权流程沿用。调测机和 Windows 均验证 5 项首单契约，QMT 在同一回环端口取得正式只读快照。恢复上一版本模型可回退；本轮没有签发实盘单。逐步验证记录

### 2026-12-01 单笔验收支持限价内实时卖一和费用暂估

`trial_windows review` 新增显式单笔买入选项及费用预留。首单清单绑定价格上限，Windows 在发送前复核实时卖一，成交费用在交割核对前标记 `ESTIMATED`。已登记的单笔沿用原定价模式。调测机隔离账本覆盖成交和撤回，实盘进度见第 18.14 节。


### 2026-12-02 · QMT 只读实盘持仓同步与非策略持仓隔离

- **阶段与范围**：测试服务器全链路只读持仓同步验收；不改动生产 `sim` 模拟策略，不启用自动交易（`signal_bridge` 保持 `dry_run`）。
- **变更内容**：新增迁移 `0022.sql`（`qmt_live_snapshots`）、`modules/strategy_hermes/qmt_position_sync.py`、`qmt_bridge/signal_bridge.py` 非策略持仓市值剔除（`strategy_asset_base`）、`workspace_web.py` 的 `GET/POST /api/v1/workspace/qmt-sync` 接口以及 `web/app.js`「实盘记账」页三方对账与非策略只读持仓展示。
- **代码与文档入口**：`modules/strategy_hermes/qmt_position_sync.py`、`qmt_bridge/signal_bridge.py`、`modules/strategy_hermes/workspace_web.py`、`web/app.js`、`tests/test_qmt_position_sync.py`；说明见[现行策略与系统架构](strategy-and-architecture.md)。


### 2026-12-02 · 优化工作台概览接口与前端登录/回测工作台加载耗时

- **阶段与范围**：后端数据库读取路径、Web 工作台 API 与前端页面调度优化；不改变策略算法、交易周期计算或报告原始归档（`events.payload` 保持原样）。
- **变更前后差异与原因**：
  - 原先 `workspace_web._report_rows` 在 `events`（TOAST 469 MB）上直接投影 `payload - 'input_meta'` 并做 `ORDER BY at DESC, id DESC LIMIT 8`，PostgreSQL 因主表行数少而走 `Seq Scan + Sort`，在截断前对全部历史报告解压解析，导致 `/api/v2/workspace/overview` 单次耗时 ~18.6s；加之登录提交串行触发 2 次 `/overview`（再加 WS 首包触发第 3 次）、切入回测工作台和切换子标签每次均重拉 `/overview`，造成登录卡顿 ~37s、切回测卡顿 ~18.6s。
  - 新增迁移 `0024.sql` 建立 `report_summaries` 摘要表与 `events_sync_report_summary` 触发器，`_report_rows` 改查轻量索引表；`workspace_archive.snapshot` 复用只读事务连接；`qmt_position_sync` 复用 `_overview` 已生成的 `snapshot_view`；前端 `web/app.js` 去除登录、回测工作台子标签及初始 WS snapshot 的重复 `/overview` 请求。
- **代码与配置入口**：`modules/strategy_hermes/stage2/migrations/0024.sql`、`modules/strategy_hermes/workspace_web.py`、`modules/strategy_hermes/workspace_archive.py`、`modules/strategy_hermes/qmt_position_sync.py`、`web/app.js`、`tests/test_workspace_web.py`、`tests/test_migration_upgrade.py`、`tests/test_data_coverage_ui.mjs`。
- **迁移与回退兼容性**：`0024.sql` 仅新增只读投影表与同步触发器，不修改 `events` 表结构，旧版本如需回退可继续直接读写 `events`。
- **说明文档**：[现行策略与系统架构](strategy-and-architecture.md)。

### 2026-12-03 · 修复板块轮动 PREPARE 阶段 `QueryCanceled` 并精简报告载荷

- **阶段与范围**：盘中研判前序读取路径（`OctopAnalyst._prior()`）、周期入场/统计辅助查询、`worker.publish_round()` 报告存储及 Web 详情渲染；不改变策略信号判定、ETF 准入规则、仓位或风控计算。
- **变更前后差异与原因**：
  - `2026-12-02 14:05`、`14:30` 与 `2026-12-03 09:35` 轮次在 `PREPARE` 阶段调用 `OctopAnalyst._prior()` 执行 `SELECT at,payload FROM events WHERE ns=%s AND kind='report' AND at<%s ORDER BY at DESC,id DESC LIMIT 8`，因单份报告膨胀至 ~90 MB（TOAST 压缩 ~30 MB），解压 8 条大对象超出 20s `statement_timeout` 而失败。
  - **第一步（摘要表扩展与读路径切换）**：新增迁移 `0025.sql` 扩展 `report_summaries` 列（`market_evidence`、`market_scope`、`source_observed_at`、`recommended_etfs`）并更新触发器与历史回填；`OctopAnalyst._prior()`、`entry_observation.read()`、`etf_statistics` 与 `outbox.py` 改为优先查询轻量 `report_summaries`。
  - **第二步（写入去重与非准入观察项瘦身）**：移除 `worker.py` 中重复的 `input_meta["penetration"]` 键（`outbox.py`/`execution_units.py` 保留旧报告兜底）；新增 `penetration.compact_recommendations_for_storage()` 精简 `entry_allowed=False` 的 `OBSERVE` 产品冗余检查明细，`web/app.js` 跳过空核验明细渲染。
- **代码与配置入口**：`modules/strategy_hermes/stage2/migrations/0025.sql`、`modules/strategy_hermes/stage2/postgres.py`、`modules/strategy_hermes/stage2/octop_analyst.py`、`modules/strategy_hermes/stage2/entry_observation.py`、`modules/strategy_hermes/stage2/etf_statistics.py`、`modules/strategy_hermes/stage2/outbox.py`、`modules/strategy_hermes/stage2/penetration.py`、`modules/strategy_hermes/stage2/worker.py`、`modules/strategy_hermes/stage2/execution_units.py`、`web/app.js`、`tests/test_stage2_postgres.py`、`tests/test_migration_upgrade.py`、`tests/test_workspace_web.py`、`tests/test_etf_recommendations.py`。
- **迁移与回退兼容性**：`0025.sql` 仅向 `report_summaries` 追加可空列并更新触发器，不破坏已有列与 `events` 历史数据；读侧均保留 `events` 回退分支，支持平滑回退。
- **说明文档**：[现行策略与系统架构](strategy-and-architecture.md)。
- **验证结果**：调测机隔离容器验证 `test_migration_upgrade.py`（1/1 OK）、`unittest discover -s tests -q`（1242 ran, OK, skipped=8）、`tools.etf_v32_acceptance`（42/42 OK）与前端 `node --check`/`node --test`（32/32 pass）。

### 2026-12-03 · TickFlow 行情传输启用 gzip 并复用 5 秒行情连接

- **阶段与范围**：供应商共享 HTTP 传输（`stage2/http_json.py`）及 TickFlow 5 秒 ETF 行情、盘口采集（`stage2/v22_worker.py`）；不改变策略信号、ETF 准入、仓位、风控、采样节拍和预算。
- **变更前后差异与原因**：此前每 5 秒新建 HTTPS 连接并接收未压缩的全量 ETF 行情（约 595 KB），经 Cloudflare 境外节点传输耗时波动，超出 10 秒期限即 `CONNECTION_FAILED`，12-03 上午 90 次、12-02 89 次。现默认请求 gzip（约 172 KB，解压后仍受 4 MiB 上限），并由 `ProviderSession` 复用空闲不超过 20 秒的连接；失败或超时丢弃连接，不做隐式重试。
- **代码与配置入口**：`modules/strategy_hermes/stage2/http_json.py`、`modules/strategy_hermes/stage2/market_bootstrap.py`、`modules/strategy_hermes/stage2/v22_worker.py`、`tests/test_provider_http.py`。无配置或迁移。
- **迁移与回退兼容性**：无数据库迁移；回退到上一镜像即恢复每次新建连接、不压缩的行为。
- **说明文档**：[现行策略与系统架构](strategy-and-architecture.md)。
- **验证结果**：调测机隔离 PostgreSQL/Redis 容器验证 `test_migration_upgrade.py`（1/1 OK）、`unittest discover -s tests -q`（1248 ran, OK, skipped=8，含新增 6 项）、`tools.etf_v32_acceptance`（42/42 OK）。执行机生产镜像只读冒烟（不写库）：10 次全量 ETF 行情 + 1 次盘口共用 1 条连接，每次 1648 行，耗时中位 0.59 秒、最大 1.01 秒（盘后实测）。改前同环境未压缩新建连接 10 次为 1.0–13.5 秒，2 次超 10 秒（盘中午间实测）。

## 2026-12-26 · 个股研究门限首轮开发（0032）

基线 d73f9ac。个股从 ETF 日线门限估算切换到有版本的分钟退出记录。移除收盘价补入场和日级状态绕过可用时间的逻辑。母 ETF 保留 ETF 口径。新增独立配置页、预约与撤销、交易日应用、盘中合批、盘后缺项重试及月度工作簿个股页。未改 QMT 订单链路。入口和迁移见[个股门限](stock-exit-thresholds.md)，采集见[数据更新](data-updates.md#个股行情复用)，展示见[追踪说明](candidate-validation.md#个股交易规则追踪的刷新方式)。

调测环境 PostgreSQL、Redis 和冻结样本回归 97 项通过。Node 前端 18 项通过。Chrome 模拟接口检查 1440 和 390 像素宽度及预览提交。尚待 TickFlow Pro 实盘时段并发压测、生产样本逐笔重放、跨工作簿对账及前向观测。未发布。

## 2026-12-26 · TickFlow Pro 标的池与 Web 发布修正

按[官方限额与采集规则](data-updates.md#个股行情复用)替换固定 15 只拆批。超过 100 只的快照合并查询 A 股与 ETF 标的池。五档、分钟线、证券资料分别使用自身批量上限。补齐 Web 构建清单、Nginx 路由和语法检查。代码见 penetration_collect.py、web/Dockerfile、web/nginx.conf。调测环境 98 项回归通过。执行服务器盘后一次查询两个池返回 7,247 条。沪深 100 只快照、五档、分钟线和证券资料分别一次返回 100 条。混入港股会触发权限错误，盘中时效与高峰并发仍待实测。
