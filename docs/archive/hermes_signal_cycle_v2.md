> **历史归档，v2 / v2.1。** 以下是当时的参数、运行配置和指定三笔在途周期的一次性迁移记录。旧迁移工具已退役。现行模拟规则与运行入口见 [v2.2 模拟账户](../hermes-simulation-v2_2.md)。文中的条款编号见[当期开发约束](https://github.com/NAXI947/stock_rebuild/blob/eb4c13bf49c62e579319dd7bc18c312e76f14124/CLAUDE.md)。

# hermes_signal_cycle_v2 退出规则

2026-11-24 阶段零更新。自动交易周期仅执行 `hermes_signal_cycle_v2_1`；配置须显式指定
`MODEL_EVALUATION_RULE=v2.1`、`REGIME_MODE=DUAL`、`ETF_REPRESENTATIVENESS_MODE=V3_ENFORCE`、`HERMES_TRIGGER_MODE=octop`。
旧版周期快照用于历史查询，五轮研判统一由 OCTOP 触发。下文涉及旧模式或迁移工具的描述为历史记录。


2026-11-20 用户授权（`CLAUDE.md` 第 31 条）。v2 只改变退出，不改入场、OCTOP 提示词和报告格式；
已开的 v1 周期继续按冻结的 v1 规则运行（唯一例外见“在途 v1 周期迁移”）。

## 代码入口

| 位置 | 作用 |
|---|---|
| `modules/strategy_hermes/simulator.py` | `Rules` 的 v2 字段、`EXIT_TABLE`、`Rules.v2(regime_mode)`、`Rules.snapshot()` |
| `modules/strategy_hermes/signal_cycle.py` | `process_quote()`、`build_exit_plan()`、`evaluate_exit()`、`apply_report()` 的 v2 分支 |
| `modules/strategy_hermes/ledger.py` | 报价改走 `process_quote()`；`_exit_inputs()` 基类返回空（两个回退标注） |
| `modules/strategy_hermes/stage2/postgres.py` | `_exit_inputs()` 读取已入库的 107 指数与 ETF 统计；`_rules()` 按配置取新周期规则 |
| `modules/strategy_hermes/stage2/settings.py` | `MODEL_EVALUATION_RULE`、`REGIME_MODE` |
| `modules/strategy_hermes/stage2/market_regime.py` | 107 规范化、`stored_series()`、`classify()`、`recent()` |
| `modules/strategy_hermes/stage2/etf_statistics.py` | `atr20()`；统计保留高低价、24 只、25 个交易日 |
| `modules/strategy_hermes/stage2/macro_refresh.py` | 107 并入大盘全景采集：每个工作日 15:05 后每个指数一次 |

## 规则

买入成交的那条报价生成并冻结 `exit_plan`（之后只读）。此后每条有效报价先撮合已有订单，再按顺序判定，取第一条命中：

| 顺序 | 条件 | 动作与原因码 |
|---|---|---|
| P1 | 浮盈 ≤ −止损线 | 全清 `STOP_LOSS_HIT` |
| P2 | 已有成交的减仓，且 `breakeven_armed`，且价格 ≤ 成本 × 1.003 | 全清 `BREAKEVEN_PROTECT` |
| P3 | 采样峰值浮盈 ≥ 启动线，且自峰值回撤 ≥ 回撤线 | 全清 `TRAILING_TAKE_PROFIT` |
| P4 | 报价时刻 ≥ 14:05：持有交易日 ≥ 上限；或 ≥ 滞涨天数且浮盈 < 滞涨线 | 全清 `TIME_EXIT_MAX_DAYS` / `TIME_EXIT_STAGNANT` |
| P6 | 未减仓、无待成交订单，浮盈 ≥ 目标线 | 减半 `TARGET_PROFIT_REDUCE`，并武装保本 |

* 峰值浮盈 ≥ +1.5% 或目标止盈减半后 `breakeven_armed = True`，周期内不回退。
* 持有交易日从买入成交日起算（成交日为 0）。
* 触发全清时，未成交的减仓单先置 `SUPERSEDED`；可成交的减仓单先在同一报价成交，全清只针对剩余份额。
* 刚开仓、刚清仓的那条报价不判规则。新订单由之后的报价成交，T+1 规则不变。
* 触发的卖单由轮后补价成交；所在轮次失败时用该轮自己的补价预算（`CLAUDE.md` 第 33 条，`stage2/pending_quotes.py`）。
* `WAIT_EXIT` 之后不再判规则，报告也不再改订单。

报告（P5）：明确退潮全清 `AI_RETREAT`；`WEAK` 按交易日去重计数，首次减半 `AI_FIRST_WEAK_REDUCE`，
跨交易日第 2 次全清 `AI_WEAK_CROSS_DAY_2`；`HOLD`/`UP` 清零，`UNKNOWN` 或板块缺席不变。
`hermes_signal_cycle_v2_1`（`MODEL_EVALUATION_RULE=hermes_signal_cycle_v2_1`，规则字段 `hold_clears_weak_days=false`）只改这一点：`HOLD` 不再清零，只有非重复证据的 `UP` 清零；其余与 v2 相同。
`bear_early_weak_exit` 默认关闭；开启后弱势档、未武装、成交次日起、当日最近一条报价低于成本时首次 `WEAK` 直接全清
`BEAR_EARLY_WEAK_EXIT`。

### 三档参数

各线 = `clamp(倍数 × ATR20, 下限, 上限)`。

| | `BEAR_DEFENSE` | `RANGE_ROTATION` | `BULL_OFFENSE` |
|---|---|---|---|
| 止损线 | 0.9, 2.5%, 4.0% | 1.0, 3.0%, 5.0% | 1.1, 3.0%, 5.5% |
| 移动止盈启动线 | 0.40, 2.0%, 3.0% | 0.50, 2.5%, 3.5% | 0.60, 3.0%, 4.5% |
| 自峰值回撤线 | 0.35, 1.2%, 2.0% | 0.40, 1.5%, 2.5% | 0.50, 2.0%, 3.0% |
| 目标止盈线 | 0.70, 2.5%, 3.5% | 0.80, 3.0%, 4.5% | 1.00, 4.0%, 5.5% |
| 滞涨退出 | T+2 且 < +1.0% | T+3 且 < +1.0% | T+4 且 < +1.5% |
| 持有上限 | T+3 | T+5 | T+7 |

### 档位与 ATR20

* `T-1` 为买入成交日前一个交易日。`DUAL` 用沪深 300（`SH000300`）和中证 1000（`SH000852`），`SINGLE` 用上证指数。
* 强势：各指数收盘高于 MA20、MA20 高于 5 个交易日前，且量能比（近 5 日均额 / 近 20 日均额）≥ 1.10。
  弱势：各指数收盘低于 MA20，且任一 MA20 低于 5 个交易日前或量能比 ≤ 0.90。其余为震荡。
* 库里最新一根已收盘 K 线不是 `T-1`，或不足 25 根：回退震荡档并标注 `REGIME_FALLBACK_RANGE`。
* ATR20 = 成交日前 20 个交易日 `max(high−low, |high−pre_close|, |low−pre_close|) / pre_close` 的均值，只用该 ETF 的统计行。
  允许窗口截至 `T-3` 以内并记录 `atr_as_of`；否则 `atr20 = null`、标注 `ATR_UNAVAILABLE`，各线取下限。
* 以上数值写入周期 `body.exit_plan`，不进入 `rule_versions`（每个版本只有一份快照）。

## 配置

执行服务器自 2026-11-21 起为 `MODEL_EVALUATION_RULE=hermes_signal_cycle_v2`、`REGIME_MODE=DUAL`（`ETFv2.0`）。
这两项在生产 `.env` 里；自动化开关和代表性模式由发布时的 `--automation` 设置文件决定，见 `deploy/README.md`。
从研判到买卖的完整链路见 [Hermes 研判到买卖链路](hermes-研判到买卖链路-20261121.md)。

| 配置 | 取值 |
|---|---|
| `MODEL_EVALUATION_RULE` | `hermes_signal_cycle_v1`（未设置时的默认）、`hermes_signal_cycle_v2` 或 `hermes_signal_cycle_v2_1` |
| `REGIME_MODE` | `DUAL` 或 `SINGLE`；选择 v2 时必填。2026-11-20 已验证 107 支持沪深 300 与中证 1000，使用 `DUAL` |
| `APP_KAIPANLA_CAPTURES` 目录 | 增加一份 `107_*.json` 私有请求配置，不进 Git |

该开关只决定**新建**周期的规则。回退：改回 v1 并重启，已开的 v2 周期按自身冻结规则跑完，无需数据库操作。
修改 `Rules.v2()` 的任何数值都必须换新的版本名，否则报 `changed rules require a new version`。
v1 的规则快照不含 v2 字段，与升级前逐字节一致。

## 展示

| 位置 | 内容 |
|---|---|
| 大盘全景 · 大盘三档（`market_panorama.load_regime`、`web/app.js` 的 `renderMarketRegime`） | 近 5 个交易日收盘判定的档位折线图，每日附量能比和各指数相对 MA20 的位置。只读已入库的 107 日线；数据不足的交易日显示“数据不足”并画一条虚线，不画档位，也不与相邻日连线 |
| 工作台 · 退出计划 | 规则版本、大盘档位、ATR20、止损线、移动止盈、目标止盈、采样浮盈与峰值、余仓保本状态、持有日 / 上限、回退标注（`signal_cycle.view` 的 `exit_view`） |
| 工作台 · 自动节点 | 触发原因、触发价、成交价 |
| 回测工作台 · 自动模拟规则（`web/app.js` 的 `backtestRulesNotice`） | 筛选逻辑、交易逻辑两张流程图和三档各线取值表；数值取自 `/overview` 的 `new_cycle_rule`（之后新开周期的规则快照），开关为 v1 时只画报告触发的减仓与清仓；三段默认收起，点标题展开，展开状态在页面刷新数据后保留 |
| QQ 轮次简报（`stage2/notifications.py`） | 节点按原因码显示（如“止损清”“目标止盈减”）并带触发价；由报价触发的节点标“报价触发”，上一份报告之后才触发且已成交的也会列出一次 |

浮盈与峰值只取轮次采样报价，不用日线最高价。

## 影子回放

`tools/shadow_exit_v2.py` 只读数据库：把每个已成交买入的自动周期用同一份入场报告、同一条买入报价重建，
再把之后保存的报告和报价按账本顺序喂给 v2 引擎，输出记录结果与 v2 模拟结果的对比，不写任何账本行。

```bash
python -B -m tools.shadow_exit_v2 --env-file /absolute/.env --since 2026-11-13
docker exec -i stock-v4-backend python - < tools/shadow_exit_v2.py     # 镜像内没有 tools/，脚本从标准输入传入
```

* 默认按买入成交时刻已入库的 107 指数和 ETF 统计取档位与 ATR20，取不到就回退并计入 `fallback_flags`。
  `--inputs plans.json`（`{"512480.SH": {"market_regime": "BEAR_DEFENSE", "atr20": "0.0551"}}`）用给定值代替，
  用于回放采集上线之前的周期。
* 两边都按该 ETF 最新一条有效报价估值；`summary` 给出已成交退出的原因码计数、回退标注次数、
  成交价相对触发价的平均偏离、已清仓周期的平均持有交易日、收益率差的均值。
* 模拟周期重新走买入撮合，入场准入、资金规则与记录周期相同；记录周期里人工或准入造成的差异不会被复现。

## 在途 v1 周期迁移

2026-11-21 用户授权（`CLAUDE.md` 第 32 条）：执行服务器当时在途的 512800、512480、588100 三笔 v1 周期改按 v2 管理。
这是一次性例外，`tools/migrate_cycles_to_exit_v2.py` 只处理命令行点名、且周期编号在工具内 `AUTHORISED` 名单里的这三笔，
其他周期一律拒绝；不带 `--apply` 时只读。

```bash
python -B -m tools.migrate_cycles_to_exit_v2 --env-file /absolute/.env --etf 512800.SH --atr 512800.SH=0.018764@2026-11-12
docker exec -i stock-v4-backend python - --etf 512800.SH --atr ... [--apply] < tools/migrate_cycles_to_exit_v2.py
```

* 只接受 `OPEN`、规则为 v1、没有待成交订单的周期；已是 v2 的周期报告 `ALREADY_V2` 并跳过，可重复执行。
* 写入内容：`rule` 换成 v2 快照；`exit_plan` 按首笔买入成交价和成交日生成，标注 `MIGRATED_FROM_V1`；
  `peak_price`、`breakeven_armed`、`weak_trade_days`、`last_quote` 由买入之后已保存的报价和报告按引擎同样的口径算出；
  `migration` 保留迁移时刻和原 v1 快照。成交、订单、现金、持仓不变，工具不生成卖单。
* 档位用已入库的 107 日线、只读买入成交日之前的交易日（这批 K 线是买入之后才采集的）。ATR20 由 `--atr` 给出，
  不给则各线取下限并标注 `ATR_UNAVAILABLE`。
* 输出的 `next_session` 列出下一交易日的止损价、保本价、移动止盈价和 14:05 后是否到期，写入前先看这一段。
* 写入与账本入口用同一把运行空间锁，整批在一个事务里。

## 运行与测试

```bash
python -B -m unittest tests.test_signal_cycle_v2 tests.test_market_regime -q
python -B -m unittest discover -s tests -q   # 全量，需按 README 先起 PostgreSQL 和 Redis，不并行
```

`tests/test_signal_cycle_v2.py` 的用例名带开发文档的编号（T01–T27）；T15 的分档和 T26 的采集调度在
`tests/test_market_regime.py`。展示相关用例在 `tests/test_market_panorama.py`（`RegimeTest`）、
`tests/test_qq_visual_report.py` 和 `tests/test_stage2_postgres.py`（`test_v2_exit_raised_and_filled_between_rounds…`）。

## 未实现

* T12（用执行服务器 11/13–11/20 的真实报告与报价回放三个周期）未做成自动化用例：仓库里没有这批生产数据。
* `invalidation_condition` 未接入。

## 在途 v2 周期改按 v2.1

2026-11-21 用户授权（`CLAUDE.md` 第 34 条）：`HOLD` 不再清零转弱计数的规则记为 `hermes_signal_cycle_v2_1`，
执行服务器当时在途的 512800、512480、588100 三笔 v2 周期一并改按它管理。`tools/migrate_cycles_to_exit_v2_1.py`
只处理命令行点名、且周期编号在工具内 `AUTHORISED` 名单里的这三笔；不带 `--apply` 时只读。

```bash
python -B -m tools.migrate_cycles_to_exit_v2_1 --env-file /absolute/.env --etf 512800.SH
docker exec -i stock-v4-backend python - --etf 512800.SH [--apply] < tools/migrate_cycles_to_exit_v2_1.py
```

* 只接受 `OPEN`、规则为 v2 的周期；已是 v2.1 的报告 `ALREADY_V2_1` 并跳过，可重复执行。
* 写入内容：`rule` 换成 v2.1 快照（与原快照只差版本名和 `hold_clears_weak_days=false`，否则拒绝）；`rule_change`
  记时刻和原版本。`weak_trade_days` 保留已落库的原值：此前已被 `HOLD` 清零的天数不补回，也不回放历史报告，
  迁移之后才按新口径累计。成交、订单、现金、持仓和退出计划不变，工具不生成卖单。
* 输出的 `next_weak_report_exits` 为真时，下一份 `WEAK` 报告会触发 `AI_WEAK_CROSS_DAY_2` 全清，写入前先看这一项。
* 发布时把 `MODEL_EVALUATION_RULE` 改为 `v2.1`，新开的周期才按新规则冻结。

## 观测数据（只读，不参与决策）

* 建仓元数据：LIVE 买单成交时，周期里多存一项 `entry`，含 `entry_round_slot`、`entry_up_streak`（主板块到入场报告
  为止连续为 `UP` 的已保存报告数，最多回看 10 份）、`entry_market_breadth_ratio`（入场报告的上涨板块数 ÷ 涨、跌、
  平板块数之和）。入场大盘档位已冻结在 `exit_plan.market_regime`，不重复存；统计工具输出时从退出计划读出
  `entry_market_regime`（回退为震荡档时为空）。
  全部取自已保存的报告；取不到的保持为空。引擎、订单和退出计划都不读这一项。迁移来的周期没有这一项。
* 收盘后统计：`tools/exit_observation.py` 只读已保存的周期、报价、ETF 日线批次和 107 指数批次，不采集、不写入。

```bash
python -B -m tools.exit_observation --env-file /absolute/.env --since 2026-11-16
docker exec -i stock-v4-backend python - --since 2026-11-16 < tools/exit_observation.py
```

  输出四部分：`entries`（每笔建仓的规则版本、回退标记和建仓元数据，汇总 `atr_unavailable`、`regime_fallback_range`）；
  `late_round_gaps`（每笔持仓每个交易日：当日最后一条采样报价之后，收盘价是否越过止损、保本、移动止盈或目标止盈线，
  以及次日第一条采样报价相对收盘的缺口；汇总里 `crossed_lines` 按线计数，隔夜缺口均值只算三条清仓线）；`index_bars`（每个交易日的 107 指数日线是否在下一个交易日开盘前落库，
  分 DUAL 和 SINGLE）；`skill_effect`（按周：已研判的板块轮次数、非重复证据的 `UP` 板块轮次中 AI 给出 `etf_choices`
  的比例、`UNKNOWN` 占比，用于对比新版 `SKILL.md` 上线前后）。日线没有落库的交易日记为 `CLOSE_NOT_STORED`，不推算。
