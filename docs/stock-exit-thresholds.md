# 个股止盈止损门限与收益核对

本功能用于个股研究。ETF 使用原模拟账户和原实盘链路。个股默认没有生效版本，首次使用需预览并预约。模板来自已有 sim_exit_v1 规则，三个档位分别保存，未按本轮历史样本调参。

## 编辑和生效

[工作台页面](../web/stock-exit-thresholds.js) 调用 [鉴权路由](../modules/strategy_hermes/workspace_web.py) 的 `/api/v2/workspace/stock-exit-thresholds`。GET 读取模板、历史和统计，POST 到 `/preview` 预览，POST 到基础路径提交，POST 到 `/cancel` 撤销。提交完整九组小数比例、预览摘要和调整原因。预览中的在途样本按已存峰值试算，最多展示 30 笔。试算不写收益。

| 板别 | 硬止损 | 一级启动 | 一级回撤 | 二级启动 | 二级回撤 | 炸板回撤 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 主板 | 4% | 2.5% | 2% | 5% | 1.5% | 1.5% |
| 创业板、科创板各自保存 | 6% | 4% | 3% | 8% | 2.5% | 2.5% |

各比例大于 0 且小于 100%，页面支持四位小数百分比，二级启动高于一级。弱势防御、震荡轮动和强势进攻分别配置。交易日北京时间 08:55 前预约当日，其他时点顺延下一交易日。缺日历拒绝预约。[版本服务](../modules/stock_penetration/exit_thresholds.py) 按运行空间互斥，预览过期返回 409。前向个股任务在交易日 09:00 起应用，延迟启动按实际时间切换。提交人沿用工作台共享身份 workspace。撤销仅限待生效版本。恢复历史参数须重新预约。

## 交易与对账

[分钟回放](../modules/stock_penetration/exit_replay.py) 按入场决策时间查当时已应用的个股版本，再用当时已采集的前一交易日收盘指数序列计算 DUAL 档位。缺档位证据时跳过该版本的退出计算。旧记录保留，缺版本的诊断结果不进入新版收益。未调整 ETF 订单或存量持仓。

T+1 初始保护线为入场价乘以（1 − 硬止损）。每分钟先检查旧线，一级启动后取旧线、成本乘以 1.003、峰值乘以（1 − 一级回撤）的最大值。二级取旧线与峰值乘以（1 − 二级回撤）的较高值。新线下一根生效。上一分钟封涨停后检查炸板回撤。时间退出为 14:50。触发后按后续可成交分钟模拟，缺跌停价不填成交，受阻跟踪至 T+3。费用按入场记录的往返基点计算。固定三日触达与 T+1 观察指标另列。

[规则追踪](../modules/stock_penetration/rule_tracking.py)（`stk-pen-rule-tracking-v4`）与[月度 Excel](../tools/monthly_book.py) 复用已存退出结果。有版本样本时，工作簿按入场月份增加“个股分钟退出”表。按入场编号、标的、版本、档位、板别、价格、费用和净收益核对，前向与回放分列模式。仅 EXITED_SIM 计入退出净收益。`STK_SIGNAL_PHASE_OR_REUSE`（非入场阶段/重复证据）改为诊断单列，不再计入个股风控总账；所有 `ENTRY_BLOCK` 单规则及分类内 `ENTRY_BLOCK` 按当档席位上限截断，跨规则总账单日新增虚拟席位封顶 `5` 席，分类卡片主数字展示总账归属值并内联规则双边金额或 T+1 避跌/踏空笔数；母 ETF 基准轨保留 `REPLAY` 因果模拟净收益；存在已应用个股门限版本且分钟线与涨跌停证据完备时，可对被拦截个股做只读因果测算（绝不使用 ETF 门限）。规则汇总同时展示规避风险、丢失利润、净贡献，待门限结算规则另展示 T+1 避跌/踏空次数。规则影响金额为对照估计，不能当作账户净值。

## 调测和回退

在已加载项目隔离环境变量的容器中，按[发布手册](../deploy/README.md)停止接领任务并收尾。执行迁移后分别启动 API 与 worker。下面是运行入口。

```sh
python -B -m modules.strategy_hermes.runtime migrate
python -B -m modules.strategy_hermes.runtime api
python -B -m modules.strategy_hermes.runtime worker
```

[迁移 0032](../modules/strategy_hermes/stage2/migrations/0032.sql) 新增独立表与退出版本、档位列。STK_PEN_ENABLED 控制个股 worker，STK_PEN_SAMPLING 控制前向采样，STK_PEN_FIXED 控制固定标尺与盘后分钟任务，STK_PEN_EXIT_REPLAY 控制分钟退出。开关保留原默认值。回退时暂停个股任务，保留版本与回执，恢复原应用镜像。旧程序不读取新门限，恢复新版后再检查待生效版本。

隔离测试需配置 STAGE2_TEST_ENV_FILE、测试 PostgreSQL、Redis 及项目依赖，以下命令在仓库根目录执行。

```sh
PYTHONPATH=tests python -B -m unittest tests.test_stock_penetration_exit tests.test_stock_penetration_outcomes tests.test_stock_penetration_rule_tracking tests.test_stock_penetration_sampling tests.test_stock_penetration_scoring tests.test_stock_penetration_sources tests.test_stock_penetration_store tests.test_monthly_book tests.test_workspace_web tests.test_market_stream tests.test_restriction_impacts tests.test_exit_thresholds tests.test_candidate_outcomes
node --test tests/test_exit_thresholds_ui.mjs tests/test_stock_penetration_ui.mjs
```

冻结用例以 2026-12-25 的入场、12-28 的分钟线验证版本切换。12-28 09:33:59 时尚未收到可用分钟线，缺跌停价时未成交。补齐证据后按入场版本 2% 硬止损模拟退出，随后版本 8% 未影响旧样本。档位分类使用固定测试值。合批测试替换了供应商请求函数，记录调用参数。真实交易日还需记录供应商物理请求数、广播延迟、恢复后的重复事件、ETF 交易耗时和个股逐笔回执。

## 双账户前向保护

[双账户模拟](stock-dual-paper.md) 在实验创建时冻结当时生效的个股参数，尚无生效版本时使用 SIM_TEMPLATE_V1，同时保留真实版本表原状。已成交成本确定初始保护线，T+1 用前一已观察分钟的峰值更新保护，按旧线、开板、14:50 时间出口依次处理。触发后等新买一。未成交份额继续跟踪。五秒观测与盘后分钟回放分别记账，既有实验保持原参数，调参比较使用新实验。
