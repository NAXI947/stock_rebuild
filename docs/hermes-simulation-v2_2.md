# Hermes v2.2 模拟账户

worker 只运行模拟账户（`HERMES_EXECUTION_BACKEND` 仅支持 `sim`）。实盘下单由独立的 `hermes-live-follow` 按模拟周期换算份额完成，见 [QMT 实盘链路](qmt-live-shm.md)。

`hermes_signal_cycle_v2_2` 把已发布的板块判断、ETF 候选和行情送入一个共享资金账户。正式行情模拟使用 `LiveAccount`，冻结回放使用 `FrozenAccount`，两者共用撮合与风控逻辑，使用各自的账本表。

当前正式配置、详细公式、参数表和调参入口见[实盘策略 v1.3](strategy-and-architecture.md)。Web 端「回测工作台」与模拟舱视图已退出并合并至「研判对比」与「实盘记账」，本文只保留策略账户后端的运行入口、持久化和回放方法。

## 同板块开仓限制

每个报告事件只处理一份报告。`stage2/v22_inputs.py` 将 `known_exposure`（比例）和 `mean_amount_cny`（元）投影为 `exposure`、`turnover`。`account_v22.sector_leaders` 按 `sector` 分组，依次按暴露度降序、成交额降序、代码升序选一只。缺值排序按零处理，原准入门槛继续执行。其余只记 `SECTOR_LOWER_RANK`，首选被拒或撤单也不替补。

`allocate` 每次建单前检查持仓的 `sector` 和未完结买单的 `candidate.sector`。冲突记 `SECTOR_OCCUPIED`，移出队列且不预占资金。待卖及部分卖出仍占用，卖净或撤买后无其他占用时释放。两类原因沿用账户 `audit`。不回改存量订单、持仓或原始报告。新代码回放采用新规则，复现旧基线须使用原代码版本。

## 配置与运行入口

| 项目 | 当前仓库的配置 |
| --- | --- |
| 策略 | `MODEL_EVALUATION_RULE=v2.2`（也接受全名）、`REGIME_MODE=DUAL`、`ETF_REPRESENTATIVENESS_MODE=V3_ENFORCE`、`HERMES_TRIGGER_MODE=octop` |
| 正式行情模拟 | 在生产模式启用调度与官方采集，向 worker 提供交易日历、映射、共享快照键、行情供应商配置和 OCTOP transport。由一个 worker 获取同一命名空间的 ETF 采集锁。 |
| 本金、修订与成本 | 正式账户本金 50,000 元，目标启用修订 `v226-20261229`（基于 `feature/strategy-policy-v11` `0f2c631`：顺位硬拦截、`09:41:15` 早盘成交门控、弱势档 `1.8%/2.0%` 禁追高、`50%+50%` 分批建仓、T+0 `14:55` 收盘解锁及账户级接管存量持仓的 T+1 隔夜复核升级；存量 `v225-20261225`）。新买单及二批加仓按累计金额绑定万一费率、每单最低 5 元和单边 1 bp 滑点，避免二次起收 5 元最低手续费。`MODEL_COSTS_CONFIG` 为空的账户使用毛额。实盘成交和费用由 [QMT 实盘链路](qmt-live-shm.md)另行记账。 |
| 冻结账户 | `APP_ENV=test`、`FROZEN` 输入、`stock-v4:test:v22:` 前缀。回放文件显式给出本金、日历和事件，也可在既有测试 worker 中通过 `HERMES_V22_TEST_CONFIG` 指定场景。 |

服务入口为 `python -m modules.strategy_hermes.runtime worker` 和 `python -m modules.strategy_hermes.runtime api`。生产开关与私有配置的装配见[自动化运行手册](../deploy/AUTOMATION.md)。配置校验与正式、冻结账户的接线分别见[设置](../modules/strategy_hermes/stage2/settings.py)和 [v2.2 worker](../modules/strategy_hermes/stage2/v22_worker.py)。

## 资金分配与撮合

- 按大盘档位设置同时持仓及待买数量、资金使用上限。弱势为 2 只 / 40%，震荡为 3 只 / 70%，强势为 5 只 / 90%。每单预占同时受档位平均额度、本金的 25%、档位剩余额度和扣除已有预占后的现金限制。
- 买单用参考价和 ATR 检查偏移。可交易、两侧报价有效、价差不高于中间价的 0.25%、交易所盘口卖一总挂单（`ask1_depth_cny`）不少于 2 万元流动性门槛（与账户档位预占额度无关）时，按卖一及账户费用规则算出买得起的整手数。薄盘口分 5 秒复查，首次加三次仍不达标，取消并释放预占。14:55 截止买入。
- **v226 分批建仓与止损恢复**：`BEAR_DEFENSE` 账户下 `allocate()` 拆出首仓 `50%` 与加仓预占 `50%`（`pos["add_budget"]` 计入 `reserved`、不另占席位）；`account_v22.add_quote` / `book_add_fill` 负责二批加仓与累计手续费均价重算，成交后填单记 `action="BUY", order_action="ADD", tranche=2`，现价高于新止损线时撤消 T+0 `WAIT_T1` 硬止损单（`SUPERSEDED_BY_STAGED_ADD`）。`account_v22.cutoff()` 在 `14:55` 释放未动用 `add_budget` 并执行 T+0 收盘解锁（`T0_CLOSE_RECOVERED_CANCELLED`）。
- 卖单按买一和可卖批次撮合，保留 T+1、停牌或无买盘的等待原因。14:56:30 起停止新建卖单，14:57 起停止当日卖出撮合。硬止损清仓的 ETF 当日暂停重开。[账户与撮合实现](../modules/strategy_hermes/account_v22.py)

## 持仓退出

| 触发来源 | v2.2 处理 |
| --- | --- |
| 大盘档位 | 开仓时按前一交易日已收盘的沪深 300、中证 1000 指数和该 ETF 的 ATR20 生成退出线。指数不足回退震荡，现行修订在 ATR 缺失时按档位及 10%/20% 涨跌幅回退。未绑定修订的旧周期沿用各线下限口径。盘前重算保存调整前后值，硬止损价和已启用的移动保护价只向上调整。 |
| 盘中报价 | 开盘至 09:35 前仅判价格硬止损。09:35 起先更新峰值、保本及移动止盈线，再依次检查保本、硬止损、移动止盈、时间退出、目标止盈减半。14:05 起检查持有上限与滞涨；达到上限时，当日最近有效方向为非重复 `UP` 或浮盈达到 ATR，可豁免本次上限退出。 |
| 主板块报告 | 明确退潮申请全清。同日多次减弱只计一天，首次且尚未减仓时申请减半，第二个减弱交易日申请全清。独立的新 `UP` 清零计数，`HOLD` 保留。转弱须通过量价确认才计数，见[实盘策略 6.8](strategy-and-architecture.md)。 |
| 隔夜待卖 | 全清单先查价格是否急跌。现行修订的隔夜硬止损单最晚于 09:40 根据次日走势、VWAP 和已发布早盘方向按条件撤销一次。目标减半单自 09:40 复核，浮盈仍达目标线的 60% 时继续撮合。硬止损后同日禁买及次日净额豁免详见现行策略。 |

各档 ATR 倍数、上下限、滞涨天数、持有上限的代码默认值和判定函数在 [ratchet_v22](../modules/strategy_hermes/ratchet_v22.py)。账户实际使用的门限可在工作台「ETF止盈止损门限」修改，按版本在下一个盘前生效并重算已有持仓，规则见[现行策略 6.1](strategy-and-architecture.md)。旧 v2、v2.1 周期已全部迁移，不再保留单独说明。

## 入场过滤、红灯、转弱确认与修订

震荡档日线多头过滤、弱势与震荡档禁追高、盘中系统性风险红灯（买入端、卖出覆盖层、`FAST_EXIT`）、AI 转弱量价确认与尾盘修复、策略修订的切换，规则和参数统一写在[实盘策略 v1.2](strategy-and-architecture.md) 的 5.1、5.3、6.8、6.9 和 6.14。账户事件 `sys_risk`、`strategy_revision` 经 `v22_replay.apply()` 分发，持久化在账户事件流，回放得到同样结果。

## 行情与持久化

启用官方采集时，worker 在交易时段按 5 秒节拍批量取 TickFlow `CN_ETF` 行情。正式轮次和待价补价复用已提交的当日报价。账户消费与行情接收分别运行，按待成交订单冻结盘口请求范围，单批最多 100 只。行情连续故障达阈值暂停新开仓并撤销待买，恢复后重置。14:30 轮失败时，对有一次减弱且当日报价低于成本的持仓记复核提醒。[行情监控](../modules/strategy_hermes/stage2/v22_monitor.py) · [风险事件](../modules/strategy_hermes/risk_v22.py)

正式账户、事件回执和相关 ETF 报价分别保存在 `v22_accounts`、`v22_receipts`、`v22_quotes`。发布报告时在同一数据库事务写入账户变动、回执和待投递通知。模拟账户的成交、撤单和候补转待买 QQ 回执由[执行通知](../modules/strategy_hermes/stage2/v22_execution_notices.py)在同一账户事务内冻结写入 Outbox；薄盘口撤单写明“盘口卖一总挂单 X 元低于流动性门槛 20,000 元”，并另列释放的预占金额。相同事件 ID 和摘要可重试，摘要冲突回滚。市场快照和对应 Outbox 也同时提交，Redis 子进程负责投递。页面刷新、WebSocket 重连和回测均读取已保存结果。[发布事务](../modules/strategy_hermes/stage2/postgres.py) · [账户持久化](../modules/strategy_hermes/stage2/v22_replay.py)

## 冻结回放与验收

从仓库根目录运行。回放需要隔离的 PostgreSQL、私有测试环境文件和已准备的 JSON 输入。输入含 `input_kind="FROZEN"`、`capital`、`calendar`、按时间排列的 `events`。每个事件保存唯一 ID、到达时刻和源时刻。测试场景可提供已核实的权益登记、除息、到账和拆分时点，缺失的历史步骤从生效前的冻结账本恢复后依序回放。

```sh
python -B -m modules.strategy_hermes.stage2.v22_replay --env-file "$PRIVATE_TEST_ENV" --namespace stock-v4:test:v22:sample "$BUNDLE"
python -B -m unittest discover -s tests -p test_engine_v22.py -q
python -B -m unittest discover -s tests -p test_v22_freeze_rules.py -q
python -B -m unittest discover -s tests -p test_sys_risk_state.py -q
python -B -m unittest discover -s tests -p test_intraday_breadth.py -q
python -B -m unittest discover -s tests -p test_v22_prod_wiring.py -q
python -B -m unittest discover -s tests -p test_market_stream.py -q
```

真实运行验收按报告、订单、盘口、成交、工作台和 QQ 回执串联核对。冻结输入检验规则与恢复；供应商覆盖、已部署版本及实收费用以各自环境的实际记录为准。


## v225 可选政策（调测）

版本 0 保留修订路径。首次生效后新候选、订单和持仓冻结政策版本。盘前先切换修订，再由同一账户事务应用政策与退出门限。在途买单会推迟政策切换。新增影子记录与业务审计分表，历史冻结包无需补字段。详见[策略与口径](strategy-policy.md)。

### 迁移 0035 的策略覆盖

v226 账户支持 etf-policy-2。两批比例、成交门控、止损复核与解锁按有效策略执行。未显式设置时，旧仓的隔夜止损单沿用事件时账户复核和保护线规则。正数补仓预占未释放时预约延期。原挂单保留触发价、费用和持仓开仓修订。历史回放按 strategy_revision 事件更新后续计算。详见[生效矩阵与边界](strategy-policy.md)。
