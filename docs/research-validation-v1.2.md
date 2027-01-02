# 轮间轻研判、ETF 穿透与研判验证 v1.2

开发基线为 main 的 54b6e31。数据库迁移为 [0040.sql](../modules/strategy_hermes/stage2/migrations/0040.sql)。运行入口为 [runtime.py](../modules/strategy_hermes/runtime.py)。本次交付处于调测阶段，新功能默认关闭，生产任务、策略参数及账本保持原值。

## 一、九个研判节点

| 角色 | 北京时间 | 模型可见内容 | 有效结果 |
| --- | --- | --- | --- |
| 正式 | 09:35、10:35、13:05、14:05、14:30 | 本轮正式事实、引用和合规产品，附同日已记录轻轮的前 20 条参考 | 原生报告，原交易程序决定后续操作 |
| 轮间 | 10:05、11:05、13:35 | 原扫描焦点前 30 个，v2 另含去重产品和板块配对 | RECORDED，只供同日复核和独立研究 |
| 风险 | 14:50 | MUST_KEEP 或 WEAKENING，持仓、待单、活动且转弱、其他活动、其余转弱依次入选 | 仅作风险研究，次日开盘模型和交易逻辑均不接收 |

[light_rounds.py](../modules/strategy_hermes/stage2/light_rounds.py) 以命名空间、交易日和时点去重。原启动窗口为 8 分钟，新任务创建起 10 分钟到期，旧任务沿用原时间。后台每 2 秒在独立轻轮通道检查工作和超时。状态更新均校验数据库时间及允许的来源状态，重复提交按规范化摘要幂等，冲突拒绝。无人查询的过期任务也会写 FAILED。守卫保留 12 次调用和单次 240 秒上限，READY 后按剩余租约预留 5 秒提交，校验错误只允许再试一次。

### 证据冻结

[light_etf_evidence.py](../modules/strategy_hermes/stage2/light_etf_evidence.py) 读取已提交的 etf-live、机会扫描和映射。实时时段整池错日或过旧时将等待标记写入队列并释放事务，在 15 秒内复用原发布者的下一次定时刷新。没有新增行情定时器。逐只检查扫描、报价、截止间的 120 秒偏差，迟到、过期和缺行情各自降级，冻结后不补写。

同一 ETF 的名称、指数、报价时间、涨跌幅、当日成交额及历史成交额只传一次。每个板块独立计算可选配对、权重日期、关联依据、已知及最大可能暴露、匹配成分收益、上涨权重和跟随差。沿用正式准入、板块映射及同指数筛选，缺失成分事实保留空值。账户只在风险轮服务端排序及分层使用，成本、浮盈亏、可卖数量、止盈止损距离、账户保护标记均不传入轻轮模型。

[forecast_contract.py](../modules/strategy_hermes/stage2/forecast_contract.py) 校验字段白名单、方向、期限、置信度、引用、板块唯一性和产品归属。60 条提交上限保留，v2 仍须满足焦点集合及唯一性。不得夹带授权字段。未选 ETF 时方向和跟随状态须为 UNKNOWN。未回答、明确弃判及旧版无期限结论分开追溯。

### 正式复核及预测隔离

[native_rounds.py](../modules/strategy_hermes/stage2/native_rounds.py) 在准备正式证据前只读一次同日、已完成、未晚于截止的最新机会轻轮，区分轻轮扫描与当前扫描。正式轮不等待轻轮。旧文本仅作参考，走强且无风险标记的结构化方向才可扩大评估范围。

[octop_analyst.py](../modules/strategy_hermes/stage2/octop_analyst.py) 先运行原发现逻辑。原池重合只计一次。关闭保留机制、缺中位数、缺映射或缺当前板块事实时拒绝新增。复核项不占用定向新闻名额，不获得 fresh、active 或持仓保护。对同一组事实比较基线和扩展筛选，若挤出基线保留的活动方向、持仓或待单，按原排序从末位撤回新增项。仅实际结果驱动退链，影子模式沿用基线。

显式 forecast 只允许 direction、expected_horizon、confidence。未知和未覆盖行不生成预测。保留原始 decisions，构建模型回执、渲染决策和跨批排名时去掉 forecast。继续使用原交易字段白名单。正式首次提交时间取自 native_round_publish_metrics，缺失时标记时间代理。轻轮以首次 RECORDED 时间为准。

## 二、公共采集、发布与恢复

| 数据 | 采集和复用 | 业务端 |
| --- | --- | --- |
| TickFlow ETF 即时行情 | 原 v22_worker 整池采集，snapshot_state 与 Outbox 同事务提交 | 轻轮只读已提交版本，调度、订阅和回放不增加请求 |
| 开盘啦 041、042、107 | 复用 supplier_market_batches。041 取分钟和数据日，042 校验 Date 与原始 Day，107 只取截点前可见的上一交易日及历史 | 板块收益、收盘确认、DUAL 市场分层 |
| ETF 日价和复权 | 复用 etf_statistics_daily 和 etf_statistics_adj，保存批次及因子 | 分钟和日价换算至同一基准，缺因子时等待 |
| TickFlow KLINE_1M | [shared_minutes.py](../modules/strategy_hermes/stage2/shared_minutes.py) 合并目标日及代码，[penetration_collect.py](../modules/strategy_hermes/stage2/penetration_collect.py) 统一发起请求 | 公共观测、清单和 Outbox 供多个消费者重放 |

公共需求表 shared_minute_demands 不关联 stk_pen_reports。原个股报告任务保留兼容入口，worker 共用同一采集器和 stk_pen_observations。交易日、消费者及代码幂等，已有完整分钟覆盖先抵扣。最新日多只缺口优先尝试 CN_ETF 整池，每日一个整池请求键。响应上限只对指定 TickFlow 整池端点放宽到 32 MiB。权限不足转批量，部分覆盖按缺口补。整池权限错误不扣历史批量预算。批量最多 100 只，09:15 至 15:01 以北京时间计算毫秒起止，period=1m、adjust=none、count=245。不同目标日分开处理。时间标签按上午和下午各 120 个交易分钟校验，保留原始成交量。ETF 用成交额、成交量、最高和最低价核验单位，无法确定时为 CNY_ETF_RAW，股票沿用 CNY_LOT_100。

验证维护窗口为北京时间 15:10 至 23:30、00:00 至 09:00。每 30 秒每类最多投影一轮、核验一轮，公共分钟采集最多一个请求。先提交 3 分钟租约再等待网络，失败间隔 5 分钟，3 次后保留缺口。部分返回只发布完整观测。批次、条数、缺失清单、耗时及物理请求数保存在 shared_minute_batches。Outbox 与观测同事务提交，投递失败交给原链路重投。未领取的研究需求随 off 停用，其他消费者保持原状态。

## 三、评价与查阅

[research_validation.py](../modules/strategy_hermes/stage2/research_validation.py) 从 RECORDED 和 PUBLISHED 建立独立样本、复核链路与轮次指标。只读原任务，不用历史自由文本猜测预测。主分组取上一交易日 DUAL，保留 BULL_OFFENSE、RANGE_ROTATION、BEAR_DEFENSE，带 REGIME_FALLBACK_RANGE 的记录单列 UNKNOWN。

- t0 为提交后下一根完整交易分钟的开盘。M5、M15、M30、M60 跳过午休、周末和休市。举例，14:50:27 提交，t0 为 14:51，M15、M30、M60 分别在下个交易日 09:36、09:51、10:21 到期。次日分钟线同步登记，即便当日没有新样本也保留原需求。
- CLOSE、NEXT_OPEN、NEXT_0935、NEXT_CLOSE、D3_CLOSE 按交易日历定位。起点不早于终点时记 NO_VALID_WINDOW。未到期 PENDING，等待来源 PENDING_SOURCE，临时收盘 PROVISIONAL，确认 FINAL，超过当前 7 个自然日等待期仍缺失记 MISSING。后台轮转最近 10 个交易日，超出范围的修订需独立指定历史 run_id 调用 evaluate_run。
- 板块同日收益为 (1+r1)/(1+r0)−1。跨日按之前各日收盘和末日终点连乘。相对收益减同期有效板块收益中位数。收盘使用 042，合格末帧 041 作临时值。ETF 日价迟到且已有复权因子时，合格分钟开收盘价暂记 PROVISIONAL，正式日价到齐后修订。ETF 收益为调整后终价除以调整后起价减一。有效同池产品超过一只才算排名、最优和超额。缺路径则不填最大有利或不利变动。
- 主期限和统计中性带共同决定方向评价。FROZEN_BANDS 初始为空，展示连续收益、正负比例、数量、分位数和覆盖率。独立校准并冻结对象类型、期限、生效日、阈值与依据后再发布命中率，切换评价版本保留旧记录。14:50 已转弱只计延续，有明确未转弱基准的观察才进入提前预警，未知和无基准单列。
- 结果以预测、期限和评价版本为键，变化时由触发器追加修订。交易回执按报告、订单和周期关联，模拟成交记录使用原账本周期费用和已实现损益。实盘跟随只按匹配的策略周期显示，缺失时留空。相同标的同日手动成交不作为跟随证据。

[只读页面](../web/research-validation.js) 位于「大盘-板块-ETF穿透-个股穿透」下的「AI 研判验证」。[接口实现](../modules/strategy_hermes/stage2/research_queries.py) 使用现有工作台鉴权和命名空间。路径前缀为 `/api/v2/workspace/research-validation/`，仅允许 GET。matrix、samples、outcomes、execution、reviews、performance 分别提供九时点矩阵、样本、收益、程序回执、复核和负荷。明细每页 100 条，导出本页 JSON 或独立 XLSX。工作簿包含「研判验证」和「查询口径」，不改原交易追踪和 Excel 公式。

矩阵可切换九个时点或四个时段，14:50 保留基准分层。单只结果按对象计数，板块等权收益先在同一轮、同一板块内取平均，再跨板块轮次取平均。日均值以独立交易日为单位。有至少两天时详情提供日均值的正态近似 95% 区间，半宽为 1.96 × 日均样本标准差 / √有效日数，小样本只作描述。confusion 以预测方向为行、实际方向为列，仅累计已评分的终值，排除尾盘风险轮。

## 四、配置和回退

| 发布变量 | backend 与 worker 的环境变量 | 默认 | 允许值 |
| --- | --- | --- | --- |
| STOCK_LIGHT_EVIDENCE_VERSION | HERMES_LIGHT_EVIDENCE_VERSION | v1 | v1、v2 |
| STOCK_INTER_ROUND_REVIEW | HERMES_INTER_ROUND_REVIEW | off | off、shadow、on |
| STOCK_RESEARCH_VALIDATION | HERMES_RESEARCH_VALIDATION | off | off、shadow、on |
| STOCK_FORMAL_FORECAST | HERMES_FORMAL_FORECAST | off | off、on |

1. 按[发布手册](../deploy/README.md)备份原自动化配置、两位专家配置、四个轻轮任务及守卫。检查旧任务收尾及迁移摘要。执行兼容版本迁移，确认 0040 已登记。保留原 STOCK_LIGHT_ROUNDS、STOCK_OPPORTUNITY_SCAN、STOCK_DIRECTION_RETENTION 和交易开关。
2. 运行 `python -m tools.configure_octop_light --check` 校验。更新已有任务时用 `python -m tools.configure_octop_light --apply --preserve-cron-state` 配合部署环境既有连接参数。只更新提示词，逐项读取核对，失败逆序恢复。保留全启用和部分暂停两类配置。核对模型、MCP、时区、触发时间和工具范围。
3. 上线兼容守卫及 Skill，再切换轻轮 v2。OCTOP 1.0.3 调测通过中间件测试。原补丁安装脚本仍有镜像和源文件摘要校验，现场版本需要按实际镜像复核补丁，禁止直接把旧版 manager 覆盖到现场。
4. 复核先 shadow，检查原池、试算、实际保留、淘汰原因和正式报告。真实交易日验收后再放行 on。正式预测独立切换。验证 shadow 运行后台且不展示，on 开启只读展示。切换后分别回读 stock-backend 和 stock-worker 环境。
5. 异常时先关闭复核，再关闭正式预测或验证。轻轮契约回退前暂停新领取，等待旧版本任务提交或过期，再恢复旧提示词与 v1。保留历史任务、研究结果、已落地交易和公共观测。回读任务及持仓连续性。

## 五、调测记录

2027-01-02 在调测服务器隔离源码副本、独立测试命名空间和临时 PostgreSQL 环境验证。执行服务器只读，不触发原生任务、推送或委托。

| 项目 | 结果 |
| --- | --- |
| 后端全量 | 首轮发现 Skill 换行符不一致，统一 LF 后重跑 1,620 项，1,609 通过，11 跳过。后续改动单独跑相关回归 |
| 迁移 | 独立临时 PostgreSQL 从已有数据的旧版升级至 0040，1 项通过 |
| 研判与回归 | 16 个专项用例，覆盖 29/30/31、19/20/21、60/61、截止与清理、复核保护、日历、权限失败、重放、关停和交易关联。含专项的最后一轮后端回归 150 项全部通过 |
| OCTOP | 1.0.3 容器内 86 项通过，使用测试模型接口。四任务全启用、部分暂停、注入更新错误和恢复另有模拟客户端测试 |
| ETF 与前端 | ETF v3.2 专项 38 项通过。Node 22 前端 154 项全部通过，含只读页面九行、兜底市场独立列和预警分组 |
| 发布 | release.sh 语法、四开关正反例、双容器映射、两份 Dockerfile 的 COPY 清单均通过。静态资源补入 .dockerignore。未运行完整生产镜像构建和发布 |
| 实际接口 | 调测账户访问 CN_ETF 整池分钟接口返回 HTTP 403。使用批量入口请求 2026-12-31 的 510300.SH 与 516350.SH，每只 241 条，09:30 至 15:00，覆盖 240 个结束标记分钟，单位 CNY_ETF_LOT_100 |
| 回放 | 真实批量返回配合模拟 403 和测试因子，验证补缺、落库、一个 Outbox 事件、第二消费者零请求、重复核验无新增修订。真实 041 和 042 日期及字段抽查通过。执行端 12 月 31 日 10:35 正式任务板块、产品及报告字段结构只读核对通过。调测结束已清理隔离源码和临时数据副本 |
| 证据投影 | 2026-12-31 10:35 的冻结市场数据，1,667 只报价、242 个板块，14 个焦点、40 个有效配对、26 只去重 ETF，程序构造约 1.00 秒、完整上下文含内部审计 41,860 字节 |
| 扩容模拟 | 将上述 242 个板块都标为风险候选，取前 30，100 个配对，97 个有效，3 个报价过期，约 0.92 秒、含审计 107,540 字节。此项人工扩容未调用模型 |

### 复查命令

在仓库根目录使用项目测试环境。集成测试需要 STAGE2_TEST_ENV_FILE 和隔离的 PostgreSQL、Redis。迁移测试专用的 STAGE2_MIGRATION_ENV_FILE 只指向空的临时测试库。OCTOP 测试在安装其原生依赖的镜像中执行。

```bash
python -B -m unittest discover -s tests -p test_migration_upgrade.py -q
python -B -m unittest discover -s tests -p test_research_validation.py -q
python -B -m unittest discover -s tests -p test_native_rounds.py -q
python -B -m unittest discover -s tests -q
PYTHONPATH=tests python -B -m unittest tools.etf_v32_acceptance -q
python -B -m unittest discover -s tests_octop -q
python -m tools.configure_octop_light --check
node --check web/research-validation.js
node --test tests/*.mjs
bash -n deploy/release.sh
bash -n deploy/test-rig/ci.sh
git diff --check
```

### 放行前待办

- T11、T14、T30 需交易日真实轻轮、正式模型、程序回执、广播确认和到期收益组成的单条链路，以及普通日、震荡下行峰值日的同输入模型对照。当前只有分段实测和夹具，未调用真实 DeepSeek。T13 的全量成交、费用及开盘退出逐字段开关对照尚待补充。
- T16～T19、T27、T28 仍需受控验证多消费者并发、实际 Redis 故障与重连、整池成功响应和现场四任务回读。调测账户整池 403 保留为权限缺口，未更改订阅或凭据。
- T24～T26 需冻结独立校准样本和评价带，验证 041 到 042、真实复权因子迟到的修订链。历史轮次的实际模型、调用次数和 Token 缺少唯一关联，显示缺失。负荷中的字节量按持久化结构重新编码，包含业务字段，与传输封装、模型 Token 分开。
- 板块当前按起止及跨日收盘确认，尚缺全分钟路径指标。交易回执当前展示模拟周期结果及实盘跟随，尚缺实盘逐笔费用收益和首次发现至确认间收益。导出按本页处理。
