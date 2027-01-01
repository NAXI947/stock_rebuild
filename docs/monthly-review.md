# 板块轮动月度复盘

[月度导出](../tools/monthly_book.py) 的个股规则附表取前向个股事件，与 WEB 的规则追踪一致。「个股双账户流水」增加准入版本、熊市门限。有新版本日结时输出「个股门限对照」，按日、实验、PURE / FUSED、准入版本和门限列出买单数、去重后的已成交买单数、卖出成交笔数、费用及含费已实现净额。部分卖出按实际成交归属原入场组，未卖出时净额留空。主组与观察组独立核对，费用已在净额中分摊。

规则追踪附表增加「规则配置索引」：与 Web 同源列出资产、规则编号、名称、分类、编辑入口、参数组、固定说明及 `#rules/...` 定位。该表用于从盈亏记录找到配置位置；规则贡献和主项仍按事件时版本统计。索引由 `rule_configuration.workbook_rows()` 生成。

每个自然月生成一份 Excel。周期按上海时区最终平仓月份登记，跨月开仓、分批卖出保留在同一周期。正式观察从 2026-11-30 开始，历史验数稿另存。费用由账户维护人后续处理，费用证据不足的周期只列毛收益。

“规则主项”表在末尾保留事件发生时的 ETF 策略版本和校验器。首次生效前记为版本 0、P0，之后按账户历史中的生效时间匹配。个股记录这两列留空。

## 运行与取表

独立采集容器名为 `stock-v4-monthly-review`。使用执行机本地已有的 worker 镜像、交易日历、供应商配置和 PostgreSQL 只读事务。每天的更新以及跨月归档都由同一进程完成。

| 项目 | 执行机位置 |
|---|---|
| 独立复盘库 | `/opt/1panel/apps/local/stock-system/monthly-review/data/review.sqlite3` |
| 正式月表 | `/opt/1panel/apps/local/stock-system/monthly-review/data/months/YYYY-MM.xlsx` |
| 历史验数 | `/opt/1panel/apps/local/stock-system/monthly-review/data/verification/` |
| 版本化脚本 | `/opt/1panel/apps/local/stock-system/monthly-review/releases/` |

执行机上运行以下命令。正式月表可随时从已保存数据重新生成；手工填报与签核请保存在另存的副本。

```sh
docker exec stock-v4-monthly-review python -B -m tools.monthly_review status
docker exec stock-v4-monthly-review python -B -m tools.monthly_review export --month 2026-12
docker logs --tail 10 stock-v4-monthly-review
```

从已配置 `telestock` 的电脑取回某月月表，例如

```sh
scp telestock:/opt/1panel/apps/local/stock-system/monthly-review/data/months/2026-12.xlsx .
```

## 采集口径

- 日线优先读已保存的正式行情（2026-12-15 起为 TickFlow 日线，此前为 Tushare 批次）和可核实的次日前收。已成交、在持、待成交 ETF 及有明确资料暂停证据的大类踏空候选按需补齐。盘后仅对缺失的日期使用既有 Tushare `fund_daily` 配置，沿用共享限流并记录请求。前收与正式日线分别标来源。盘后补到的数据用于回算时，表中保留相应说明。
- 目标减半、移动止盈、持有时间上限、滞涨退出在实际卖出后进入当日观察名单。先复用 `v22_quotes`、共享行情与已有盘口，缺买一时按名单批量读现有 TickFlow 盘口。交易有长期挂单时，复盘盘口降频为最多每 15 秒一批。共享报价超过 12 秒未更新才定向补查。原行情轮询在 14:57 结束，此后按标的取到收盘，最多再查十次迟到的收盘报价。记录行情、盘口各自的源时间。
- 采样节拍约 5 秒。遇到缺帧、买一无报价或深度不足，实验列显示原因。15:00 的收盘价、采样中见到的最高价、可核实的卖后最高价分别存放。既往缺失的盘口只用已有记录回放。
- 盘后 16:10、18:10 两个窗口更新本月生成稿。跨月后补齐尚未归档的月份。停机恢复时对错过的合格退出日回查已经落库的观测。取得迟到资料后，可用 `export --month` 更新指定历史月份。
- 月表按实际笔数扩展，大类按报告去重；相同暴露的并列 ETF 保留在明细页。策略阈值和签核状态由复核人结合有效样本确认。交易账户、交易规则、模型提示和费用配置均由原系统管理。

## 口径标注

- 自 2026-12-09 起门限为 `exit_parameter_sets` 版本 1，月表以 `closed_cycles[].parameters_version` 区分，标注 `v2.2.1-param` 口径。2026-12-24 起 `关闭周期` 表末追加 8 列门限底座字段（`门限版本`、`ATR来源`、`生效ATR`、`当笔止损线`、`当笔保本线`、`当笔目标线`、`当笔回撤线`、`最大持有天数`，总计 50 列）；`入场门禁拦截明细` 在保留原始 `T+1 / T+3 涨跌幅` 与收盘广度的基础上追加 9 列（总计 30 列），包含当档门限线及与线上工作台同口径（`v22-regime-thresholds-net`）的「按门限模拟收益率」「门限触及结果」，仅读本地已有 `md_bars` 与 `supplier_market_batches` 日线，不调用 Tushare 补齐。
- 日线多头列（`metrics(period=20)`）与线上 OCTOP v2.2.1 震荡档入场过滤调用同一纯函数 [daily_trend](../modules/strategy_hermes/stage2/daily_trend.py)：`MA20_prev=(C1+…+C20)/20`、`MA20_now=(C2+…+C20+P)/20`，多头为 `P>MA20_now 且 MA20_now−MA20_prev≥0`；一致性由 [测试](../tests/test_monthly_daily.py) 固定。月报读本地复盘库日线（缺 T-1 时用次日报价昨收 `NEXT_SESSION_PRE_CLOSE`），线上读 `etf_statistics_daily`，仅缺 T-1 时用研判冻结报价的 `pre_close_cny`；两边日线来源不同时以各自记录为准。
- 大类映射在 `tools/sector_families.json`，2026-12-08 补登：稀土永磁 `kaipanla:801016` → 有色/黄金，大飞机 `kaipanla:801358` 与燃气轮机 `kaipanla:801880` → 军工/商业航天，卫生护理 `kaipanla:801956` → 医药/创新药。2026-12-08 23:00 起采集器使用版本目录 `releases/3c75806-v221` 与 worker 镜像 `f7401546`（新版 `tools/monthly_daily.py` 从 worker 镜像导入 `daily_trend`，须用含 `84fb162` 及以后的 worker 镜像启动）。

## 代码和测试

主入口为 `tools/monthly_review.py`，日线、卖后行情、月表分别在 `tools/monthly_daily.py`、`tools/monthly_quotes.py`、`tools/monthly_book.py`。正式账户处于只读事务，SQLite 保存复盘证据及请求记录。导出在同一目录内原子替换自动生成稿。

在解压后的目录，可用服务器现有镜像运行测试或启动独立采集器：

```sh
python3 deploy/monthly_review_service.py --worker stock-v4-concurrency-worker-1126 test
python3 deploy/monthly_review_service.py once collect --saved-only
python3 deploy/monthly_review_service.py start
```

第一条命令适用于当前调测机。后两条命令适用于执行机。已有同名采集器时，使用上面的 `docker exec` 命令操作。要停掉采集器可执行 `docker stop stock-v4-monthly-review`。SQLite 和已生成的月表保存在宿主持久目录。

## 双账户月度核对

当所选区间存在双户日记录时，[monthly_book.stock_dual_sheets](../tools/monthly_book.py) 增加“个股双账户净值”和“个股双账户流水”。按实验、账户、北京时间、决策帧和订单号核对。日结包含累计费用和净值，流水的实际费用与已实现盈亏按成交事件计，报单预占与撤余释放分别记录。跨月卖出通过入场订单号关联。两页均不进入 ETF 汇总。[规则说明](stock-dual-paper.md)。


## 复盘规则工作表（调测）

新增规则贡献与规则主项两个工作表。规则主项最后三列为待评估代码、待评估原因和总账主项。跨月复核按事件键校对规则内元和总账元，ETF 的区间前影子占用继续参与容量判断。tools.monthly_book.policy_sheets 复用两类 API 的聚合器，在月报只读 PostgreSQL 连接上执行。月报容器需要同时包含同一版本的 modules 和 tools，须分别验证月报脚本挂载与后端镜像版本。详见[策略与口径](strategy-policy.md)。
