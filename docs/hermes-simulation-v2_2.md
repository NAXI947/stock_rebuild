# Hermes v2.2 模拟账户

worker 只运行模拟账户（`HERMES_EXECUTION_BACKEND` 仅支持 `sim`）。实盘下单由独立的 `hermes-live-follow` 按模拟周期换算份额完成，见 [QMT 实盘链路](qmt-live-shm.md)。

`hermes_signal_cycle_v2_2` 把已发布的板块判断、ETF 候选和行情送入一个共享资金账户。正式行情模拟使用 `LiveAccount`，冻结回放使用 `FrozenAccount`，两者共用撮合与风控逻辑，使用各自的账本表。

当前正式配置、详细公式、参数表和调参入口见[现行策略与系统架构](strategy-and-architecture.md)。

## 同板块开仓限制（2026-12-12 代码修订，随版本发布生效）

每个报告事件只处理一份报告。`stage2/v22_inputs.py` 将 `known_exposure`（比例）和 `mean_amount_cny`（元）投影为 `exposure`、`turnover`。`account_v22.sector_leaders` 按 `sector` 分组，依次按暴露度降序、成交额降序、代码升序选一只。缺值排序按零处理，原准入门槛继续执行。其余只记 `SECTOR_LOWER_RANK`，首选被拒或撤单也不替补。

`allocate` 每次建单前检查持仓的 `sector` 和未完结买单的 `candidate.sector`。冲突记 `SECTOR_OCCUPIED`，移出队列且不预占资金。待卖及部分卖出仍占用，卖净或撤买后无其他占用时释放。两类原因沿用账户 `audit`。不回改存量订单、持仓或原始报告。新代码回放采用新规则，复现旧基线须使用原代码版本。

## 配置与运行入口

| 项目 | 当前仓库的配置 |
| --- | --- |
| 策略 | `MODEL_EVALUATION_RULE=v2.2`（也接受全名）、`REGIME_MODE=DUAL`、`ETF_REPRESENTATIVENESS_MODE=V3_ENFORCE`、`HERMES_TRIGGER_MODE=octop` |
| 正式行情模拟 | 在生产模式启用调度与官方采集，向 worker 提供交易日历、映射、共享快照键、行情供应商配置和 OCTOP transport。由一个 worker 获取同一命名空间的 ETF 采集锁。 |
| 本金、修订与成本 | 正式账户本金 50,000 元，启用 `v22-freeze-20261127`。新买单绑定万一费率、每单最低 5 元和单边 1 bp 滑点，旧周期保留原费用规则。`MODEL_COSTS_CONFIG` 为空的账户使用毛额。券商实收和净额对账留待 QMT 接入。 |
| 冻结账户 | `APP_ENV=test`、`FROZEN` 输入、`stock-v4:test:v22:` 前缀。回放文件显式给出本金、日历和事件，也可在既有测试 worker 中通过 `HERMES_V22_TEST_CONFIG` 指定场景。 |

服务入口为 `python -m modules.strategy_hermes.runtime worker` 和 `python -m modules.strategy_hermes.runtime api`。生产开关与私有配置的装配见[自动化运行手册](../deploy/AUTOMATION.md)。配置校验与正式、冻结账户的接线分别见[设置](../modules/strategy_hermes/stage2/settings.py)和 [v2.2 worker](../modules/strategy_hermes/stage2/v22_worker.py)。

## 资金分配与撮合

- 按大盘档位设置同时持仓及待买数量、资金使用上限。弱势为 2 只 / 40%，震荡为 3 只 / 70%，强势为 5 只 / 90%。每单预占同时受档位平均额度、本金的 25%、档位剩余额度和扣除已有预占后的现金限制。
- 买单用参考价和 ATR 检查偏移。可交易、两侧报价有效、价差不高于中间价的 0.25%、交易所盘口卖一总挂单（`ask1_depth_cny`）不少于 2 万元流动性门槛（与账户档位预占额度无关）时，按卖一及账户费用规则算出买得起的整手数。薄盘口分 5 秒复查，首次加三次仍不达标，取消并释放预占。14:55 截止买入。
- 卖单按买一和可卖批次撮合，保留 T+1、停牌或无买盘的等待原因。14:56:30 起停止新建卖单，14:57 起停止当日卖出撮合。硬止损清仓的 ETF 当日暂停重开。[账户与撮合实现](../modules/strategy_hermes/account_v22.py)

## 持仓退出

| 触发来源 | v2.2 处理 |
| --- | --- |
| 大盘档位 | 开仓时按前一交易日已收盘的沪深 300、中证 1000 指数和该 ETF 的 ATR20 生成退出线。指数不足回退震荡，现行修订在 ATR 缺失时按档位及 10%/20% 涨跌幅回退。未绑定修订的旧周期沿用各线下限口径。盘前重算保存调整前后值，硬止损价和已启用的移动保护价只向上调整。 |
| 盘中报价 | 开盘至 09:35 前仅判价格硬止损。09:35 起先更新峰值、保本及移动止盈线，再依次检查保本、硬止损、移动止盈、时间退出、目标止盈减半。14:05 起检查持有上限与滞涨；达到上限时，当日最近有效方向为非重复 `UP` 或浮盈达到 ATR，可豁免本次上限退出。 |
| 主板块报告 | 明确退潮申请全清。同日多次减弱只计一天，首次且尚未减仓时申请减半，第二个减弱交易日申请全清。独立的新 `UP` 清零计数，`HOLD` 保留。`v221-*` 持仓见下文“AI 转弱双重确认”。 |
| 隔夜待卖 | 全清单先查价格是否急跌。现行修订的隔夜硬止损单最晚于 09:40 根据次日走势、VWAP 和已发布早盘方向按条件撤销一次。目标减半单自 09:40 复核，浮盈仍达目标线的 60% 时继续撮合。硬止损后同日禁买及次日净额豁免详见现行策略。 |

各档 ATR 倍数、上下限、滞涨天数、持有上限的代码默认值和判定函数在 [ratchet_v22](../modules/strategy_hermes/ratchet_v22.py)。账户实际使用的门限可在工作台「止盈止损门限」修改，按版本在下一个盘前生效并重算已有持仓，规则见[现行策略 6.1](strategy-and-architecture.md)。旧 v2、v2.1 周期已全部迁移，不再保留单独说明。

## OCTOP v2.2.1（`v221-*` 修订）

以下规则只对 `v221-*` 修订的账户或持仓生效，公式和参数见[现行策略 6.5](strategy-and-architecture.md)。

| 变更 | 处理 |
| --- | --- |
| 入场过滤 | 账户档位为震荡时，`daily_trend` 为 `READY` 且非日线多头的候选记 `SKIP_NON_BULLISH_DAILY_IN_RANGE`，同轮下一个合格候选递补；`UNKNOWN` 放行并记 `DAILY_TREND_UNKNOWN`。弱势、强势档不拦截。 |
| 红灯买入 | `sys_risk` 事件进入 `RED`：14:05 前撤全部待买、清空队列；14:05 起只撤早午盘（或缺 `slot`）的待买，尾盘单置 `fast_exit`。红灯期间早午盘轮次记 `SKIP_INTRADAY_SYS_RISK` 不入队，尾盘轮次照常入队并置 `fast_exit`。解除不恢复已撤订单。前一交易日的红灯不影响当日。 |
| 红灯卖出 | 持仓当日可卖时，基准线无卖出理由后再用低一档的盈利保护线只读判定保本、移动止盈与减半；硬止损和时间退出只看基准线。卖单记 `trigger_lines`（`BASE`/`OVERLAY`），覆盖单记 `sys_risk_event`。解除后：未触发的覆盖自动失效，已发出未成交的卖单不撤。 |
| 减半 | 订单保存 `trigger_target`，次日 09:40 起按 `0.6×trigger_target` 复核；减半成交后用基准线初始化移动止盈；复核撤单保留已启动的移动止盈，下一帧低于该线即整仓退出。 |
| AI 转弱双重确认 | 持仓级。T+0 锁仓日的 `WEAK` 记 `SKIP_WEAK_T0_LOCKED`，09:35 轮的 `WEAK` 记 `SKIP_WEAK_MORNING_SLOT`，均不计转弱、不卖；09:35 轮的 `UP` 也不清零。10:35 起会新增转弱日或生成卖单的 `WEAK` 需报价有效（成交时刻为当日且不晚于报告、可交易、账户未暂停，最近一次成功行情轮询距报告 ≤120 交易秒；轮询时刻由快照事件记入持仓 `quote_polled_at`，无新成交也刷新）且现价低于 VWAP（缺 VWAP 时低于昨收），否则记 `SKIP_WEAK_QUOTE_UNAVAILABLE`/`SKIP_WEAK_ABOVE_VWAP`/`SKIP_WEAK_ABOVE_PREV_CLOSE`，已有转弱日保留，同日后续轮次可补记。顺延到次日的首弱减半单开盘直接撤销（`OVERNIGHT_REVIEW_CANCELLED`，保留移动止盈）；跨日清仓与 `AI_RETREAT` 不变。价格站稳 VWAP 期间转弱计数推迟，由价格规则兜底。 |
| FAST_EXIT | 红灯期间或尾盘红灯轮次开出的持仓 `fast_exit=sys_risk_at_open=True`，此后每个盘前（日常重算和门限版本两分支）都按弱势档套线。 |
| 修订切换 | 环境改为 `v221-*` 后 worker 以待切换启动，下一交易日 09:00 盘前写 `strategy_revision` 事件，同一事务更新账户 body 与 config。切换前开仓的持仓继续按旧修订退出。 |

新事件 `sys_risk`、`strategy_revision` 经 `v22_replay.apply()` 分发，均持久化在账户事件流，回放得到同样结果。

## OCTOP v2.2.2（`v222-*` 修订）

`v222-*` 完整继承上述 `v221-*` 的全部规则，仅新增 `weak_policy`（`late_repair_slots`、`repair_requires_vwap_and_prev_close`），公式和参数见[现行策略 6.6](strategy-and-architecture.md)。`v22-freeze-20261127` 与 `v221-*` 历史回放保持不变。

| 变更 | 处理 |
| --- | --- |
| 尾盘修复消解弱日 | 持仓级。`14:05` 或 `14:30` 板块为非重复 `MAINTAIN`、`weak_days` 非空，且有效报价同时 `price ≥ VWAP`、`price ≥ prev_close` 时，清空 `weak_days` 并记 `WEAK_CLEARED_LATE_REPAIR`。转弱计数时点（10:35 起）、2 个弱日清仓和价格兜底均不变。 |
| 首弱减半只一次 | `reduced` 一旦成交即永久为真。已减半持仓修复清零后再次转弱，仅重新计 1 个弱日，第二个不同弱日才清仓，不重复减半。 |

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
