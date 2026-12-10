# ETF 资料维护

OCTOP 的维护专家在交易日使用北京时间 10:00 主维护和 14:15 缺项复核。两个窗口分别在 10:15、14:27 关闭。每个逻辑任务共用 120 次物理请求和累计 12 分钟活动预算，分页、重试和恢复均计入。另有 `eod_history`（窗口次一交易日 05:00–05:45），由 worker 在交易日 05:00 后向同一维护队列提交，补前一已收盘交易日的 ETF 日线与复权因子，不做资料、材料或映射维护，单任务最多 48 只、96 次物理请求；全部成功时不发 QQ，部分完成或失败时按维护回执通知。Tushare 当日日线在收盘后数小时、时间不固定才入库（实测 15:42 未发布、16:30 前后才有，个别日 16:35 后仍无），所以依赖 Tushare 日线的任务都不在交易日当天运行。维护只产出资料、映射和回执。研判五轮和行情采集使用各自入口。

| 资料 | 范围和周期 |
| --- | --- |
| 股票、ETF 目录与日历 | 常规每 7 天检查。缺名 ETF 先读已存目录，仍缺时每个维护日最多补查一次在市目录。 |
| 板块成员 | 每轮最多 8 个板块、每板块 8 页。持仓、活动和其他方向分配名额，未完成的目标记录游标。新名单不完整时保留能核验的最近完整名单及原日期。 |
| 指数权重 | 常规每 7 天检查已发布的月度权重，每轮最多 8 个指数。已登记归属和显式关联优先，来源未完整时保留旧完整权重及待核材料。 |
| ETF 历史与规模 | 主维护选最多 24 只、次日 05:00 的 `eod_history` 选最多 48 只更新历史统计，复核槽只处理失败目标。选品第一层为当前持仓、待买单和已发布映射中当前可开仓（准入 READY）的白名单，三者并列、按已存历史最旧者优先（同样新旧时持仓、待买在前）；其次为最近一个交易日报告推荐，再次为常规轮换（主维护至少保留 1 个轮换位）。05:00 窗口以前一交易日为最后一天，当天 09:35 即有 T-20..T-1；该日线仍缺时，由研判冻结报价的昨收回补 C20。规模与份额按已完成交易日、实际取得时间及缺项日期维护。 |
| 产品规则 | 检查官方材料摘要，支持首次审阅、变更后复核和追加发布。受控手动 `materials` 与 `verify` 可在盘外处理已绑定的静态资料。 |

`market` 检查到期资料，`retry` 复核持久待补及失败项，也可接手主维护后首次出现、尚无成员的板块。维护专家最多 24 次模型调用，可用四个工具：准备、状态、材料上下文、审阅提交。状态包含目标、材料、申请、发布版本和通知回执。操作见 [产品核验](etf-product-verification.md)，配置与任务安装见 [OCTOP 自动化](octop-native-automation.md)。

## 状态与恢复

已核验资料追加到 `maintained_mappings`，按 `available_at` 截止读取。失败只影响对应资料，后续轮次可读取有日期的旧版本。已发布的完整成员、权重及可追溯的供应商日期均保留。LIVE 账本在原事务和命名空间锁内投影日历，只添加账本水位后的新日期，以维持已有批次的 T+1 日期。

维护任务受发布暂停、租约、请求和队列限制。已核验的申请在成功发布事务中变为 `PUBLISHED`，终态和 QQ Outbox 同事务保存。投递失败复用已保存的反馈。工作台刷新、回放和 QQ 重投读取本地结果。

## 代码与测试

[维护窗口](../modules/strategy_hermes/maintenance_policy.py)、[维护队列和历史统计目标](../modules/strategy_hermes/etf_maintenance.py)、[映射维护](../modules/strategy_hermes/stage2/mapping_maintenance.py)、[执行日历](../modules/strategy_hermes/stage2/execution_calendar.py)。

在配置 `STAGE2_TEST_ENV_FILE` 的隔离 PostgreSQL / Redis 环境运行：

```sh
python -B -m unittest discover -s tests -p test_etf_maintenance.py -v
python -B -m unittest discover -s tests -p test_mapping_maintenance.py -v
python -B -m unittest discover -s tests -p test_execution_calendar.py -v
```
