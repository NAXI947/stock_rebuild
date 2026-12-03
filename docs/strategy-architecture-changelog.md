# 策略与架构变更记录

## 2026-12-02 · Web 实盘展示数值统一保留两位小数

更新 `web/app.js` 中概览实盘摘要与“实盘记账”页对总资产、可用资金、市值、浮盈、已实现盈亏、费用、现价及 QMT 浮点成本价（如 `0.4480001`、`38.9250001`）的渲染格式，统一使用 `decimalText` / `pct` 保留两位小数展示；底层 `actual_trades` 精度及“实盘费率设置”输入精度（如 `0.00025`）保持不变。

## 2026-12-02 · 实盘持仓同步、费率核销与对账台账前端打通

基于仅增不删原则新增数据库迁移 `0023.sql`（`actual_fee_rules` 表，不影响 `v22_accounts`、`events`、`runs`、`outbox` 等模拟数据），并升级 `actual_trades.py`、`qmt_position_sync.py`、`workspace_web.py` 与 `web/app.js`：默认按实盘 ETF 费率（万 2.5、无 5 元最低、无印花税）为同步成交计算费用并支持网页保存/逐笔核销（`MANUAL_CONFIRMED`）；提供仓位占比、成本/现价/收益率、历史买入缺失定位（`MISSING_PRIOR_BUY`）与一键补录预填、盘中/休市状态区分（`LIVE_ONLINE`/`LIVE_STALE`/`MARKET_CLOSED`），以及概览页实盘持仓摘要跳转卡片。`stock-v4-worker` 与 `hermes-signal-bridge` 仍保持 `sim`/`dry_run` 只读零下单。

## 2026-11-30 首次实盘单笔验收入口

新增独立、默认未登记的首笔验收账本和执行机入口，Windows 在模型交易会话中先做鉴权只读采集。人工审核的同一份单笔条款绑定到两端，沿用原 SFTP、面板门禁、成交核对与本地持久化。本次只开通独立传输权限。12 月 1 日操作清单、运行命令和实测范围见[第 18.9 节](hermes_qmt_sftp.md#189-首笔实盘验证准备2026-11-30)。


## 2026-11-30 常驻 QMT 模型自动处理两笔指令

同一次模型研究会话、一次面板放行，执行机发出的买单与保护卖单分别触发一次 QMT 内置委托函数。执行机已归档两份调试终态回执，真实柜台报撤待验。参数、代码、命令和逐笔结果见[开发文档第 18.8 节](hermes_qmt_sftp.md#188-常驻模型自动处理买卖2026-11-30)及[核对记录](qmt-native-resident-jbsjkqk.json)。


## 2026-11-29 · 调测桥接清仓接续和委托对账

基于生产模拟发布版本 `e9f521ff` 修复两项桥接缺陷。减仓升级清仓后，终态改按策略周期剩仓接续，尾盘延至次日复核；恢复时对旧记录按周期去重。原对账只检查资金、持仓和成交，现对独立执行器的委托逐项核对，保存差异并熔断。调整位于 `account_v22.py`、`qmt_bridge/integration.py`、`server.py`、`runner.py`、`local.py` 及 `paper.py`。调测已复现并修正减仓全成、尾盘撤余和未匹配在途委托三个异常。真实报告与券商接口的分阶段验收口径见[专项说明](hermes_qmt_sftp.md#12-清仓接续与委托对账)。

## 2026-11-28 · QMT 隔离演练

新增可选执行分派、事务 outbox、Windows 演练执行器、SFTP 和回执对账。生产模拟路径沿用原配置。版本基线、历史来源、测试结果和待验项目见[开发记录](qmt-development-log.md)。

按日期从新到旧追踪策略版本、架构演进和验证进度。维护规则见 [CLAUDE.md](../CLAUDE.md#策略与架构变更记录)，此前的方案和验收记录见[历史档案](archive/README.md)。

## 2026-11-28 · 建立变更记录

- 项目原有专项说明和历史档案。此次补充了策略、架构说明与代码或配置同步交付的规则，并建立统一的进度记录入口。
- 现行策略从 [Hermes 研判到买卖](hermes-研判到买卖链路.md)、[ETF 代表性](etf-v3.2.md)和 [v2.2 模拟账户](hermes-simulation-v2_2.md)查阅。系统运行从[数据更新与补采](data-updates.md)、[OCTOP 自动化](octop-native-automation.md)和[发布手册](../deploy/README.md)查阅。
- 纳入[现行策略与系统架构](strategy-and-architecture.md)，并与 [v2.2 模拟账户](hermes-simulation-v2_2.md)、[研判到买卖](hermes-研判到买卖链路.md)同步。覆盖 `6abdfc6` 在执行机生效的 `v22-freeze-20261127`，补齐六格 ATR、入场与退出公式、NET 费用及旧周期的规则适用、数据流和测试入口。
- 11 月 28 日从执行机只读核实镜像版本、账户实际参数、五轮发布结果、旧持仓补刷和切换回执。现行修订上线后的真实盘中验收依后续交易日事件记录。[完整策略与验证口径](strategy-and-architecture.md)

### 2026-11-28 · QMT 内置模型交接试验

测试工作树引入 1.25 秒起点轮询、模拟提交边界复核、隔离模型接收凭据及心跳。历史纸面账户的委托语义沿用原配置。调测数据来自 11 月 25 日冻结报告；QMT 普通运行返回 Forbidden FileIO，缺模型凭据路径按过期结算。[当前阶段和执行机记录](hermes_qmt_sftp.md)

### 2026-11-28 · 本地交易链路控制台

新增账户绑定的面板、持久开启状态、独立在途查撤及心跳状态。首次接入默认停止，暂停拦截新报单，停止登记撤余，恢复仅接收新授权。演练首报与重报均受控。旧独立纸面账户沿用原入口；真实账户启用须另行验收。[测试入口与运行规则](hermes_qmt_sftp.md)

### 2026-11-28 · QMT 主线交付，生产沿用模拟执行

主线镜像纳入 QMT 演练组件。服务端默认后端为 `sim`。11 月 25 日同一历史输入在合入前后的默认路径生成逐字节相同的账本。测试机交易方案保留独立分支。生产版本、健康核对与模拟账户对比见[发布记录](https://github.com/NAXI947/stock_rebuild/releases/tag/qmt-dry-run-20261128)。

### 2026-11-29 · QMT 演练面板退出保护

本机和服务器授权新增 EXIT_ONLY，窗口关闭改收至托盘，确认退出进入全暂停。新增心跳转移记录及执行机 QQ 观察进程，沿用既有持仓的退出规则。代码入口为 qmt_bridge/panel.py、operator_link.py、runner.py、server.py、strategy.py、link_alerts.py。迁移、回归和部署记录见[开发文档第 14 节](hermes_qmt_sftp.md)。

该面板版本已纳入 main，Windows 与执行机使用 exec-paper 隔离演练配置。此次同步沿用原生产模拟容器。具体版本、验证和服务器目录见[开发文档第 15 节](hermes_qmt_sftp.md#15-面板合入-main-与运行范围2026-11-29)。

2026-11-30 新增隔离 QMT 仅收件入口。跨机继续走 SFTP，Windows 本机向模型提供 HTTP 原文并持久化实际映射回执。默认模拟策略、账户和在途单沿用原执行入口。[测试及回退](hermes_qmt_sftp.md#184-收件演练开发与执行记录)

### 2026-11-30 · 仅收件账户的连续快照与批量联调

观察账户从按消费时刻对比终态改为按本地举证的心跳序号对比对应回执。执行入口为 qmt_bridge.observation_account、batch_observe 和 batch_evidence。该模式只用于隔离空队列新注册会话，回退可停用该会话，保留原 SQLite 和 PostgreSQL 归档。调测机复核了两份既有备份，执行机与 Windows/QMT 的 40 笔收盘后样本通过；盘中与重连另验。[步骤与结果](hermes_qmt_sftp.md#186-连续快照消费与多笔买卖-dry-run2026-11-30)

### 2026-12-01 · QMT 境内 ETF 盘口状态

首单模型读取实际账户时，159805.SZ 的合约静态可交易标志为空。模型结合实时连续交易状态和合约状态确认盘口；明确停牌、未知实时状态以及无效盘口继续拒收。原签名与首单授权流程沿用。调测机和 Windows 均验证 5 项首单契约，QMT 在同一回环端口取得正式只读快照。恢复上一版本模型可回退；本轮没有签发实盘单。[逐步验证记录](hermes_qmt_sftp.md#1812-同端口复核etf-连续交易状态与正式只读快照2026-12-01)

### 2026-12-01 单笔验收支持限价内实时卖一和费用暂估

`trial_windows review` 新增显式单笔买入选项及费用预留。首单清单绑定价格上限，Windows 在发送前复核实时卖一，成交费用在交割核对前标记 `ESTIMATED`。已登记的单笔沿用原定价模式。调测机隔离账本覆盖成交和撤回，实盘进度见[第 18.14 节](hermes_qmt_sftp.md#1814-限价内按实时卖一验收费用待交割单2026-12-01北京时间)。


### 2026-12-02 · QMT 只读实盘持仓同步与非策略持仓隔离

- **阶段与范围**：测试服务器全链路只读持仓同步验收；不改动生产 `sim` 模拟策略，不启用自动交易（`signal_bridge` 保持 `dry_run`）。
- **变更内容**：新增迁移 `0022.sql`（`qmt_live_snapshots`）、`modules/strategy_hermes/qmt_position_sync.py`、`qmt_bridge/signal_bridge.py` 非策略持仓市值剔除（`strategy_asset_base`）、`workspace_web.py` 的 `GET/POST /api/v1/workspace/qmt-sync` 接口以及 `web/app.js`「实盘记账」页三方对账与非策略只读持仓展示。
- **代码与文档入口**：`modules/strategy_hermes/qmt_position_sync.py`、`qmt_bridge/signal_bridge.py`、`modules/strategy_hermes/workspace_web.py`、`web/app.js`、`tests/test_qmt_position_sync.py`；说明见[现行策略与系统架构](strategy-and-architecture.md#2026-12-02-qmt-只读实盘持仓同步与三方对账)。


### 2026-12-02 · 优化工作台概览接口与前端登录/回测工作台加载耗时

- **阶段与范围**：后端数据库读取路径、Web 工作台 API 与前端页面调度优化；不改变策略算法、交易周期计算或报告原始归档（`events.payload` 保持原样）。
- **变更前后差异与原因**：
  - 原先 `workspace_web._report_rows` 在 `events`（TOAST 469 MB）上直接投影 `payload - 'input_meta'` 并做 `ORDER BY at DESC, id DESC LIMIT 8`，PostgreSQL 因主表行数少而走 `Seq Scan + Sort`，在截断前对全部历史报告解压解析，导致 `/api/v2/workspace/overview` 单次耗时 ~18.6s；加之登录提交串行触发 2 次 `/overview`（再加 WS 首包触发第 3 次）、切入回测工作台和切换子标签每次均重拉 `/overview`，造成登录卡顿 ~37s、切回测卡顿 ~18.6s。
  - 新增迁移 `0024.sql` 建立 `report_summaries` 摘要表与 `events_sync_report_summary` 触发器，`_report_rows` 改查轻量索引表；`workspace_archive.snapshot` 复用只读事务连接；`qmt_position_sync` 复用 `_overview` 已生成的 `snapshot_view`；前端 `web/app.js` 去除登录、回测工作台子标签及初始 WS snapshot 的重复 `/overview` 请求。
- **代码与配置入口**：`modules/strategy_hermes/stage2/migrations/0024.sql`、`modules/strategy_hermes/workspace_web.py`、`modules/strategy_hermes/workspace_archive.py`、`modules/strategy_hermes/qmt_position_sync.py`、`web/app.js`、`tests/test_workspace_web.py`、`tests/test_migration_upgrade.py`、`tests/test_data_coverage_ui.mjs`。
- **迁移与回退兼容性**：`0024.sql` 仅新增只读投影表与同步触发器，不修改 `events` 表结构，旧版本如需回退可继续直接读写 `events`。
- **说明文档**：[现行策略与系统架构](strategy-and-architecture.md#2026-12-02-首页与回测工作台读取路径优化)。

### 2026-12-03 · 修复板块轮动 PREPARE 阶段 `QueryCanceled` 并精简报告载荷

- **阶段与范围**：盘中研判前序读取路径（`OctopAnalyst._prior()`）、周期入场/统计辅助查询、`worker.publish_round()` 报告存储及 Web 详情渲染；不改变策略信号判定、ETF 准入规则、仓位或风控计算。
- **变更前后差异与原因**：
  - `2026-12-02 14:05`、`14:30` 与 `2026-12-03 09:35` 轮次在 `PREPARE` 阶段调用 `OctopAnalyst._prior()` 执行 `SELECT at,payload FROM events WHERE ns=%s AND kind='report' AND at<%s ORDER BY at DESC,id DESC LIMIT 8`，因单份报告膨胀至 ~90 MB（TOAST 压缩 ~30 MB），解压 8 条大对象超出 20s `statement_timeout` 而失败。
  - **第一步（摘要表扩展与读路径切换）**：新增迁移 `0025.sql` 扩展 `report_summaries` 列（`market_evidence`、`market_scope`、`source_observed_at`、`recommended_etfs`）并更新触发器与历史回填；`OctopAnalyst._prior()`、`entry_observation.read()`、`etf_statistics` 与 `outbox.py` 改为优先查询轻量 `report_summaries`。
  - **第二步（写入去重与非准入观察项瘦身）**：移除 `worker.py` 中重复的 `input_meta["penetration"]` 键（`outbox.py`/`execution_units.py` 保留旧报告兜底）；新增 `penetration.compact_recommendations_for_storage()` 精简 `entry_allowed=False` 的 `OBSERVE` 产品冗余检查明细，`web/app.js` 跳过空核验明细渲染。
- **代码与配置入口**：`modules/strategy_hermes/stage2/migrations/0025.sql`、`modules/strategy_hermes/stage2/postgres.py`、`modules/strategy_hermes/stage2/octop_analyst.py`、`modules/strategy_hermes/stage2/entry_observation.py`、`modules/strategy_hermes/stage2/etf_statistics.py`、`modules/strategy_hermes/stage2/outbox.py`、`modules/strategy_hermes/stage2/penetration.py`、`modules/strategy_hermes/stage2/worker.py`、`modules/strategy_hermes/stage2/execution_units.py`、`web/app.js`、`tests/test_stage2_postgres.py`、`tests/test_migration_upgrade.py`、`tests/test_workspace_web.py`、`tests/test_etf_recommendations.py`。
- **迁移与回退兼容性**：`0025.sql` 仅向 `report_summaries` 追加可空列并更新触发器，不破坏已有列与 `events` 历史数据；读侧均保留 `events` 回退分支，支持平滑回退。
- **说明文档**：[现行策略与系统架构](strategy-and-architecture.md#2026-12-03-盘中研判前序读取优化与报告载荷去重瘦身)。
- **验证结果**：调测机隔离容器验证 `test_migration_upgrade.py`（1/1 OK）、`unittest discover -s tests -q`（1242 ran, OK, skipped=8）、`tools.etf_v32_acceptance`（42/42 OK）与前端 `node --check`/`node --test`（32/32 pass）。

### 2026-12-03 · LEFT/RIGHT 板块收益改用 Tushare 申万2021行业（`left_v3.1.3_adj`）

- **阶段与范围**：LEFT/RIGHT 盘后评分的相对强度输入、日更与补采任务、热门板块页关联方式；不改变五轮研判、ETF 准入、模拟账户、RIGHT 评分及各项公式与权重。
- **变更前后差异与原因**：
  - 原 LEFT 相对强度的板块收益取开盘啦 041/042 板块涨跌和 046 成员（按前一日强度选主板块）。读取 046 成员的查询每次扫描最多 3000 页整页行情（约 11 个交易日），11-30 至 12-02 在 15:35 与 06:00 连续超过 20 秒查询上限，12-01、12-02 的全市场 LR 档案未生成。
  - 现改为 Tushare 申万2021：前一交易日所属二级行业（二级指数未发布时用一级），`ret5_sector=∏(1+pct_change/100)−1`。公式 `RS=R(ret5_stock−ret5_sector,−0.02,0.04)` 与权重 15% 不变。LEFT 版本号升为 `left_v3.1.3_adj`，RIGHT 保持 `right_v3.1.2_adj`。
  - 开盘啦只保留在热门板块页：完整 046 成员批次投影为代码清单，按评分日及之前最近批次关联已存评分。
- **参数与单位**：五日窗口为评分日及之前 5 个开市日；成员期间 `in_date ≤ D-1 < out_date`；申万成分快照最长 7 天刷新；`pct_change` 为百分数，存储时另记 `return_ratio=pct_change/100`。
- **对已有订单、持仓与历史回放的影响**：无订单或持仓影响（LR 仅盘后参考）。历史档案保留原版本与开盘啦行业链接；新版本自生效日起逐日生成，需要连续对比时可按日期重算并以版本号区分。
- **代码与配置入口**：`modules/strategy_hermes/stage2/left_right_eod.py`、`modules/strategy_hermes/data_updates_collect.py`、`modules/strategy_hermes/data_updates.py`、`modules/strategy_hermes/left_right_backfill_collectors.py`、`modules/strategy_hermes/bulk_eod_collect.py`、`modules/strategy_hermes/hot_sectors_info.py`、`modules/strategy_hermes/left_right_info.py`、`modules/strategy_hermes/stage2/migrations/0026.sql`、`web/app.js`、`tests/test_lr_tushare_sectors.py` 及相关测试。
- **迁移与回退兼容性**：`0026.sql` 新增 `kaipanla_board_member_sets`、`kaipanla_board_members`、046 局部表达式索引与 `project_kaipanla_board_members()`，并按成员日期逐日回填已存批次，回填后再加外键。执行机生产数据演练（临时表、事务回滚）：5,198 个完整成员批次、1,256,965 条成员关系，回填约 76 秒、外键校验约 5 秒，发布暂停期间需预留约 2 分钟；之后单个成员日期刷新约 3 秒。不修改既有表；回退旧镜像时新表闲置。
- **数据更新与补采页面**：日更模式新增 `sw_daily`（申万行业日线）数据单元，状态表由 11 类变为 12 类，数据覆盖日历日线视图计入 `sw_daily`（`0026.sql` 更新覆盖触发器）。申万请求失败、成员投影失败只记入任务结果，评分照常执行。
- **说明文档**：[现行策略与系统架构](strategy-and-architecture.md#2026-12-03-leftright-板块收益改用-tushare-申万行业)、[LEFT/RIGHT 与热门板块](left-right-hot-sectors.md)、[数据更新与补采](data-updates.md)。

