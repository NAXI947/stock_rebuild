# QMT 实盘链路（共享内存）

现行实盘链路自 2026-12-05 起生效：执行服务器算出完整策略并发出指令和撤单，Windows 只接收和转发，QMT 只执行买卖与撤单。适用组件：`live_follow`、`pending_relay`、共享内存协议 v2、QMT 模型 `HSHM-2.0.4` / `HPOS-2.0.0`。项目级硬约束见 [AGENTS.md](../AGENTS.md#qmt-实盘桥接开发硬约束)。

## 1. 分工

| 位置 | 程序 | 职责 |
|---|---|---|
| 执行服务器 | v2.2 模拟账户（`stock-v4-worker`，只支持 `HERMES_EXECUTION_BACKEND=sim`） | 完整策略：准入、大盘档位、预算、止盈止损、减仓、清仓。只用于策略计算与胜率，不受实盘影响。 |
| 执行服务器 | `hermes-live-follow`（[live_follow.py](../qmt_bridge/live_follow.py)） | 从 Redis 读取模拟周期，按实盘资金换算份额，向 `pending/` 发指令、向 `control/` 发撤单，消费回执并在本地 SQLite 记录实盘份额。 |
| 执行服务器 | `hermes-live-follow-rebase`（[live_follow_rebase.py](../tools/live_follow_rebase.py) `serve`） | 「一键对账」应答：校验控制台请求，按收盘快照加本链路成交核对最新快照，确认后重建当日开盘基准。不改 `live_follow` 代码。 |
| 执行服务器 | `hermes-live-follow-shadow` 及镜像、重置基线（[镜像](../tools/live_follow_shadow_mirror.py)、[重置基线](../tools/live_follow_shadow_rebaseline.py)） | 旁路观测：运行与正式相同的 `qmt_bridge`，指令写入无人读取的影子队列，不产生实盘委托。见第 5 节「影子跟单」。 |
| 执行服务器 | `hermes-qmt-position-sync`（[sync_to_workspace.py](../qmt_bridge/sync_to_workspace.py)） | 把 Windows 上传的持仓快照写入工作台（`POST /api/v2/workspace/qmt-sync`），供「实盘记账」三方对账。转发前把 QMT 早盘（10:00 前）5 位成交时间补成 6 位 `HHMMSS`；启动后按最近 7 日 `snapshot/close/*.json` 幂等补同步遗漏成交（旧 `snapshot_at` 不覆盖最新持仓快照）。单笔格式非法的成交只计入 `deals_invalid`，不影响同一快照的其他成交。 |
| 本机 Windows | 控制台通道② + [pending_relay.py](../qmt_bridge/pending_relay.py) | 经 SFTP 拉取指令和撤单，只做收紧型本地检查后写入共享内存；从 QMT 日志读委托与成交，回传回执与心跳。 |
| 本机 Windows | 控制台通道①（[qmt_pos_sftp_sync.py](../tools/qmt_pos_sftp_sync.py)） | 持续上传实时快照 `snapshot/latest_snapshot.json`；15:00:30 后上传一次收盘快照 `snapshot/close/<日期>.json`。 |
| 大 QMT | `SHM_READER_MODEL`（[shm_reader_model.py](../qmt_bridge/shm_reader_model.py)） | 读共享内存，`passorder` 下单、`cancel` 撤单，不联网、不读写文件。 |
| 大 QMT | `QMT_POSITION_READONLY_MODEL`（[qmt_position_readonly_model.py](../qmt_bridge/qmt_position_readonly_model.py)） | 每 5 秒在日志打印资金、持仓、委托和成交（含 remark）。 |

控制台入口为 [sync_panel.py](../qmt_bridge/sync_panel.py)（仓库内用 `启动全自动交易控制台.cmd`，安装包为 `HermesQmtConsole.exe`）。

## 2. 规则

- **份额**：`k = 实盘策略本金 / 50,000`。实盘策略本金 = 上一交易日收盘快照的总资产 − 非本链路持仓市值。`实盘目标 = floor(模拟剩余份额 × k / 100) × 100`，k 在周期首次实盘买入时冻结。
- **只跟新开仓**：`live_start_at` 之前开仓的周期和非当日开仓的周期不补买。
- **止盈止损**：实盘不单独计算，按模拟账户的减仓、清仓跟随；门限在工作台「止盈止损门限」修改，作用于模拟账户。
- **只卖自有份额**：卖出量不超过本链路买入成交的剩余份额，也不超过可卖量。账户里的其他持仓不参与计算。
- **撤单由服务器发出**：买单报出 10 秒未全部成交、普通卖单 8 秒未成交、模拟账户撤销待买、控制台断开、14:57:00 清扫时撤单。买单终结后本周期不补买。`pending_relay` 从 `HERMES_POS` 帧提取柜台 `sysid` 附带到共享内存 `CANCEL` 指令，`HSHM-2.0.4` 优先用 `sysid` 直接调用 `cancel()`，绕开下单模型内 `get_trade_detail_data` 异步异常。模拟盘处于 `WAIT_EXIT`（如隔夜复核未通过/未撮合）时实盘等待（`SIM_WAIT_EXIT`），确认 `CLOSED` 后再出清仓卖单。清仓卖单（`CLOSE_ALL`）撤单重报前先等待撤单冻结份额在最新快照中解冻（`WAIT_UNFREEZE`），并按实时快照市值均价与模拟参考价取小、每次重报递减 `0.5%` 地板（最低 `0.90`）阶梯追单，最多 6 次；减仓卖单当日只报一次。
- **人工撤单锁定与外部平仓同步**：若委托在无服务器近期撤单（超过 45 秒或未发过 `CANCEL`）的情况下终结为 `CANCELLED`/`PARTIAL_CANCELLED`，`live_follow` 写入 `manual_lock`（`MANUAL_INTERVENTION`），当日暂停该标的自动跟单与重报；如随后在快照成交中检测到该标的外部手工卖出（`EXTERNAL_SELL_SYNC`），自动核销本链路持股 `owned` 并记录 `external_fill`，清零后自动解除锁定，也可通过控制台「一键对账」解除当日人工锁定。
- **新开仓的前提**：`trigger_boundary=full_auto`；最新心跳不超过 15 秒、链路为 `ACTIVE`、QMT 在线且未急停；60 秒内只有一台电脑在发心跳；快照不超过 30 秒、资产大于 0、账户尾号一致；开盘核对通过（与上一收盘快照相比总资产偏差不超过 5%、持仓份额一致）；服务器未放置 `control_local/KILL`。`EXIT_ONLY` 只出卖单。
- **保险丝**（不改变策略结果）：服务器单笔不超过本金 × 25.5%，当日买入合计不超过本金 × 90%、最多 10 笔；本机单笔不超过 min(总资产 × 26%, 30,000)；QMT 单笔不超过 min(本机值, `HARD_MAX_ORDER_CNY`)。实盘资金增长后要同步调高 QMT 模型里的 `HARD_MAX_ORDER_CNY`。

- **盘中系统性风险熔断（OCTOP v2.2.1）**：每轮 `run_pass()` 读 `<redis_prefix>snap:hermes:intraday_risk`（逻辑键 `snap:hermes:intraday_risk`，与 `snap:hermes:cycle_positions` 同前缀）。`RED` 且快照有效：暂停所有新实盘首仓买单（`attempt=0`），并对未终结、未发撤单的首仓实盘买单撤单（`INTRADAY_SYS_RISK`）。快照读不到、`trade_date` 不是当日或 `evaluated_at` 距今超过 `sys_risk_ttl_seconds=180` 秒：状态未知（fail-closed），暂停新买单与加仓单、不主动撤单，恢复后当日开出的周期仍可补买，跨日不补。`DATA_STALE_SILENT` 或 `NORMAL` 且快照有效：照常跟随。卖出、减仓、清仓、撤单与回执在任何状态下都不受影响。
- **v226 分批加仓跟随（`attempt=1`）**：`live_cycle` 新增 `add_done` 列（自动迁移），`_parse_view` 读取 `latest_buy_price` 与 `tranches`。当模拟账户完成同日第二批加仓（`view.initial > sim_initial` 且 `delta >= trade_unit`）、风控快照有效时，`_adds()` 发出 `action_type="OPEN_BUY"`、`attempt=1` 指令（豁免普通 `RED`，极端恐慌已由模拟账户拦截），**无需修改 Windows `pending_relay` 或 QMT `HSHM-2.0.4`**。回执终结时 `attempt >= 1` 更新 `add_done=1`（不影响 `buy_done`）。普通 `RED` 撤单仅作用于 `attempt=0` 首仓委托。
- **D3a 跟单数量安全与撤单在途重审（2026-12-31 开发验证完成，待非交易时段批准切流）**：
  - **首同步多批阻断**：`_parse_view` 提取 `tranche1_shares`、`tranche2_shares` 与 `has_multi_tranche`；周期首次同步时若模拟已含 2 批及以上，`_buys()` 写入 `skipped_cycle(reason='MULTI_TRANCHE_SYNC_BLOCKED')` 并不发买单，禁止合并追补双倍仓位。
  - **首仓在途/撤单在途挂起重审**：SQLite 新增 `add_intent` 持久表。`_adds()` 遇 `attempt=0` 首仓未终结或 `CANCEL_PENDING` 时，持久化 `state='WAIT_BASE_FINAL'`、发单 0 份、保持 `add_done=0`；待首仓收到终态回执后重审一次。若期间周期进入 `WAIT_EXIT`/`CLOSED` 或存在在途 SELL 父单，立即终结为 `CYCLE_EXITING`（`add_done=1`）。人工锁检查优先于底仓判断，`EXTERNAL_CANCEL` 不自动解锁。
  - **零底仓禁补与独立授权上限**：仅当策略首仓（终态 `attempt=0` BUY）实成 `base_filled > 0` 且 `owned > 0` 时允许补仓，否则终结为 `SKIP_NO_BASE_POSITION`（`add_done=1`，0 份）；补仓量上限取 `min(tranche2_auth, cycle_gap)`，其中 `tranche2_auth = max(0, lots(sim_add * k, unit) - add_committed)`，首仓部分成交或未成交缺口绝不结转至第二笔（仍受单笔上限、日笔数熔断与可用现金裁剪约束）。
- **D3b 买入授权价格上限透传与过期撤单（2026-12-31 开发验证完成，待非交易时段批准切流）**：
  - `v22_views.py` 在跟单目标视图中透出 `entry_cap_price`、`entry_valid_until` 与 `entry_auth`（含 `cap_price`、`valid_until`、`current_ask1_cny`）。
  - `qmt_bridge/live_follow.py` 校验授权窗口与盘口卖一：授权过期阻断记 `ENTRY_AUTH_EXPIRED`，卖一高于授权上限阻断记 `ASK_ABOVE_ENTRY_CAP`；放行时将限价严格收敛为 `entry_cap_price`，经 `pending_relay` 原样以精确 `px`（如 `"0.746"`）写入共享内存 `ORDER` 指令。
  - 在途未成交首仓买单若因策略侧授权失效/取代撤单，按 `CANCEL_REASON_SUPERSEDED` 触发撤单并等待终态回执，禁止重新追高补发。
- **永久跳过**：模拟周期 `sys_risk_at_open=true`（红灯期间开出）写入 SQLite `skipped_cycle(cycle_key, symbol, reason, created_at)`，`reason=SKIP_INTRADAY_SYS_RISK`，此后不买、红灯解除也不补；该周期没有 `live_cycle` 持有量，后续减仓/平仓信号自然忽略。在途买单被红灯撤销的周期已有 `live_cycle`，按原规则不再补买。状态变化、撤单和跳过写入 `ledger.log()`（`SYS_RISK`、`CANCEL`、`SKIP_CYCLE`）及订单链日志，`status/live_follow.json` 增加 `sys_risk` 字段，被拦截时 `blocked` 含 `BUY:INTRADAY_SYS_RISK` 或 `BUY:SYS_RISK_*`。
- **跳过周期的提示与对比**：`v225-*` 起全五轮红灯统一禁买，不再产生新的尾盘红灯跳过周期；对 `v224-*` 及以前遗留的 `sys_risk_at_open=true` 周期，工作台「实盘记账」继续标为「红灯未跟」，「研判对比」的 `RED_LATE_LIVE_SKIP` 保留历史折算并标为「尚未接入（v225 已停用尾盘双轨）」。数据来源和口径见下文「工作台跟单目标核对」第 5 条与[研判对比](candidate-validation.md#红灯期间入场的周期实盘未跟)。三者都只读，不改跟单规则，也不产生任何指令。
- **上线顺序**：该熔断随 `qmt_bridge/live_follow.py` 单独更新。先确认 worker 已在发布 `snap:hermes:intraday_risk`（否则按状态未知暂停全部新买），以 `dry_run` 运行至少 1 个交易日并留存 RED、状态未知、`DATA_STALE_SILENT`、永久跳过的记录，再经人工批准恢复 `full_auto`。

参数默认值在 `live_follow.py` 的 `DEFAULTS` 和 `pending_relay.py` 的 `DEFAULTS`，部署值见 [live_follow.example.json](../qmt_bridge/live_follow.example.json) 和 [pending_relay.example.json](../qmt_bridge/pending_relay.example.json)。

### 交收、撤单与补撤（HSHM-2.0.4）

**持仓与交收。** 模拟账户的两份 Redis 投影在同一 metadata 中携带交易日历 trading_days。跟单端缓存到 SQLite。每周期只报一次买单，部分成交共用同一交易日。开仓时冻结 live_cycle.sellable_from，采用模拟批次已明确的最晚可卖日，只有明确指向本交易日的批次允许当日卖出。日期缺失或早于实盘买入日按下一交易日处理。升级前的持仓首次需要卖出时从已成交买父单的交易日保守回填，找不到成交则等待。日历缺失或超出覆盖时按下一工作日回退，并受柜台可卖量限制。产品准入范围不变。

OPEN、WAIT_EXIT 要有非空批次、非负整数余额、总量大于零且不超过模拟初始买量。只有 CLOSED 且余额为零才进入清仓。异常周期记 DIRTY_SIM_VIEW，暂停该代码新委托。交收前记 WAIT_T1，交收后取需求、本链持有、账户可卖最小值。自动账户应避免同标的混持，外部卖出核销逻辑不变。

**撤单与回执。** 服务端把撤单原文先写入 cancel_outbox，写盘成功才登记 cancel_sent_at。启动及每轮按同一 ID 和原文补发，同名异文告警。目标 Redis 故障时不发新单，超时和收盘撤单继续。回执逐文件处理，核对父单日期、标的、方向、请求量与累计成交。非法消息和不支持的费用调整回滚并隔离。终态后更高版本只记 FINAL_STATE_CONFLICT 并归档。PC 仅在同日、同尾号、时效内且 ORDER、DEAL 均成功时用帧核对，判无单过期还要求帧晚于有效期。

**受控补撤。** 只有已收到服务端撤单的父单可补撤。初发和补齐柜台号为第 0 次。每隔至少 20 交易秒，PC 检查最近一次转发之后的健康委托帧。唯一匹配同一委托号且状态为 50 或 55 才向共享内存补发，最多两次。51、52 待撤和柜台终态不补。PC 持久化 cancel_attempt 和最近转发时间，45 秒人工撤单识别窗口从最近一次有效转发或模型撤单日志算起。模型按 sid、sysid、尝试号去重，成功发出信号只关闭本次及更早尝试，暂不可撤不永久封锁。模型单次内部重试窗口为 18 秒。柜台终态仍以委托和成交核对为准。

**告警与处置。** 正式服务日志和订单链搜索 CRITICAL。MISSING_CLOSE_1505 表示交易日 15:05 起首次检查缺当日归档，先核对只读模型、最后持仓帧与 SFTP。NO_CLOSE_SNAPSHOT 和 STALE_CLOSE_SNAPSHOT 在建立当日基准时提示无前收或引用旧日，不新增审批。REDUCE_ATTEMPTS_EXHAUSTED、EXIT_ATTEMPTS_EXHAUSTED 在仍有卖出差额且达到次数上限时按日、标的与目标仅报一次。PC 订单链 CANCEL_ATTEMPTS_EXHAUSTED 表示补撤耗尽仍缺终态。人工接管先按委托号核对柜台在途、冻结和逐笔成交，避免重复操作。

**本轮保留的边界。** DATA_STALE_SILENT 继续放行，即使底层 RED。暂缓平仓历史扩容、PC 全量风控重算、实盘板块敞口、共享内存重放、只读帧分页与截断检查、can_trade 展示和 target_shares 注释调整。单帧仍仅保留末 50 条委托及成交，查询成功时仍可能丢失较早数据。跨进程重启时须核实柜台状态。

### 工作台跟单目标核对

1. 执行机的 `hermes-qmt-position-sync` 读取最新 QMT 快照，在同一个 SQLite 只读事务中查询历史准入代码和仍持仓或有在途父单的周期。将 `follow_cycles[cycle_key] = {etf, k}` 随最新快照提交到 `POST /api/v2/workspace/qmt-sync`。系数来自跟单账本，不采信 PC 快照里的同名字段。历史收盘成交补传不附加当前周期系数。
2. 工作台把有效系数随快照存入 `qmt_live_snapshots.body`。读取时按周期 ID 和 ETF 同时匹配模拟账户。开仓周期按 `floor(模拟剩余份额 × 冻结系数 / 100) × 100` 计算目标。页面仅将系数显示为四位小数，计算使用原始十进制值。差额为跟单目标减 QMT 实持，正值表示实持偏少，负值表示实持偏多。
3. 同周期模拟已平仓且剩余为零时目标为零。等待退出、缺少匹配系数、同标的有多个候选周期或剩余份额无效时，目标及差额为空，显示「目标待核对」。不计入目标偏差。QMT 与实盘成交账本的差异仍优先显示。「仅看偏差」保留目标偏差、账本偏差及缺失成本记录。
4. 发布先更新 API 和网页，再更新主机 `qmt_bridge/sync_to_workspace.py` 并重启 `hermes-qmt-position-sync`，等下一帧核验。回退顺序相反，旧 API 会拒绝新增字段。无需数据库迁移，不调整跟单服务、Windows 控制台或 QMT 模型。
5. 红灯期间开出的模拟周期（`sys_risk_at_open=true`）没有跟单系数。模拟仍持有（开仓或等待退出）、QMT 与实盘成交账本都没有该标的时，状态为 `RED_LIGHT_SKIPPED`，显示「红灯未跟」，跟单目标一栏写「不跟（红灯期间入场）」，不计入目标偏差；账户里出现该标的份额时仍按账本偏差或「目标待核对」处理。判断只用模拟周期自带的标记。`hermes-qmt-position-sync` 另在同一次提交里带上 `skipped_cycles[cycle_key] = {etf, reason, skipped_at, capital}`：周期来自跟单账本的 `skipped_cycle`（最近 200 条），`capital` 是周期开仓日的开盘基准本金（`meta` 的 `basis:<日期>`，基准不可用时为空）。工作台把它随最新快照保存，只供「研判对比」页折算，不参与目标核对。旧 API 拒绝该字段时，同步服务改为不带该字段重发，保证持仓和成交照常入库，并在重启前不再发送。

### 实盘记账中的策略退出指标

工作台「实盘记账 → 策略持仓」和「仅看偏差」共用同一张表。ETF 代码下的「指标详情」打开本次读取的快照。页面停留期间自动重新读取 `/trades` 与 `/qmt-sync`：同步状态为在线或盘中延时时每 10 秒一次，休市或未同步时每 60 秒一次；打开录入、费率、核销或指标详情弹窗，或光标在输入框内时暂停，浏览器标签页在后台时暂停、切回即读取一次；后台读取失败时保留当前页面并按原间隔重试，自动刷新保留滚动位置、页签和成交筛选。刷新间隔和最近更新时间收在「运行信息」折叠（账户尾号等脱敏信息同处），「刷新」按钮仍可立即读取。展示只用已保存数据，不发起行情采集、交易或账本写入。

1. `GET /api/v2/workspace/qmt-sync` 在 `reconciliation[]` 中增加可空的 `exit_indicators`。`qmt_position_sync._strategy_open_targets` 复用上一节的唯一周期匹配。仅 QMT 实持为正、同周期有有效系数、模拟剩余为正且状态为 `OPEN` 或 `WAIT_EXIT` 时展示。等待退出仍保留基础线，目标份额沿用待核对。旧快照、周期冲突、缺成本或全部门限缺失时显示待核对。无实持时显示横线。
2. `v22_views._position_view` 从周期读取策略版本、档位、ATR20、峰值、成本与当前门限。止损、已启用的保本保护和移动止盈直接使用保存价。保本激活价和首次止盈价分别为策略单位成本乘以 `1 + arm` 和 `1 + target`。减仓在途、发生减仓、目标减仓有成交分别标示。已减仓的目标价只供参考。峰值涨幅达到 `high` 时展示的回撤宽度为 `drawdown × 0.75`，已保存的保护价仍以策略实际值为准。
3. 价格以元计，基础线展示六位小数。价差为线价减本周期策略采样价，幅度为价差除以采样价。QMT 现价由市值和份额换算，券商单位成本单列，均不参与基础线计算。持有交易日从买入日之后计至账户快照日。仅全部剩余批次的可卖日均晚于查询日时标记策略 T+1，并展示最早可卖日。QMT 可卖为零单独显示「暂无可卖」。
4. 距离提示仅在刷新时 QMT 在线、处于交易时段、策略行情可交易且当日采样未超时（默认 60 秒）、周期仍为 `OPEN` 时显示。保护线取止损与已启用保护价的最高值，09:35 前只看止损。距保护线不足 1% 为橙色，不足 0.5% 或触线为红色。09:35 起，未减仓且无减仓在途时，距首次止盈不足 0.5% 或达到目标为黄色。缺报价、休市、不可交易或过期时不显示临近提示。交易仍按策略侧的红灯叠加、转弱、时间豁免、交收和在途状态处理。
5. 在已支持 `follow_cycles` 的环境更新 API 和 Web 即可。旧网页会忽略新增字段，回退可先还原 Web 再还原 API。无需迁移数据库或更新跟单服务、Windows 控制台及大 QMT 模型。

## 3. 文件协议 `qmt_bridge_v2`

所有消息是 UTF-8 JSON 对象，根部带 `schema_version`、`environment`（`test`/`prod`）、`bridge_mode`（`dry_run`/`sim`/`live`，`test` 不能绑定 `live`）和 `account_alias`。时间一律带 `+08:00`；份额和序号为整数；价格、金额为十进制字符串。重复 JSON 键、未知作用域、文件名与正文不一致的消息进入 `quarantine/`。校验代码在 [protocol.py](../qmt_bridge/protocol.py)。

| 目录（SFTP 作用域根下） | 写入方 | 文件名 | 内容 |
|---|---|---|---|
| `pending/` | live_follow | `{client_order_id}.json` | 父单：`OPEN_BUY`（有效期不超过 30 秒且不晚于 14:55）、`REDUCE_TO`、`CLOSE_ALL`；含 `target_shares`、`limit_price`、`ref_price`、`max_buy_price`/`min_sell_price`、`expire_at`、`cycle_id`、`reason_code`。 |
| `control/` | live_follow | `{control_id}.json` | `CANCEL`，`client_order_id` 指向原父单。Windows 不自行撤单。 |
| `receipts/` | pending_relay | `{client_order_id}__r{revision}.json` | `ORDER_STATE` 回执：状态、累计成交份额和金额、均价、费用（`BROKER`/`ESTIMATED`）、逐笔成交。`revision` 递增，同一父单只有一个终态。 |
| `heartbeat/` | pending_relay | `hb_{sequence}.json` | 心跳：`request_link_state`（`ACTIVE`/`EXIT_ONLY`/`STOPPED`）、`qmt_connected`、`kill_switch_active`、`state_source`（电脑名）。序号接在服务器上已有最大序号之后，每 5 秒一次，保留最近 5 个。 |
| `snapshot/` | 控制台通道① | `latest_snapshot.json`、`close/<日期>.json` | 资金、持仓和状态，用于份额换算和开盘核对。 |

- 写入方先写同目录 `.tmp.` 开头的临时文件，fsync 后改名，读取方忽略临时文件。正式文件不可改写。
- live_follow 消费回执后把它移入 `receipts_archive/`；父单终结后把指令和撤单移入 `pending_archive/`、`control_archive/`。同名同内容按重放处理。
- pending_relay 在本地 SQLite 先记录收到的父单和待发回执，再写共享内存或上传；断线恢复后从 SQLite 续传。

## 4. 每日操作

1. 08:50 登录一创 QMT，在「模型交易」运行两个模型（实盘模式，日志出现 `HSHM INIT`、`HERMES_POS_INIT`）。
2. 打开「Hermes 交易链路控制台」：通道①自动开启，通道②启动时默认「已断开」。
3. 09:25 后核对通道②：QMT 下单模型在线、持仓帧正常、总资产与券商一致，再点「连接」。
4. 盘中可点「暂停新开」（只卖不买）或「断开」（服务器撤掉在途委托）。
5. 15:01 后控制台自动上传收盘快照。退出控制台前先「断开」，等在途为 0。
6. 交易日 QMT 与控制台须运行到收盘快照上传成功（本机出现 `%LOCALAPPDATA%\HermesQmtBridge\pos-sync\close_<日期>.done`，控制台只在 15:01–20:00 补传）。漏传后下一交易日若持仓有变，开盘核对会报 `POSITION_MISMATCH`，当天只停新买入，卖出与撤单照常。

### PC 控制台 1.0.1 的状态提示

顶部的「交易链路」反映连接和心跳，「交易权限」反映服务器当前允许的操作。两个提示和通道②的说明使用同一次状态读取。

- **连接正常 / 红灯 · 暂停买入**。A 类表示市场普跌，B 类表示上涨占比回落，AB 类表示同时满足两类条件。通道②显示服务器记录的亮灯时间。卖出和撤单仍受原有规则约束，保持连接即可。解除后由服务器自动复核其他条件。
- **手动暂停买入**。本机选择了「暂停新开」，与自动风控分开显示。要恢复自动新开须由操作人选择「连接」。
- **个别标的受限**。查看受限 ETF 和具体原因，如 T+1 或份额解冻。并存其他限制时优先显示整条链路的故障或全局限制。
- **等待心跳 / 等待服务器 / 同步中**。本机或服务器状态超过 20 秒未更新、时间异常或连接状态尚未确认时，页面不沿用旧的放行结果。该时间仅用于显示，不调整交易权限。出现红色链路异常时按提示检查网络、QMT 模型和持仓帧。

### 人工对账（开盘核对未通过时）

控制台通道②点「一键对账」。QMT 与持仓同步须在线（最新快照 60 秒内）。

1. 控制台经受限 SFTP 账号上传 `rebase_req/req-<id>.json`（只含作用域、模式和时间），服务器 `hermes-live-follow-rebase`（[live_follow_rebase.py](../tools/live_follow_rebase.py) `serve`）答复 `rebase_result/res-<id>.json`，窗口显示逐只对账表。
2. 对账按「参照收盘快照 + 其后本链路成交 = 期望」逐只核对最新快照，本金按最新快照扣除非本链路市值。
3. 「对账通过」时点「确认无误，恢复买入」。服务器写入前重新核对一次。
4. 「有差异」（人工买卖）、「份额短缺」（账户持股少于本链路持有）或「没有收盘快照」时显示「强制恢复买入」，列出差异并二次确认。强制只把当日开盘核对改为通过、本金按最新快照计算，**账本中本链路持股不改**；卖出仍受账户可卖数约束，短缺部分卖不出时保留剩余。当日控制台持续提示需核查的短缺标的。
5. 有在途委托时自动每 5 秒重试，最多等 60 秒。快照过期或 QMT 离线、账户尾号不符时不能对账也不能强制（服务器此时本就停止下单）。请求作用域不符、超过 120 秒或非当日被拒绝；成功写入后 10 秒内重复提交被拒绝。
6. 写入前在 `/var/lib/hermes-signal-bridge/` 做 SQLite 在线备份，记 `DAY_BASIS_MANUAL_REBASE`（强制为 `DAY_BASIS_MANUAL_FORCE`，`via=console`）；本机记 `logs\rebase_<日期>.log`，强制结果另存 `relay\rebase_state.json` 供当日提示。现役 `hermes-live-follow` 无需重启，下一秒生效。

控制台不可用时，可在装有服务器 root 免密的电脑上运行同一逻辑：

```powershell
pwsh -File tools\live_follow_rebase.ps1                         # 只读
pwsh -File tools\live_follow_rebase.ps1 -Apply -Note "原因"     # 重建今日基准
pwsh -File tools\live_follow_rebase.ps1 -Apply -Force -Note "原因"  # 强制恢复（差异/短缺/无收盘快照）
```

## 5. 部署

服务器：

```bash
cd /opt/stock-v4-source && git pull --ff-only
install -o root -g hermes_bridge -m 0640 qmt_bridge/{__init__,protocol,live_follow}.py /opt/hermes-signal-bridge/qmt_bridge/
install -d -o hermes_bridge -g sftp_qmt_auto -m 2770 /srv/hermes-qmt-bridge/prod/live/auto/snapshot/close
cp deploy/hermes-live-follow.service /etc/systemd/system/ && systemctl daemon-reload
# /opt/hermes-signal-bridge/live_follow.json 按 qmt_bridge/live_follow.example.json 填写，trigger_boundary 先设为 dry_run
systemctl restart hermes-live-follow
# 一键对账应答（独立服务，不动 live_follow）
install -d -o root -g hermes_bridge -m 0750 /opt/hermes-live-follow-rebase
install -o root -g hermes_bridge -m 0640 tools/live_follow_rebase.py /opt/hermes-live-follow-rebase/
install -d -o hermes_bridge -g sftp_qmt_auto -m 2770 /srv/hermes-qmt-bridge/prod/live/auto/rebase_req
install -d -o hermes_bridge -g sftp_qmt_auto -m 2750 /srv/hermes-qmt-bridge/prod/live/auto/rebase_result
cp deploy/hermes-live-follow-rebase.service /etc/systemd/system/ && systemctl daemon-reload
systemctl enable --now hermes-live-follow-rebase
```

SFTP 账号 `sftp_qmt_auto` 只能访问本作用域目录（`internal-sftp`、仅公钥、禁 Shell 与转发）。Windows 固定并校验服务器主机公钥。

本机：仓库里运行 `启动全自动交易控制台.cmd`，或安装打包后的控制台。`%LOCALAPPDATA%\HermesQmtBridge\relay\config.json` 按 `pending_relay.example.json` 填写；QMT 两个模型从仓库文件粘贴。

### 2.0.4 升级核对

1. 停止新增委托，确认原委托已终结、待退出持仓有归宿，分别备份服务端和 PC 的 SQLite。先发布带交易日历的 worker，再更新跟单服务、控制台及 QMT 下单模型。启动自动增补 live_cycle.sellable_from、cancel_outbox 和 PC control.cancel_attempt。现有订单和持仓保留。
2. 将包内 qmt_models/SHM_READER_MODEL.py 导入已有 SHM_READER_MODEL_ACTION，避免重复启动另一份下单模型。核对 HSHM INIT 的 ver=HSHM-2.0.4、账户尾号与 relay 和持仓模型一致、空跑标志符合当前验收阶段。只更新 EXE 不会更新 QMT 内置脚本。
3. 用隔离通道核对 ContextInfo、首撤、补撤、终态和未结数。2026-12-11 13:00 的 2.0.2 日志只记录 ERROR_AttributeError，失效的初始化上下文可复现同类异常。2.0.4 保留实时回调上下文并在异常日志记录行号及脱敏摘要。正式放行前需要新版本实装证据。
4. 回退前清点未发 cancel_outbox、在途及未完成退出，留存最新账本。旧版无法消费待发撤单，须先处理完再按第 6 节配套回退。不得以旧备份覆盖升级后产生的成交。

### 影子跟单

影子跟单用来在不下单的情况下观察跟单程序对当天真实输入的反应。它与正式服务读同一份 Redis 策略目标，运行相同的 `qmt_bridge` 代码，配置为 `full_auto`，但队列根目录是无人读取的 `/srv/hermes-qmt-bridge/prod/live/shadow-mirror`，写出的指令和撤单到不了 Windows。

| 单元 | 作用 |
|---|---|
| `hermes-live-follow-shadow` | 影子跟单本体。用户 `hermes_shadow`，配置 `/etc/hermes-live-follow-shadow/live_follow.json`，账本 `/var/lib/hermes-live-follow-shadow/live_follow.sqlite`，订单链日志 `/var/log/hermes-live-follow-shadow`。 |
| `hermes-live-follow-shadow-mirror` | 每秒把正式队列的心跳、实时快照和收盘快照（`snapshot/close/*.json`）单向复制到影子队列，影子因此与正式使用同一份开盘核对和本金基准。正式回执只在影子已经发出同一父单、且尚未消费该回执时才投递。 |
| `hermes-live-follow-shadow-rebaseline`（定时器，工作日 08:50） | 停止影子和镜像，用 SQLite 在线备份把正式账本复制为影子账本，把前一日的影子账本和队列归档到 `days/`、`_days/`，再启动两个服务并检查表结构和启动日志。 |

- **隔离**：三个单元都在 systemd 沙箱里运行。影子本体访问不到正式队列 `prod/live/auto`、正式账本目录和正式程序目录；镜像对正式队列只读；重置基线对正式账本只读。
- **版本**：影子的 `qmt_bridge` 随正式服务一起更新，两边保持同一版本。
- **部署**：

```bash
cd /opt/stock-v4-source && git pull --ff-only
install -o root -g hermes_shadow -m 0640 qmt_bridge/{__init__,chain_log,protocol,shm_protocol,live_follow}.py /opt/hermes-live-follow-shadow/qmt_bridge/
install -o root -g root -m 0644 tools/live_follow_shadow_mirror.py /opt/hermes-live-follow-shadow/mirror.py
install -o root -g root -m 0644 tools/live_follow_shadow_rebaseline.py /opt/hermes-live-follow-shadow/rebaseline.py
install -o root -g root -m 0644 deploy/hermes-live-follow-shadow.service deploy/hermes-live-follow-shadow-rebaseline.service deploy/hermes-live-follow-shadow-rebaseline.timer /etc/systemd/system/
install -o root -g root -m 0640 deploy/hermes-live-follow-shadow-mirror.service /etc/systemd/system/
systemctl daemon-reload && systemctl restart hermes-live-follow-shadow-mirror hermes-live-follow-shadow
```

首次搭建还要准备用户 `hermes_shadow`、`/opt/hermes-live-follow-shadow/.venv`、上表中的账本和日志目录，并按 [live_follow_shadow.example.json](../qmt_bridge/live_follow_shadow.example.json) 填写配置。镜像单元里的 `--gid 985` 是执行服务器上 `hermes_shadow` 的组号，换机时按实际组号修改。

### 打包与换电脑

- **打包**（开发机）：`powershell -ExecutionPolicy Bypass -File deploy\windows\build_package.ps1 -Python <装有 PyInstaller 的 venv>\Scripts\python.exe`，输出 `HermesQmtBridge-<版本>-<提交>.zip`，内含 `app\HermesQmtConsole.exe`（自带 Python、tkinter、paramiko、pywin32）、`qmt_models\` 两个模型、`install.cmd`、`export_state.ps1`、`uninstall.ps1`、[安装说明](../deploy/windows/README-安装说明.md)和 `SHA256SUMS`。包内不含私钥、账号密码和本地账本。
- **旧电脑**：「断开」→ 在途为 0 →「退出控制台」；需要保留本地账本时运行 `export_state.ps1`。私钥 `%LOCALAPPDATA%\HermesQmtBridge\hermes-auto\sftp_ed25519` 用 U 盘单独拷贝。
- **新电脑**：安装并登录 QMT → 解压安装包 → 双击 `install.cmd`（可加 `-ImportState <状态包>`）→ 环境自检 → QMT 粘贴运行两个模型 → 打开控制台 →「连接」。
- 同一时间只允许一台电脑连接。服务器 60 秒内看到两台电脑的心跳就停止新开仓（`LINK:MULTIPLE_PCS`）。

## 6. 回退

控制台「断开」→ 服务器把 `trigger_boundary` 改为 `dry_run` 并重启 `hermes-live-follow` → QMT 停止下单模型。持仓同步继续运行，直到在途委托全部终结。

## 7. 测试

- 本机（Windows，含共享内存与 QMT 模型）：`python -B -m unittest tests.test_live_follow tests.test_pending_relay tests.test_shm_reader_model tests.test_shm_roundtrip`
- 调测服务器：`python -B -m unittest discover -s tests`（QMT 模型用例在 Linux 跳过）
- 影子镜像：`python -B -m unittest tests.test_live_follow_shadow`