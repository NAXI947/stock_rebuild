# ETF 资料维护

OCTOP 的维护专家在交易日使用北京时间 10:00 主维护和 14:15 缺项复核。两个窗口分别在 10:15、14:27 关闭。每个逻辑任务共用 120 次物理请求和累计 12 分钟活动预算，分页、重试和恢复均计入。另有 `eod_history`（窗口次一交易日 05:00–05:45），由 worker 在交易日 05:00 后向同一维护队列提交，补前一已收盘交易日的 ETF 日线与除权因子，不做资料、材料或映射维护，单任务预算 96 次物理请求；没有失败产品时不发 QQ，有产品待补时按维护回执通知。维护只产出资料、映射和回执。研判五轮和行情采集使用各自入口。

| 资料 | 范围和周期 |
| --- | --- |
| 股票、ETF 目录与日历 | 常规每 7 天检查。Tushare `etf_basic` 是 ETF 目录的唯一来源；没有跟踪指数代码的行（新上市、货币基金等）不进映射，只在维护回执里计数，Tushare 补上代码后自动纳入。缺名 ETF 先读已存目录，仍缺时每个维护日最多补查一次在市目录。 |
| 板块成员 | 每轮最多 8 个板块、每板块 8 页。持仓、活动和其他方向分配名额，未完成的目标记录游标。新名单不完整时保留能核验的最近完整名单及原日期。 |
| 指数权重 | 唯一来源为 Tushare `index_weight`（指数公司月度权重的转发）。权重和在 100%±0.5% 内即为完整，不再向中证/国证官网核对成份清单或历史权重文件；和不足 100% 的批次保留为未核验，有登记样本数的国证指数据此给出“部分权重”上界。`_weight_targets` 跳过已由产品规则明确拒绝且未持仓的非债券指数；对于 12 月 10 日前已存满额（100%±0.5%）但仍标为未完整的存量权重及已过期 `aum:<date>` / 非准入指数待补记录，可通过 [`clean_reference_pending`](../tools/clean_reference_pending.py)（生产容器用 [`reference_pending_container_script`](../tools/reference_pending_container_script.py)）离线重判并清理。每轮最多 24 个指数：持仓和已登记归属优先，其中 12 个名额留给轮换，已有权重每 28 天复查一次。 |
| ETF 历史与规模 | 历史统计（日线与除权因子）来自 TickFlow，见下节。05:00 的 `eod_history` 以前一交易日为窗口最后一天，覆盖全部目录产品，当天 09:35 即有 T-20..T-1；主维护只补窗口仍不完整的产品，复核槽只处理失败产品。该日线仍缺时，由研判冻结报价的昨收回补 C20。规模与份额仍来自 Tushare，按已完成交易日、实际取得时间及缺项日期维护。 |
| 产品准入 | 每次维护发布时由 [`product_admission`](../modules/strategy_hermes/stage2/product_admission.py) 按目录行和交易所规则表重新判定，不发请求、不审阅材料。准入条件：目录 `etf_type` 为纯境内、在市、有跟踪指数，且产品名或指数名不含增强/主动/量化、QDII/跨境/港股/沪港深/恒生、北证、债/货币、黄金/白银/原油/期货/商品。准入产品统一写入交易单位 100 份、`T+1`、涨跌幅 10%，代码 588 开头或名称含创业/科创/双创/创成长/创蓝筹/创价值的为 20%。`rule.verified_at` 取目录行的取得时间，`effective_at` 取规则表生效日 2026-07-06，`rule.basis` 记目录批次与涨跌幅依据。交易所修订规则时改规则表并提升 `RULES_VERSION`，下一次维护自动重判全部产品；运维也可用 `python -B -m modules.strategy_hermes.stage2.product_admission --apply` 立即按当前目录重新发布映射。 |

`market` 检查到期资料，`retry` 复核持久待补及失败项，也可接手主维护后首次出现、尚无成员的板块。维护专家最多 24 次模型调用，只有准备、状态两个工具。状态包含映射版本、各类资料结果、准入计数和通知回执。配置与任务安装见 [OCTOP 自动化](octop-native-automation.md)。

## ETF 日线与除权因子（TickFlow，`etf-history-v2`）

自 2026-12-15 收盘后，ETF 日线只取 TickFlow，Tushare `fund_daily`、`fund_adj` 的逐只采集已停用，已存的 Tushare 批次保留但不再读取。

| 项目 | 做法 |
| --- | --- |
| 接口与额度 | `/v1/klines/batch`（`period=1d`、`adjust=none`、27 根）和 `/v1/klines/ex-factors`，每次请求最多 200 只。订阅额度为两个接口各 60 次/分；一批先取除权因子、间隔 1.1 秒再取日线。全部目录产品约 8 批、16 次请求。 |
| 范围与顺序 | 窗口为最近 25 个已收盘交易日。目标是窗口不完整的全部目录产品，持仓、待买排在最前的批次，其余按代码顺序；没有名额上限，也没有轮换。 |
| 归一化 | 只保留窗口内已收盘的交易日，盘中未收盘的当日 K 线丢弃。前收为前一根收盘价除以当日除权因子，按 0.001 元四舍五入；响应里没有前一根日线的交易日（上市首日）不入库。成交量由手换算为份，成交额单位为元。开高低收不自洽、时间戳不是交易日零点或日期乱序时，该产品本轮记失败，其余产品照常入库。 |
| 复权因子行 | `etf_statistics_adj` 为除权因子按日累乘的值，覆盖窗口各日和下一交易日；读取方只比较前后两日是否相等。 |
| 存储 | 每只产品各存一份日线批次和一份复权批次（`provider=tickflow`，`endpoint=etf_statistics_daily`、`etf_statistics_adj`，`scope.ts_code`），读取方按产品取最近 3 份；每批的原始响应另存一份（`endpoint=etf_statistics_klines`）。 |
| 产品状态 | `READY` 为上市以来窗口内各交易日齐全；`STORED` 为已入库但少于窗口（停牌等）；`EMPTY` 为来源无数据（TickFlow 不提供的 LOF、当日刚上市）；`FAILED`、`UNAVAILABLE` 为数据被拒或请求失败，下一个窗口重试。一批里没有任何产品可用时整批按来源故障处理。回执只列汇总和前 8 只待补产品。 |
| 请求预算 | 每个窗口每个接口最多 12 次逻辑请求；同一窗口内失败的请求不重发，由下一个窗口处理。请求同时计入维护任务的物理请求预算。 |
| 运维补采 | `python -B -m modules.strategy_hermes.stage2.etf_statistics <名称>` 在维护窗口之外按同样的规则补采一次（发布或错过 05:00 时使用），以 `operator-<名称>` 记账。 |

实现见 [etf_statistics.py](../modules/strategy_hermes/stage2/etf_statistics.py) 与 [etf_maintenance.py](../modules/strategy_hermes/etf_maintenance.py)，用例见 [test_etf_statistics.py](../tests/test_etf_statistics.py)。

## 状态与恢复

维护结果追加到 `maintained_mappings`，按 `available_at` 截止读取。失败只影响对应资料，后续轮次可读取有日期的旧版本。已发布的完整成员、权重及可追溯的供应商日期均保留。LIVE 账本在原事务和命名空间锁内投影日历，只添加账本水位后的新日期，以维持已有批次的 T+1 日期。

维护任务受发布暂停、租约、请求和队列限制。终态和 QQ Outbox 同事务保存。投递失败复用已保存的反馈。工作台刷新、回放和 QQ 重投读取本地结果。

## 代码与测试

[维护窗口](../modules/strategy_hermes/maintenance_policy.py)、[维护队列和历史统计目标](../modules/strategy_hermes/etf_maintenance.py)、[映射维护](../modules/strategy_hermes/stage2/mapping_maintenance.py)、[执行日历](../modules/strategy_hermes/stage2/execution_calendar.py)、[工作台映射与白名单只读视图](../modules/strategy_hermes/etf_mapping_overview.py)（工作台「系统管理 → ETF 映射与白名单」，接口 `GET /api/v2/workspace/etf-mapping` 与 `/etf-mapping/export`，支持核查策略准入白名单、QMT 实盘 `allowed_etfs` 对照、板块穿透完成度及需人工处理项，并导出 4 类 CSV 明细）。

在配置 `STAGE2_TEST_ENV_FILE` 的隔离 PostgreSQL / Redis 环境运行：

```sh
python -B -m unittest discover -s tests -p test_etf_maintenance.py -v
python -B -m unittest discover -s tests -p test_mapping_maintenance.py -v
python -B -m unittest discover -s tests -p test_execution_calendar.py -v
```
