# ETF 穿透个股与 T+1 选股验证

**开发评审稿 v1.2　｜　2026-12-22　｜　待审核，尚未实施**

原稿为 `stockv1.md`。本稿基于执行服当晚运行版本和生产库只读核对结果。正文中的“实测”指已获得的证据，“拟定”指待评审的开发规则。所有时间按北京时间，T 指报告交易日，T−1、T+1 均按交易日历。

## 一、先审这几项

**建议立项，先验证选股。** 用同一份已发布报告比较纯穿透首选、融合首选和母 ETF。先看 AI 选中 ETF 后，其跟踪指数的成分股次日有多少可观察的交易机会，再看相对母 ETF 的超额，以及加入上一交易日 RIGHT 后哪些换股改善了结果。ETF 被拦是其中一个重点分组。

**本轮修订。** 同一份数据由 worker 统一采集、保存并广播。研究模块只读共享数据，工作台通过现有 WebSocket 接收更新通知。首版使用现有 HTTP 批量接口，避免给研究模块另配行情客户端。优先审核第三节的触发规则、第六节的共享数据契约和第七节的比较口径。

| 事项 | 本版决定或建议 | 对结果的影响 |
| --- | --- | --- |
| 范围 | AI 明选即登记，按本轮配对区分就绪与未就绪。主榜沿用策略可开仓范围 | 首版逐信号研究，不建资金账户、不触达实盘。统计要看到明选到可买的各步流失 |
| 选股范围 | 按 AI 所选母 ETF 跟踪指数的前 15 大正权重成分选股，不强制与原板块取交集 | 记录是否属于原研判板块，可单独筛选板块内外效果 |
| 信号时点 | 报告提交后从冻结输入还原风控前候选。记录第一次读到已提交报告的时间 | 研判用原始快照，可买性须另取选股完成后的盘口 |
| 对照 | 保留所有合格配对，包括后来被拦和模拟成交的配对。母 ETF 同时采样 | 可分别看“被拦时是否走强”和“相对同一母 ETF 是否有增益” |
| 评分 | 拟保留 70/30 双轨，RIGHT 只增强，缺失中性。结构先展示，三日触达从因子中移除 | 隔离 LEFT/RIGHT 的实际贡献，避免未来信息进入排序 |
| 主要结果 | 拟用次日收盘扣费正收益率、相对母 ETF 收盘净超额、融合减纯穿透的配对差。开盘、两档早盘和高低点为辅助指标 | 只展示观察收益和可买证据，日内最高价只用于触达统计 |
| 上线条件 | 存量投影可先行。可买性验证依赖共享状态和选股后盘口，缺项由采集层统一补齐 | 研究模块对供应商直接请求数为零。QQ 观察推送默认关闭 |

**评审优先级。** 先确定股票范围、取价时点和统计分母，再审第五、六节的参数。所有新阈值均为研究初值，尚无本策略样本外收益结论。修改参数新建策略版本，保留旧样本。

## 二、执行服核对结果

### 2.1 核对基线

执行服务器 `36.134.112.19`，2026-12-22 晚间。核对运行中的容器、服务状态、部署代码和已存数据，另做了四次盘后 HTTP 行情查询及一次供应商 WebSocket 握手测试。调测服不作为现状依据。

| 对象 | 实测 |
| --- | --- |
| 服务 | `stock-v4-backend`、`stock-v4-worker`、`stock-v4-web` 均为 healthy，镜像标注提交 `57d2b8cc2ef0815e6abac112f064c25466712766`，12 月 18 日启动。后端与 worker 镜像摘要前缀 `a90077740f98`，Web 为 `051105b89750` |
| 版本依据 | 本地 HEAD 同提交。执行服 `/opt/stock-v4-source` 为 `314b492`，`/opt/stock-qq-1218` 为 `57d2b8c`。统一换行后核对候选投影、个股采集、穿透、账户、白名单和独立跟随程序 6 个文件的 SHA-256，均一致 |
| 数据 | PostgreSQL `stock_v4_prod.stock_v4_stage2`，迁移 `0030`。业务表限制 `ns='stock-v4:prod:baseline'`，排除人工演练。共享供应商表按数据集、日期、批次和时点筛选 |
| 策略 | 实盘策略 v1.2，模拟账户 `hermes_signal_cycle_v2_2`，账户修订 `v224-20261217`，门限版 1。模式 `DUAL / V3_ENFORCE / octop`，个股研究和方向保留已开启 |
| 边界 | worker 使用默认 `sim`，独立 `hermes-live-follow` 运行配置为 `full_auto`，持仓同步与影子跟随独立运行。个股侧不读写下单目录、实盘开关、共享内存或跟随队列 |

### 2.2 对原稿七项前置问题的答复

下文 `H/` 指 [modules/strategy_hermes](../../modules/strategy_hermes/)，`S/` 指 [其中的 stage2](../../modules/strategy_hermes/stage2/)。

| 项目 | 核对结果 | 开发处理 |
| --- | --- | --- |
| 1. 研报 | `native_round_jobs` 的 `PUBLISHED` 行联 `events(kind='report')`。包含日、轮次、板块、阶段、明选和顺位。顺位有原始值、降级和最终队列 | 见第三节。无统一数值置信度要求，缺失留空。摘要推荐列表会混入其他阶段 |
| 2. 拦截 | 冻结资格、发布复核、模拟订单、账户审计、实盘跳过分散存储。没有统一的 `etf_block_reason` 列 | 见第四节。以证据分层，允许待定、多原因与无法绑定 |
| 3. 白名单 | [read_overview](../../modules/strategy_hermes/etf_mapping_overview.py) 的 `tables.whitelist[tier=ENTRY_READY]` 有 **544** 只。15:25:30 的 QMT 快照 `allowed_etfs` 有 **16** 只 | 前者给预热规模，历史按每份报告的冻结配对。后者用于持仓分类与对账 |
| 4. 权重 | 544 只对应 184 个指数，均有完整权重。542 只至少 15 个正权重成分，2 只仅 9 个。权重日 11-30 有 446 只、10-30 有 98 只 | 这是跟踪指数权重，区别于基金披露持仓。按版本读取，记录权重日、可用日与陈旧天数，保留不足 15 的原因 |
| 5. LEFT/RIGHT | `left_right_assessments` 按 `(ns,trade_date,code,family)` 唯一，`setup_score` 分行存储。2026-12-21 每侧 5,575 条，LEFT 可用 5,443，RIGHT 可用 5,542，最晚发布于 12-22 06:03:46 | 缓存 T−1 的可见版本。结构、混沌和三日触达各有不同语义，见第五节 |
| 6. 行情与广播 | 执行服已有轮次全 A、连续 ETF 报价、部分 ETF 盘口、Outbox、Redis Stream 与工作台 WebSocket。供应商四项 HTTP 查询已通 | 选股读取冻结批次。选定后复用共享报价和盘口，采集层仅补同一时间窗的缺项。详见第六节 |
| 7. 日历、结果 | SSE、SZSE 日历均到 2027-12-31。[Calendar.next](../../modules/strategy_hermes/simulator.py) 可读冻结交易日。个股日线在 `supplier_daily_bars`，ETF 日线在 `supplier_market_batches` | `execution_calendar()` 用于在锁内扩展账本日历。新增模块用只读日历。现有大盘分钟统计不能提供逐股与逐 ETF 分钟序列 |

**白名单明细。** 以 `maintained-aceb4cb3ecae9538b6a799301226111e`（14:16:12 可用）调用已部署的只读总览，目录 1,639 → 产品准入 1,334 → 有可用权重 1,327 → 静态穿透达标 1,079 → 动态可开仓 544。有效配对沿用既有策略，包括已知暴露至少 15%、大板块归属、前 5 个交易日至少 3 日有效且日均成交额至少 500 万元等。只有达到本轮对应板块的条件才进入主样本。

- 7 只准入但无可用权重的 ETF 为 `159066.SZ、159078.SZ、511360.SH、515440.SH、561730.SH、561890.SH、563330.SH`，当前均在 544 只之外。交现有资料维护流程核对，研究模块不补写正式映射。
- `159707.SZ` 和 `159768.SZ` 各有 9 个正权重成分。`517900.SH` 对应指数前 15 大含 5 个港股代码。全池前 15 大去重后 753 只，其中沪市 424、深市 324、港股 5。748 只沪深样本的 RIGHT 全部可用，LEFT 可用 741 只。12 月 15 至 21 日均有 5 条成交额，581 只达到拟定的 2 亿元门槛。以上是预热规模，尚未应用板块、ST、盘口等过滤。
- 10:00 主维护与 14:15 复核可产生新映射。本例最新版本晚于 14:05 轮。早晨的缓存仅用于加速，盘中按报告版本补差。

### 2.3 十个交易日的真实样本

2026-12-09 至 12-22，按每个交易日五轮核对。读取每份已发布报告的冻结上下文，独立提取明选配对，同盘后 `candidate_scores.engine='AI'` 对照。这里检查的是信号和输入覆盖，尚未产生个股模拟成交或收益。

| 检查 | 实测 | 设计含义 |
| --- | --- | --- |
| 上游轮次 | 50 个计划位，45 份已发布，3 行 FAILED，2 个计划位没有对应 `native_round_jobs` 行 | 仅已发布报告产生样本。缺轮只计覆盖，不在本模块重调研判或补造信号 |
| 冻结身份 | 45 份报告映射版本、快照 ID、`eligible-entries-v1` 契约均匹配，45 份明选投影均与 AI 盘后结果一致，40 份含非空个股行情 | 无选股、无行情、无报告分开统计 |
| 入样 | NEW / STRENGTHEN 下有 128 个明选配对，其中 127 个 READY，均通过冻结配对与产品准入。另 1 个为 12-10 14:05 的 `512690.SH`，状态 PENDING | 127 个配对来自 32 轮、45 只 ETF。按报告和 ETF 去重后 121 个，按交易日和 ETF 去重后 78 个 |
| 成分 | 127 组中 126 组明确标为完整权重。按当时已知权重检查前 15，共 1,905 个出现位置，其中 1,840 个有冻结报价、1,483 个属于研判板块 | 仅 51 组前 15 大全部属于该板块。另 76 组有板块外成分，最少仅 2 个匹配。完整性不足者只进入覆盖审计 |
| 归因 | 121 个报告与 ETF 组合中 6 个对应多个板块。115 个单板块组合里，12 个匹配模拟买入成交，4 个订单取消，90 个有直接开仓跳过码，9 个用报告 ID 直连未找到终局 | 这 9 个保留为待核或未知，继续查后续事件。仅有标的和时间接近时不强行关联 |

**核算口径。** 10 日横跨策略修订，历史只做契约与覆盖验证。按发生时的策略版本分层，禁止将本次 544 只回套历史。来源入口见 [研判对比](../candidate-validation.md)、[候选投影](../../modules/strategy_hermes/stage2/candidate_outcomes.py) 和 [现行架构](../strategy-and-architecture.md)。

## 三、信号从哪里来，何时才可取价

### 3.1 两条路径

```text
OCTOP 冻结报告与 ETF 选择
 ├─ 现有路径    发布复核 → v2.2 模拟账户 → 独立 live_follow → QMT
 └─ 新增只读路径  已提交报告 → 还原 AI 选择 → 母 ETF 成分 → 双榜
                                             ↓
                              消费共享盘口 → 次日回填 → 配对统计
     ETF 账户、跟随结果 ── 只读补充原因 ────────────────────┘
```

[worker.publish_round](../../modules/strategy_hermes/stage2/worker.py) 和 [v22_worker.published](../../modules/strategy_hermes/stage2/v22_worker.py) 已把研判发布与模拟处理连接在一起。采取**逻辑上选风控前信号，物理上读提交后事实**的方式。无需插入同步回调，模拟处理先后不影响新模块入选。原有 [stock_watchlist](../../modules/strategy_hermes/stage2/notifications.py) 依赖模型明确给出的核心股和证据，可做重合标签，覆盖范围小于指数成分池。

### 3.2 拟定的抽取契约

1. 限定环境与命名空间。以 `native_round_jobs j` 的 `state='PUBLISHED'`、`context.request.buy_priority_contract='eligible-entries-v1'` 为入口，按 `e.ns=j.ns AND e.kind='report' AND e.id=j.report_id` 联 `events e`。保存 `j.run_id/report_id/trade_date/slot/updated_at`。失败、未到、缺轮、未知契约分别记账。恢复轮通过已发布报告身份去重，不直接消费原始尝试。
2. 校验 `e.payload.input_meta.mapping_version = j.context.mapping.version`、`input_meta.octop.market_snapshot_id = context.request.market_snapshot_id`、`input_meta.octop.input_cutoff = context.cutoff` 及日期、轮次一致。冲突隔离，不从最新映射补历史。
3. 取 `e.payload.sectors[sid].phase ∈ {NEW, STRENGTHEN}` 且在 `input_meta.octop.etf_choices[sid]` 中显式出现的每只 ETF。在 `context.analysis.sectors[]` 取 `sector_id/sector_name/etf_options.products[]`。保留原始顺位、有效顺位、降级原因、是否入队及重复证据。持仓跟踪、仅备选、未明选、其他阶段分列计数，不作新信号。缺顺位不删除明选。
4. 所有明选先登记，再按当时的产品准入、冻结 `context.request.etf_pair_facts[sid][etf].entry_allowed=true`、该选项 `execution_eligibility=READY` 划分主样本。重复证据标为 `REUSED`，不重复开新观察。PENDING、BLOCKED 或缺少配对事实的单列“明选未就绪”，有可靠输入时可展示参考榜，不能混入正式效果统计。发布时的再次复核和其后账户限制均不得剔除主样本。
5. 不依赖 `recommended_etfs`、最终 `payload.candidates`、`queued`、实盘回执或收盘后的 `candidate_scores` 决定触发。后者按 `(ns,report_id,engine='AI',sector_id,etf)` 核对；排除 `RULE` 影子结果。12-22 四轮 AI 投影在 15:13:24 至 15:13:40 才生成。

### 3.3 时钟与实测示例

| 12-22 银行板块 `kaipanla:801027`，报告 `octop-463f44d74552db2bf891510221ef` | 北京时间或观测值 |
| --- | --- |
| 计划、个股与 ETF 源时间 | 14:30 轮，招商银行 14:30:08，母 ETF 14:29:58 |
| 事实与截点 | `data_as_of` 14:30:09，`context.cutoff` 14:30:19.607631 |
| 报告与发布 | `events.at` 14:33:15.062594，准入检查 14:34:19.963678，任务行更新 14:34:25.436863 |
| 当轮结果 | STRENGTHEN，明选 `512800.SH`，配对 READY，顺位 1。跟踪指数 `399986.SZ`，权重日 10-30，前三为 `600036.SH、601166.SH、601398.SH` |
| ETF 账户 | `SKIP_NON_BULLISH_DAILY_IN_RANGE`。进入个股观察，归因记“震荡档日线未过” |

`events.at` 在库中为文本，按带时区时间解析。任务更新时间也不充当实际提交时刻。新增只读消费者首次读到已提交输入时以数据库时钟记 `first_seen_at`，锁定双榜时记 `ranked_at`，再记补价请求、盘口源时刻及接收时刻。样例没有历史消费者首见时间和选定后个股盘口，按 `REPLAY_SIGNAL_ONLY` 查验，禁止回填成当时买入。

**银行 ETF 的个股样例。** 母 ETF 冻结报价 0.894、昨收 0.886，涨幅约 0.903%。前 15 大均有双侧评分，均达到拟定的五日成交额门槛。下表按指数权重列出前三只，供核对输入。

| 代码 | 冻结报价 / 前收（元） | 日涨幅 | 相对母 ETF（百分点） | 五日均额（亿元） | T−1 RIGHT |
| --- | ---: | ---: | ---: | ---: | ---: |
| `600036.SH` | 42.66 / 42.52 | 0.329% | −0.574 | 31.66 | 73.9713 |
| `601166.SH` | 19.59 / 19.33 | 1.345% | +0.442 | 12.84 | 67.1428 |
| `601398.SH` | 8.67 / 8.62 | 0.580% | −0.323 | 29.27 | 52.8893 |

**触发与恢复。** 五轮按 09:35、10:35、13:05、14:05、14:30 计划运行。worker 在现有 Redis Stream 上用独立游标读取 `topic=report` 通知，以 `revision` 定位报告，按第 3.2 节从数据库取已提交事实。报告通知只负责唤醒。任务登记和游标推进同事务完成，崩溃后可重复消费。严禁由前端在线状态或浏览器消息触发选股。

- 正常运行时按通知唤醒，启动、断线、游标超出保留窗口、轮次收尾和盘后均按业务日与报告 ID 查漏。Redis 不可用时仅在轮次窗口内每 5 秒轻查数据库，恢复后自动退出轮询。按 ID 取冻结内容，同份报告只解析一次。
- 首次受理时固化 `first_seen_at`，重试不得重置。拟在首见后 30 秒内完成锁榜和入场观察，任务行更新时间至首见最多 60 秒、首见不晚于计划后 10 分钟。超时记 `LATE`，只补事实。用同一轮全部母 ETF 的统一锁榜批次、同一截止时间，防止顺次处理引入价格偏差。
- **实测时间差。** 10 日的 45 份报告，从 `report_summaries.body.data_as_of` 到对应 `outbox(target=redis).delivered_at`，最短 2 分 29.70 秒，中位 5 分 04.53 秒，最长 9 分 00.70 秒。45 份都超过 120 秒。这里用投递回执近似衡量时间差，实际首见仍由消费者记录。报告时点适合复算选股，入场需要锁榜后的独立观测。

## 四、ETF 拦截如何归因

### 4.1 分开保存四层事实

| 层次 | 读取位置 | 落库含义 |
| --- | --- | --- |
| 研判与候选 | 报告、冻结选项和配对 | `selected / pair_allowed / eligibility / queued / priority`。入队仅代表报告授权 |
| 发布准入 | `payload.input_meta.entry_admission[etf]`、发布投影及冻结单位 | `status / reason / checked_at / mapping_version`。核对交易单位变更。缺记录记 UNKNOWN，禁止在旁路调用会取发布锁的 [read_states](../../modules/strategy_hermes/stage2/entry_admission.py) |
| 模拟执行 | `v22_accounts.body` 的 `audit / queue / orders / positions / closed_cycles` 及买入成交 | 区分待处理、排队、跳过、下单待成交、撤销、部分或全部成交。存实际原因及事件时刻 |
| 实盘跟随 | 已有脱敏周期投影、`sys_risk_at_open`、`qmt_live_snapshots.body.skipped_cycles`、可核验成交 | 模拟无入场记 NOT_APPLICABLE。其余按实际证据区分未跟、跟随中、已成交、未知，不接入实盘写通道 |

[account_v22.py](../../modules/strategy_hermes/account_v22.py) 在同板块内按暴露、成交额、代码选代表，再执行账户条件。日级 `regime`（强势、震荡、防御）和分钟级 `sys_risk`（如 RED）独立记录。早三轮红灯可拦模拟买入，14:05 和 14:30 可在其他条件满足时开出带 `sys_risk_at_open` 的模拟周期，[live_follow](../../qmt_bridge/live_follow.py) 永久跳过这些周期。[red_light_skips](../../modules/strategy_hermes/red_light_skips.py) 仅覆盖这类模拟已开周期。历史灯色或档位没有同期证据时留空，禁止用今日最新快照回推。

### 4.2 证据与分组

- 按 `ns + report_id + etf` 找 `audit.event/etf`、订单 `candidate.report_id/sector` 和 `{report_id}:{etf}:BUY`，用 `book.fills[].order_id` 复核买入。保留事件链与原始码。展示先列成交，再列订单及取消原因，再列确定的跳过或发布阻断；同层冲突保留 `AMBIGUOUS`。
- `BUY_PRIORITY_FALLBACK`、`DAILY_TREND_UNKNOWN` 等是提示。12-22 09:35 的 `159530.SZ` 同时有顺位回退和 `SKIP_ACCOUNT_LIMIT`，主因取后者。12-14 09:35 的 `515700.SH` 在报告下仅见趋势提示，稍后另有报价事件的容量跳过。无显式关联时保持 `UNRESOLVED`，可展示待核事件。
- 同报告同 ETF 跨板块时，账户证据只有 ETF 维度就按该维度展示。单个板块无法确定时标 `SHARED_ETF`，保留全部板块，不复制成多笔执行。只读归因仍有缺口时，后续再单独评审增加主链路审计字段。
- 状态可从待定推进到终局，逐次留 `observed_at/source_ref/revision`。统计导出固定截至时间。线上“被拦”组使用有证据的准入或模拟开仓阻断；订单取消、已持有、跟随未跟、待核均可单独筛选。

| 统计组 | 典型证据 |
| --- | --- |
| 资料准入 | 发布复核非 READY 且有阻断证据、`TRADE_UNIT_CHANGED`、`SKIP_UNVERIFIED`、`SKIP_ENTRY_FACTS` |
| 红灯 | `SKIP_INTRADAY_SYS_RISK`，按发生层区分模拟拦截与实盘跳过 |
| 追高 | `SKIP_CHASE_DAY_GAIN`、`SKIP_CHASE_DAY_HIGH` |
| 震荡档日线 | `SKIP_NON_BULLISH_DAILY_IN_RANGE` |
| 仓位或板块 | `SKIP_ACCOUNT_LIMIT`、`SECTOR_OCCUPIED`、`SECTOR_LOWER_RANK`，分别保留子码 |
| 活动仓或待买 | `SKIP_ACTIVE` |
| 其他 | 报价、时效、当日停止等保留原码。无证据不得默认放行 |

## 五、从母 ETF 选到个股

### 5.1 冻结输入和漏斗

1. **预热。** 08:30–09:15 只读最近已发布可开仓池，按 `products[etf].index_code → weights[index].rows` 取成分，复用 [penetration.weights](../../modules/strategy_hermes/stage2/penetration.py) 校验，权重以小数存储。按正权重降序、证券代码升序，取前 15，不足照实。缓存键带交易日、映射版本、指数、来源批次。每轮以 `context.mapping` 重核，权重日不得晚于 T，可用时间不得晚于轮次截点。缺表、部分权重或校验失败只记覆盖，禁止用当前表修补。显示权重距 T 的自然日，按 ≤30 天、31–60 天、>60 天分层复核。页面统一标注“跟踪指数成分与权重日”。若未来要验证实际基金持仓，需要独立的持仓来源和生效时点。
2. **板块归属。** 使用同版 `sectors[sid].members` 和 [usable_members](../../modules/strategy_hermes/stage2/member_history.py) 标记 IN / OUT / UNKNOWN。板块成员、`matched[:8]` 和 AI 核心股列表均不能代替指数成分。全量前 15 都留痕，板块外允许上榜；过滤后不以第 16 名补位。
3. **证券范围。** 拟先做沪深主板、创业板、科创板普通 A 股，证券身份按有效目录校验，港股、北交所、其他证券分别记 `OUT_OF_SCOPE`。停牌、ST、退市整理、无正常价格限制、无法确认当日资格的股票退出正式排名，缺数据和明确不可交易分列。继续保留原始权重排名。 同一批状态数据整体缺失时标 `STATUS_DATA_GAP`，允许单独展示去掉未知状态门槛的诊断榜，已知 ST、停牌仍排除。诊断榜不生成正式入场记录。
4. **流动性。** T−5 至 T−1 五个指定开市日，要求五个日成交额均有效，算术平均至少 200,000,000 元，等于门槛通过。缺日不向前凑数。ATR20 只作展示，缺失记空并记录日线覆盖。日线按当时已可见批次冻结，记录 `batch_id` 和数据实际可用时刻。
5. **研判快照。** 使用 `context.market.stock_research.quotes[code]` 与同轮母 ETF 报价。日内涨幅为 `last / prev_close − 1`。同交易日、源时间不晚于截点，拟设截点前最多 120 秒，股基时间差不超过 60 秒。缺母 ETF 价格暂停整组评分，个股缺值仅影响该股。主板涨幅大于 7%、双创大于 13%、最新价达到当时涨停价的股票退出排名。价格边界以当日有效限价为准。入场前再检，不追换次名。
6. **质量。** 保留所有过滤原因、样本量和快照覆盖比例。只剩 1 只时列为 `SINGLE`，可观察但不计选股排序增益；0 只记 `NO_CANDIDATE`。结构性排除与数据不足分开展示。原始批次已缺的历史信号可作离线诊断，补采不改变当时名单。 新增“可用成分数 / 应检查成分数”和“有报价权重 / 范围内总权重”。缺报可能让弱股升到第一，必须把输入完整与缺项两组分开；只在完整组做主比较，缺项组单列敏感性结果。明确不合格且原因已知的证券按已检查计。

### 5.2 T−1 先验

按交易日历取前一个开市日，开盘前固化当日全池先验，拟定截止 09:25。中途新增的股票仍按同一截止时刻读取。按主键批量读 [盘后评估](../../modules/strategy_hermes/stage2/left_right_eod.py)，参数分别为命名空间、T−1、股票数组、截止时刻。

```sql
SELECT code, family, status, setup_score, version_id, evidence_sha256, published_at
FROM stock_v4_stage2.left_right_assessments
WHERE ns = $1 AND trade_date = $2 AND code = ANY($3::text[])
  AND family IN ('LEFT', 'RIGHT') AND published_at <= $4;
```

仅 `status='READY'` 且分值合法的记录可用。按请求代码左联，区分无行、未就绪、过晚和版本冲突。保存输入值和摘要，覆盖式更新后无法还原的旧数据记缺。12-21 样例版本为 `left_v3.2_tushare_adj`、`right_v3.1.2_adj`。

- [结构筛选](../../modules/strategy_hermes/left_right_views.py) 通过历史评分、复权行情和参数计算，涉及主板筛选。初版仅在可核对时显示 MATCH / NO_MATCH / NOT_APPLICABLE / UNKNOWN，不能直接当作全市场布尔字段。
- [chaos](../../modules/strategy_hermes/stage2/left_right_features/chaos.py) 是独立计算逻辑。当前抽查的 RIGHT 分项含 efficiency，缺少独立 chaos 状态。没有同版历史证据时留空，严禁由低分推断混沌。
- [three_day_touch](../../modules/strategy_hermes/three_day_touch.py) 使用报告之后三个交易日的 ETF 价格。移出所有选股因子；今后若做历史形态必须另定只用已结束窗口的股票指标。

### 5.3 可复算的双榜草案

对每个报告和母 ETF 的同一有效集合独立打分。下列参数随 `strategy_version` 固化，初值供审核。拟用日内位置与均价衡量回落，不重复计入涨幅。设 `P(x)=100×(平均升序秩−1)/(n−1)`，并列取平均秩，单样本或全相同取 50。量价单位为元、股、分钟。

```text
W = P(归一化指数权重)
R = P(个股日涨幅 − 母 ETF 日涨幅)
m = 从 09:30 到个股报价时刻的连续交易分钟，午休不计，限定 1 到 240
v = (当日累计成交额 × 240 / m) / 过去五日平均成交额
V = 100 × max(0, 1 − abs(v − 1.5) / 1.5)
VWAP = 累计成交额 / 累计成交股数
D = 100 × (last − low) / (high − low)       # high = low 时取 50
Q = 0.50 × V + 0.30 × D + 0.20 × 100 × I(last ≥ VWAP)
E = 0.30 × W + 0.45 × R + 0.25 × Q
L = max(50, RIGHT.setup_score)              # RIGHT 缺失取 50
F = 0.70 × E + 0.30 × L
```

价格须满足 `0 < low ≤ last ≤ high`，成交量额为正且单位已核实，字段异常不打分。放量项是按时间折算的研究因子，开盘偏差按轮次单独看。同一母 ETF 内，减去相同的 ETF 涨幅不改变个股排序，另存原始超额及是否为正，避免把“跌得更少”标成正向领涨。

- 纯榜按 E 降序；融合榜按 F、E 降序；余下并列均按权重降序、代码升序。以未舍入值排序。各展示前 3，实际跟踪两榜首位与母 ETF。相同首选共享一次盘口、一次结果，保留两个角色。允许融合榜更换首位，纯榜首位始终跟踪。
- RIGHT 低于 50 与缺失都只给中性值，不加负分。LEFT 仅作标签。标签拟按以下优先级互斥展示，并保留原始特征。RIGHT 不可用为 `LR_MISSING_NEUTRAL`；纯榜前三且 RIGHT≥80 为 `LR_RIGHT_RESONANCE`；LEFT≥80 且 RIGHT<50 为 `LR_LEFT_ONLY`；纯榜第一且 RIGHT<50 为 `LR_WEAK_OVERRIDE`；其余为 `OTHER`。混沌和结构暂不计分。
- 以甲乙两股为例。甲 E=85、RIGHT=40，得 F=74.5；乙 E=80、RIGHT=90，得 F=83。纯榜选甲，融合榜选乙。全组 RIGHT 缺失时两榜顺序完全一致。原始方案未定义的量能最优点、先验下限及标签门槛均须记录版本。

## 六、统一采集、广播与盘口验证

### 6.1 已部署的数据路径

**站内链路实测。** 12 月 22 日执行服 `stock-v4-worker` 采集行情，[快照模块](../../modules/strategy_hermes/stage2/market_snapshots.py) 在 PostgreSQL 同事务提交 `snapshot_state` 与 Outbox，独立投递进程写入 Redis 缓存和 [Stream 通知](../../modules/strategy_hermes/stage2/market_notices.py)。[市场 API](../../modules/strategy_hermes/market_stream.py) 将通知经 `/api/v2/market/ws` 推给[工作台](../../web/app.js)。浏览器收到通知再读已存结果。

| 现有数据 | 实测内容 | 可以复用到哪一步 |
| --- | --- | --- |
| `market.stock_research.quotes` | [stock_research.collect](../../modules/strategy_hermes/stage2/stock_research.py) 以 `CN_Equity_A` 批量读取。当天 4 个个股批次，14:30 批次 5,583 行，8 个非本时段，5,575 条保留报价 | 本轮股票价格、昨收、高低价、累计量额。保留的 5,575 条里无卖一，`trading_status` 全空 |
| `etf-live.quotes` | [v22_worker](../../modules/strategy_hermes/stage2/v22_worker.py) 按约 5 秒节拍采集全池 ETF。[quote_pool](../../modules/strategy_hermes/stage2/bulk_collect.py) 在 LIVE 路径直接读该快照。当天共 2,800 条此类快照投递回执，末次快照 1,655 只，卖一字段为零 | 母 ETF 当前报价。有合格快照时不得再请求全池或单独重抓母 ETF 报价 |
| ETF 深度 | [轮次盘口](../../modules/strategy_hermes/stage2/intraday.py) 最多取排序后的 100 只合格 ETF，另有 [账户待单深度](../../modules/strategy_hermes/stage2/v22_monitor.py)。末次 `market.quotes` 中 1,655 只仅 43 只有卖一 | 使用独立盘口时间。研究需求不得挤占、扩充或延迟交易监控的待单列表 |
| Redis / WebSocket | 读取当前 Stream 的 512 条通知，510 条 `etf-live`、1 条 `rt_k`、1 条报告。消息只含协议、主题、数据集、修订和时间 | 复用通知与断线游标。保留长度 512，通知可能合并，逐报告查漏与不可变样本存档均需保留 |

**快照合并后的两个问题。** 用已部署的 `merge_market_view + public_snapshot` 对收盘后保存的数据做只读检查。传入 `600036.SH` 和 `512800.SH` 时公开投影只返回后者，前者位于内部的 `stock_research.quotes`。合并行情里有卖一的 43 个标的，其盘口时刻全部落后最新报价超过 60 秒，其中一条报价时间为 14:50:27，盘口为 14:30:12。因此研究侧从对应原始批次分别取价，禁止拿整包时间或最新价时间替代盘口时间。

### 6.2 统一采集的目标设计

```text
既有 HTTP 批采  ──→  worker 内共享采集任务  ──→  共享批次、最新快照与 Outbox
                              ↑                          ↓
                     已合并的采集需求             Redis Stream 更新通知
                              ↑                      ↙           ↘
已提交报告和冻结输入  ──→  个股研究消费任务  ←──  读取已提交批次       工作台 WebSocket
                              ↓                                  ↓
                        研究结果与通知  ─────────────────────→  GET 已存结果
```

- **统一入口。** 模块只登记需求和读取结果，无行情 Key、无独立供应商连接、无自行重试。共享采集按环境、供应商、数据集、交易日、时窗、复权及单位口径合并需求，按代码集合做并集；缓存命中逐证券校验时效。并发请求共用同一在途任务。不同取价下界或截止时间仅在实际数据同时满足两者时共享。
- **分开触发。** 盘前一次性准备静态数据。研判轮次沿用原全 A 批次，禁止重复全量抓取。锁榜后，若无符合时窗的共享结果，采集层只对两榜首选与母 ETF 的去重缺项做批量报价、深度采集。次日分钟数据按目标日合并。具体数据集与流程由调度器管理，减少无关全市场快照。
- **可追溯。** 最新快照会覆盖旧值，锁榜后的首份合格证据须在采集提交时写入不可变批次或等价观测明细，带 `batch_id、symbol、source_at、received_at、available_at、unit、quality`，然后发通知。消费者按批次读，不能只追最新值。断线重放始终选原窗口内第一份符合时间要求的观测。
- **上游传输可替换。** [TickFlow 批量快照](https://docs.tickflow.org/zh-hans/api-reference/实时行情/批量查询实时行情) 支持指定标的池。[供应商 WebSocket](https://docs.tickflow.org/zh-Hans/api-reference/websocket) 支持 `/v1/ws/stream`，按权限分别订阅行情和五档，支持 `CN_Equity_A`、`CN_ETF`。首次缓存快照可能拆包，随后推增量。执行服现有配置盘后握手一次返回 HTTP 403，未到订阅阶段。首版沿用已验证的 HTTP 批采与站内广播。以后若启用推流，在采集层实现单一连接所有者、快照完整性检查、断线恢复和去重，禁止对同一数据集持续双采。
- **共享职责。** 频率、容量、连接和重试属于采集层，业务验收只核对实际缺口、物理请求次数和旧链路时延。ST、停复牌和交易限制是不同事实，须单独核对业务日和有效区间。

### 6.3 已测 HTTP 能力

按现有 HTTP 传输在收盘后各发一次只读查询，样例为 `600036.SH` 和 `512800.SH`，每个接口均返回两个标的。未做大批量或并发压测。

| 接口 | 实测耗时 | 字段与落地方式 |
| --- | ---: | --- |
| [POST /v1/instruments](https://docs.tickflow.org/zh-hans/api-reference/标的/批量查询标的元数据) | 1.158 秒 | `ext.limit_up / limit_down / tick_size / listing_date`，样例最小价位分别 0.01、0.001 元。记录请求日、对应交易日及校验结果；元数据本身无明确业务日时须验证当日生效 |
| [POST /v1/quotes](https://docs.tickflow.org/zh-hans/api-reference/实时行情/批量查询实时行情) | 2.514 秒 | `symbol,timestamp,last_price,prev_close,open,high,low,volume,amount`。保留毫秒时间戳，规范为元、股或份。实测无独立 ST 和停牌标志 |
| [GET /v1/depth/batch](https://docs.tickflow.org/zh-hans/api-reference/实时行情/批量查询市场深度（五档行情）) | 2.269 秒 | `data[symbol].ask_prices[0] / ask_volumes[0]`，买一同理。另存盘口自己的时间戳，核验股、份和手的换算 |
| [GET /v1/klines/batch](https://docs.tickflow.org/zh-hans/api-reference/k线数据/批量查询-k线数据) | 1.425 秒 | `period=1m&adjust=none&count=245`。按时间戳切日后各 241 条，含 09:30、09:35、10:00、15:00，下午首条 13:01。按时间匹配，严禁按数组下标猜时点 |

[OpenAPI](https://docs.tickflow.org/zh-Hans/api-reference/openapi.json) 标的元数据 POST 最多 1,000 只；仓库 ETF 深度函数本地限制 100 只，其他批量接口的容量分开验证。[限频说明](https://docs.tickflow.org/zh-Hans/api-reference/introduction) 按 Key 配置。当天 4 次 `tickflow:stock_quotes` 的 `collection_requests` 从开始到结束中位数约 5.14 秒，含本地处理。在共享采集层分别报告缓存命中、冷启动、网络和端到端 p50/p95、失败率及样本数。

### 6.4 交易状态补足

- 先查共享交易状态数据集。执行服 `data_coverage` 中未见 `stock_st / suspend_d / stk_limit` 同名登记。出现缺口时由采集层评估 [Tushare stock_st](https://tushare.pro/document/2?doc_id=397)、[suspend_d](https://tushare.pro/document/2?doc_id=214) 和可选 [stk_limit](https://tushare.pro/document/2?doc_id=183) 或等价的已授权来源。ST 列表约 09:20 更新，需在预热后确认当天完整性，盘中处理临停和复牌。本轮未实调这三项。统一保存 `effective_from / effective_to / available_at / coverage / source_ref`，区分状态生效时间和系统得到该事实的时间。
- 只把当日、成功、完整且覆盖该证券的名单当否定证据。全日停牌、临停、复牌须带起止时间。名单缺页、停牌区间不清、涨跌停价冲突、证券状态不明时关闭该证券正式可买判定，保留诊断。无量、无卖盘、名称带 ST 分别作为线索。
- 去掉全市场固定百分比加四舍五入兜底。按交易日、证券类别和最小价位核验当日数值，考虑无涨跌幅限制、除权除息和规则变更。参见[上交所交易规则（2026 年修订）](https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml)。7% 与 13% 仅为研究防追高门槛。

### 6.5 取价和状态机

1. 同一报告的双榜一次性锁定，保存 `ranked_at`、输入摘要与研究数量。提交后登记共享观察需求，拟按证券规则最小合法申报量核对盘口覆盖，冻结数量、规则版本及单位证据。按证券取一次独立观测，配对时不因母 ETF 或另一只股票迟到而换用更有利的报价。
2. 逐标的按实际可用时间、批次顺序固定锁榜后的首组时间有效观测。要求同交易日、连续交易时段，报价与盘口源时间均在锁榜后且不晚于各自接收时刻。拟设各自接收延迟 ≤10 秒、同标的报价和盘口相差 ≤5 秒。股基或双股的入场源时间相差超过 5 秒时仅排除该项配对比较。若第一组有效观测明确无卖盘、深度不足或价格不利，直接记结果。缺报与传输错误才允许共享层在原期限内补齐。
3. 复核 ST、停牌、涨跌停、研究追高线、价位和盘口。卖一价量为正、未交叉、价位合法且深度足量才记 `FILLABLE`，以卖一作为研究入场价。该标记表达当时可见的卖盘覆盖。临时停牌记 `HALTED`，触涨停且卖盘空记 `LIMIT_LOCKED`，涨停有卖盘记 `LIMIT_POLICY`，另列 `CHASE_GUARD / NO_ASK / THIN_BOOK / STALE / STATUS_UNKNOWN / DATA_MISSING / LATE`。母 ETF 校验自身交易规则，不套用 ETF 账户开仓拦截或个股追高线。
4. 未通过时 `entry_price=NULL`，保留参考价、盘口和原因，不改选下一名。移除“最新价 × 1.001”模拟成交。全样本可另算同轮参考价的观察涨跌，明确 `REFERENCE_ONLY`，不进入正式可买统计。母 ETF 缺失只让该组配对超额为空，不抹除有效个股结果。

## 七、T+1 回填与统计

### 7.1 日历和数据到齐

- 固化交易日历版本，按标的市场检查开市日。T+1 是 T 之后首个市场开市日。遇到个股停牌保留原目标日和 `HALTED_T1`，不换到复牌日。缺日历记 `WAIT_CALENDAR`。
- 每个交易日 15:30 后扫描全部已到期未完成记录，先查共享历史，缺项由统一采集层按证券、目标日、周期合并补采。先存不复权分钟序列，按 `Asia/Shanghai` 下的准确时间标签取 09:35、10:00 对应收盘价，核对分钟结束语义、开盘集合竞价及午休边界。缺点留空，禁止用后一根或日线替代。
- 最终 OHLC 优先复用已存的股票日线及 TickFlow `etf_statistics_daily`。交易日 05:00 的 ETF 维护与 06:00 左右的个股盘后任务通常补前一交易日，12-22 晚间已核对的最近个股日线为 12-21。因此 T+1 当晚允许 `PARTIAL / WAIT_DAILY`，后续维护完成再核对日线。需要当晚初值时单独标 `PROVISIONAL`，与确认值分开。
- 保存源时间、接收时间、交易日、复权口径和批次。检查股基各自的公司行动或基金分红。跨日权益变化缺可信调整资料时标 `CORP_ACTION_REVIEW`，暂停净收益入样。初版正式样本只用价格口径可比的记录。供应商修订新增结果版本并保留旧值。
- 每个字段独立记录可用性。重试受当日预算约束，拟连续补至目标日后第 3 个交易日，仍缺记 `FINAL_GAP`。经授权补采可产生新修订，回放本身不发外部请求。

### 7.2 指标定义

**两种收益口径分表展示。**

| 视图 | 入场基准与公式 | 用途 |
| --- | --- | --- |
| 冻结快照至次日的走势 | `ref_ret(X) = X / frozen_last − 1`，股基用同轮各自已校验的参考价，无交易费用 | 对具备本轮评分和有效价格的记录，观察个股相对母 ETF 的强弱。标注“含报告生成等待期”，不计模拟收益。诊断榜单独筛选 |
| 选定后的可买机会 | 仅取 `FILLABLE` 的锁榜后卖一，使用下列扣费公式 | 评估实际能看到卖盘的机会。同步显示 `entry_price / frozen_last − 1`，揭示报告生成至入场期间已发生的涨跌与价差 |

两种视图分别记录股基超额和样本数，禁止将冻结价与卖一跨视图配对。固定次日收盘为主观察终点，09:35、10:00 和触达为预设辅助项，不按结果挑最有利退出时间。次日若停牌或无有效价格，保留不可观察状态；若有价格但跌停无买盘，保留价格表现，标记退出风险。首版未采集次日有效买一和足量证据时，退出可行性为 `UNKNOWN`，不把标记收益计作已实现利润。

费用沿用原稿数值，明确为一次**往返**的假设成本，个股 15 bp、母 ETF 4 bp。只扣一次，不含另计的买入滑点，不复用实盘最低佣金。作为敏感性参数独立版本化。价格、金额和比例用 Decimal / NUMERIC，1 bp = 0.0001，计算保留高精度，结果按 HALF_UP 存 8 位小数，显示时再转百分数。

```text
r(X) = X / entry_price − 1 − roundtrip_bps / 10000
excess(X) = r_stock(X) − r_etf(X)
delta(X) = r_fused(X) − r_pure(X)
```

| 指标 | 定义 | 使用边界 |
| --- | --- | --- |
| 开盘正收益 | `r(T+1 open) > 0` | 若展示次日高开率，另用 T+1 开盘对该日有效前收参考价，和入场成本分开 |
| 早盘 | 分别算 `r(09:35 close)`、`r(10:00 close)` | 分钟标记收益。没有次日买一和可卖量证据时不称为卖出成交 |
| 触达 | `MFE=r(T+1 high)`，分别统计 ≥1%、≥2%、≥3% | 最高价触达只描述机会。两端各自最高价的差不能当同步超额 |
| 不利波动 | `MAE=r(T+1 low)` | 表示相对入场价的低点收益。峰谷最大回撤需另有有序路径 |
| 收盘 | `r(T+1 close)`、正收益频率、股基配对超额 | 主要指标。另列均值、中位数、负收益尾部和有效交易日数 |
| 高低顺序 | 分钟序列覆盖完整、极值与日线一致时，比较两端第一次出现时间 | HIGH_FIRST、LOW_FIRST、SAME_BAR、UNKNOWN。同分钟不猜先后 |

例如个股卖一 10.00，次日收盘 10.20，扣 15 bp 后为 1.85%。母 ETF 卖一 1.000，收盘 1.010，扣 4 bp 后为 0.96%。同步净超额为 **0.89 个百分点**。同股双轨的配对差为零。

### 7.3 统计分母

1. **业务明细**以报告、板块、ETF、策略版本为键。因首版不按板块过滤，**主统计**按 `(ns,report_id,etf,strategy_version,mode)` 合并，明确区分前向观察、离线回放、正式样本与诊断样本，锁定标签版本和统计截至时间。板块为多值维度。同一标的在不同母 ETF 下保留各自比较，行情可共享。板块下钻按组内去重，跨板块小计不得直接相加。
2. **全样本**展示各步流失。明选、就绪按板块配对数展示，另按“报告 × 母 ETF”去重计数。从去重后的就绪组开始统计完整权重、有候选、锁榜、可买和到期结果。每轨同时给出“可买数 / 已选定数”“可买数 / 已判明可买或不可买数”以及未知数。无盘口数据与明确无卖盘分别计数。禁止用 121 个去重组直接除以 127 个板块配对解释损失率。
3. **仅可买**对每个指标独立取 `FILLABLE + 该指标有效且已确认`。正收益率 = 正收益数 / 有效数；触达率 = 达标数 / 有效数。待定、缺失和不可买不记为亏损或零。分母为零显示“暂无有效样本”。
4. **配对比较**只用同事件、同口径、同时间标签、两端均有效的数据。报告融合与纯榜的整体差、换股率、仅换股时的差，分别列可买覆盖与双边有效数。展示双榜与 ETF 同时比较时限制三端共同样本。相同首选保留两轨各一条，汇总个股样本去重。 若 A 可买、B 不可买或未知，保留两轨各自记录及单边缺失原因，不把 B 计为零收益；额外列出两轨均可买、仅纯榜、仅融合、均不可买、任一未知的互斥计数。
5. **重复与不确定性**同时给出全部事件、每日同 ETF 首次信号、每日同股票首次信号的敏感性结果，首次按首见时间、报告 ID 和母 ETF 代码排序后取，不能先过滤亏损或不可买。按交易日等权另算均值，展示天数、股票数、分子与分母。拟在至少 20 个有效交易日后按交易日整组重采样估计 95% 区间，短期只报描述统计。15–20 日为运行复核期，后续按事先冻结的样本外窗口评价。
6. **识别选股增益。** 双榜相对母 ETF 的超额同时包含集中持股和筛选差异。增加一项只用已保存数据的诊断对照，在同一时点、同一合格池内计算全体候选等权参考收益，再比较榜首参考收益。固定 T 日候选集合，不以次日涨跌或可卖性回选。缺任何候选的目标价时该组等权对照为空，单报覆盖。此项不触发全池盘口采集；比较 RIGHT 增益另列有完整先验、发生换股及两端可买的交集。

## 八、工程实现与持久化

### 8.1 隔离方式

拟建 `modules/stock_penetration/`。以下是新增入口，不改变 [ETF 模拟账户](../hermes-simulation-v2_2.md) 和 [QMT 链路](../qmt-live-shm.md)。

| 新文件 | 职责 |
| --- | --- |
| `source.py / universe.py` | 批量读取已发布报告、按版本解析指数、板块、先验和日历，保存输入摘要 |
| `eligibility.py / ranking.py` | 可交易性检查与纯函数双榜，禁止读取账户拦截、未来行情或实盘结果 |
| `quotes.py / observation.py` | 登记共享观测需求，校验批次、来源时间和深度，锁定候选及可买性。禁止加载供应商密钥、连接外部 WebSocket 或自行请求行情 |
| `attribution.py / outcomes.py` | 异步关联 ETF 证据，T+1 增量回填、质量核对与结果修订 |
| `store.py / jobs.py / views.py` | 幂等、租约、重启恢复、只读查询、导出与通知事件 |

在 [runtime.py](../../modules/strategy_hermes/runtime.py) 注册 worker 任务、在 [workspace_web.py](../../modules/strategy_hermes/workspace_web.py) 注册只读路由。共享采集与结果广播在公共基础设施接入，研究模块通过通用需求和快照接口通信。已有 `account_v22.py / v22_worker.py / v22_replay.py / penetration.py` 不反向依赖。新脚本不启动第二个生产 worker。沿用 [现有迁移器](../../modules/strategy_hermes/stage2/postgres.py) 扫描的 `S/migrations/NNNN.sql`，当前下一候选为 `0031`，合并时取首个未占用号。原稿独立目录中的 SQL 不会被现行迁移器自动发现。

### 8.2 数据表契约

采用同库独立前缀。下列短表名均加 `stk_pen_`。所有表按 `ns` 隔离，代理主键用 bigint，跨表用带 `ns` 的复合外键，父表补唯一键 `(ns,id)`。保留日期、时区和版本。禁止级联删除研究证据；JSONB 只承载原始来源、冻结参数和可变分项。下表作为迁移设计，评审通过后编写实际 DDL。

| 表 | 唯一键（均再加 ns） | 核心列 |
| --- | --- | --- |
| `jobs` | job_kind, job_key | trade_date、slot、status、attempts、lease_until、lease_token、next_retry_at、source_cursor、demand_ref、error_code。记录缺轮和零候选 |
| `snapshots` | dataset, batch_key, source_revision | business_date、provider、content_hash、source_at、received_at、available_at、source_ref。引用不可变共享批次。对只保留最新值的来源，冻结本次采用的最小明细，不复制全市场快照 |
| `runs` | report_id, etf, strategy_version, mode | source_run_id、trade_date、slot、planned_at、cutoff、reported_at、first_seen_at、ranked_at、deadline_at、sample_quality、mapping_version、index_code、input_hash、parameters、status。mode 区分 FORWARD 与 REPLAY |
| `signals` | run_id, sector_id | name、phase、selected、eligibility、entry_allowed、priority、queued、evidence_key、admission_ref、eligibility_reasons。允许多个板块指向同一 run |
| `gates` | run_id, scope_key, layer, evidence_key | scope_key 为 ETF 或指定板块，stage_status、reason_raw、reason_group、event_at、observed_at、source_ref、revision。追加式保留 |
| `candidates` | run_id, stock_code | weight_rank、weight_ratio、weight_as_of、member_flags、filter_reasons、quote_ref、static_ref、lr_ref、lr_day、raw_scores、factors、E、L、F、pure_rank、fused_rank、conflict_tag |
| `entries` | run_id, symbol | asset_type、sample_qty、trigger_ref、demand_ref、observed_batch_id、quote_ref、depth_ref、observed_at、ask1、ask_qty、status、entry_price、roundtrip_bps、reason。母 ETF 同表 |
| `picks` | run_id, track | entry_id。track 枚举 PURE、FUSED、ETF。以 `(ns,run_id,entry_id)` 约束同组引用 |
| `reference_returns` | run_id, symbol, target_day, label_version, revision | 冻结参考价、目标日价格、来源、有效性、available_at。供全候选参考与等权比较，允许无模拟入场记录 |
| `outcomes` | entry_id, label_version, revision | target_day、bar_refs、OHLC、p0935、p1000、first_extreme、各时点净收益、quality、exit_evidence、status、available_at、source_hash。同步超额由同批结果联算 |
| `outbox` | event_key | run_id、kind、revision、payload、state、attempts、lease_until、next_retry_at、receipt。研究结果与待广播通知同事务，复用现有投递进程并显式注册新来源。QQ 与站内广播分目标去重 |

**约束与复跑。** `entries` 增加唯一键 `(ns,run_id,id)`。可买必须有正入场价、足量卖盘和来源；其余状态入场价必须为空。过滤行允许评分、名次为空，已评分的每榜每组名次正数且唯一。结果日严格晚于 T，按冻结日历校验。信号同键同摘要跳过，异摘要隔离并报警；标签修订仅在来源变化时追加。锁定后禁止改榜。索引至少覆盖 `(ns,trade_date,slot)`、`(ns,layer,reason_group)`、两套排名、`(ns,status,next_retry_at)` 及 `(ns,target_day,status)`。快照按日期、标的、批次检索。拟用 `NUMERIC(22,8)` 存价格和收益，权重保留至少 12 位小数，金额保留到分，时刻为 `TIMESTAMPTZ`。

**共享采集契约（拟新增）。** 采集需求、物理请求计数和批次归公共采集层。研究库只存 `demand_ref` 和证据引用。需求提交使用 `ns + report_id + strategy_version + purpose + window_id` 幂等键，记录证券集合、请求字段、最早源时刻、截止时刻及单位。多版本逻辑请求由采集层按兼容时窗再次合并。锁榜与待提交需求同事务写入研究任务表，提交后由 worker 投递。回执逐证券返回采样批次或缺失码。迟到回执保留供审计，禁止触发二次锁榜。

### 8.3 资源、失败与恢复

- 现有轮次行情、ETF 监控与待单深度、分钟红灯、维护、盘后任务继续按原优先级运行。新需求使用公共采集层的有界低优先级容量。按凭据限流和不同数据集的并发控制在网络调用前生效。行情等待不得持有 ETF 账户锁、映射发布锁或数据库长事务。不得把研究任务插进 `QuoteMonitor` 的同步执行路径。
- 采集层按凭据、接口、数据集统一记录请求次数、等待、失败及重试。沿用 `S/bulk_collect.RequestLog` 的任务去重并补充在途合并。若无法确认剩余容量，研究侧只消费已存数据。不得把快照落库数、广播次数或 WebSocket 客户端数当作供应商请求量。
- 启用前比较“旧链路单独运行”和“同时运行研究模块”的真实计数。同一轮全 A 和全 ETF 快照新增请求均为 0。必要的补价、深度、分钟及状态采集按去重后的缺项和已校验批量上限分页，分别统计冷启动与常态，重试计入共享预算，超过时窗终止。缓存命中时新增请求为 0。页面访问、重连、导出、历史回放新增请求始终为 0。
- 领取和提交各用短事务，等供应商时释放锁与连接。提交时校验租约、输入摘要和锁榜版本。任务重启只续租未完成步骤；已过可买窗口留空。临时数据依项目 `temp_manager` 管理。通知由有界任务消费独立 Outbox，失败只重投原消息。停止时先停领取再收尾，记录未完成任务。

## 九、工作台与验收

### 9.1 只读页面和通知

独立页面“ETF 穿透个股”。首屏展示当日五个计划位、已发报告、母 ETF、两榜首选、可买状态、拦截原因和数据缺口。点击某条可看完整前 15、每项因子、原始时间线、两条排名、母 ETF 对照及每项指标为何缺失。与原“研判对比”和“个股观察”分栏。

拟在 `/api/v2/workspace/stock-penetration` 下增加以下 GET 路由，沿用工作台认证，服务端确定命名空间。默认近 20 个交易日，查询时间跨度上限 120 个自然日，列表分页不超过 100 行。响应含 `as_of / strategy_version / label_version / counts / missing_reasons`，金额和比率以十进制字符串传输。

| 路由 | 用途 |
| --- | --- |
| `/runs`、`/runs/{id}` | 轮次、信号与双榜，按母 ETF、板块、个股和时段筛选。保留零候选和迟到状态 |
| `/summary` | 日期、早晚轮次、ETF 归因层和子码、轨道、冲突标签、板块内外、可买状态、同选或换股、版本交叉筛选 |
| `/export` | 同筛选导出 CSV，含样本键、分子分母、时间、缺口和来源批次。大导出限额，防公式注入 |

**复用站内 WebSocket。** 现工作台订阅 `market/report`，市场接口已接受 `datasets` 主题。拟在共享连接加入该主题，识别 `dataset=stock-penetration`。投递 `market_update_v1` 格式的修订通知，页面合并刷新，仅 GET 本模块已保存的结果。用独立数据集水位和单调修订号，避免沿用同一个报告 ID 导致 T+1 回填通知被去重。首次进入、断线重连及游标重置时按最新版本恢复；每条连接保持单一写入者，其他页面忽略无关通知。观察页不因 ETF 每 5 秒更新而重查全部榜单。

静态资源同时检查 `web/app.js`、样式、静态路由白名单和镜像 COPY 清单。页面刷新、重连、导出和回放均只读已存数据。拟每日收尾最多一条独立 QQ 观察摘要，显著标“研究观察”，列出实际覆盖、双榜差异、回填进度和缺口。独立模板、去重键与通知目标，默认关闭，启用前另行审核。

### 9.2 交付顺序与放行条件

| 阶段 | 交付 | 验收 |
| --- | --- | --- |
| P0 现状核对 | 本文第二至四节、六节的生产证据 | 已核对 HTTP、投递回执、Redis 通知、快照投影与十日样本。后续在共享采集层验证状态完整性、单位和盘中时延；供应商 WebSocket 为可选能力 |
| P1 只读抽取 | 迁移、轮次审计、股票池、预热和回放 | 固定 12-09 至 12-22 输入复算 45 份发布、128 个明选、127 个 READY、121 个报告与 ETF 组。记录 1 组权重完整性缺口，不要求 127 组都有排行榜。重复消费无新增，历史回放外部请求为零 |
| P2 选股与可买性 | 双榜、状态校验、盘口和 ETF 归因 | 在调测环境用真实报告和报价，覆盖同股、换股、多板块、整轮无候选、缺价、停牌、涨停、迟到、报价事件拦截。逐项验证决策时间早于有效取价；无合格盘口不生成入场价 |
| P3 次日验证 | 日历、分钟回填、日线复核、配对统计 | 跨周末、停牌、缺分钟、同分钟双极值、公司行动、次晨补齐和来源修订均有用例。逐笔复算金额、费用与超额。重跑后不重复扣费 |
| P4 工作台与试观察 | 分桶、明细、导出和关闭状态下的通知预览 | 实测共享请求去重、通知断线恢复、明细合计、三轨分母与同选计数。并发重叠运行行情、研判、人工回测和页面，注入慢响应、超时及 Redis 失败，核对 ETF 节拍、请求数、积压与恢复，留存持久回执 |

**必须通过的边界用例**

| 输入 | 预期结果 |
| --- | --- |
| 同一报告多次通知、重启、Redis 游标被裁剪 | 查漏后同一版本仅有一组双榜，首见时间不变。已有证据可复算，过期无证据不补即时价 |
| 最新价 14:50:27，盘口 14:30:12 | 判为盘口过期，不判可买。供应商缓存首帧和重连旧帧同样校验源时间 |
| 多个 ETF 选出同股，双榜也同股 | 兼容时窗内该股一次采样，各母 ETF 分别对照。双榜同选差为零 |
| 研究任务积压、盘口回源慢、Redis 不可用 | ETF 交易正常推进，研究任务限时降级，重启从已保存证据恢复。比对前后 ETF 订单、请求与调度延迟 |
| T+1 停牌、跌停缺买盘、评分缺失、部分轮次缺行情 | 停牌保留目标日，退出缺证据标未知或明确受限。缺失原因和分母可逐条复核 |
| 同日仅有两份有效配对，另三份缺一端 | 配对差分母为 2，单轨有效收益独立保留，另列 3 份缺口 |
| 研究结果更新与回填各一次，客户端断线后恢复 | 一条站内连接恢复至最新修订，刷新、重连和回放均无供应商新请求 |

每阶段提交实际改动入口、运行命令、冻结输入版本、通过、失败与跳过数、未实现项。调测库和通知目标独立。既有 ETF 规则、模拟订单、回放、桥接回归有差异时先关闭新任务查因。观察满 15–20 个交易日提交覆盖和效果报告，个股实盘另行立项。

### 9.3 复核和后续测试命令

**本次已执行的只读核对。** 下面列出可复核入口和等价查询。SQL 在 `stock_v4_prod` 只读会话运行。生产抽取额外逐份校验了冻结配对与时点，以下汇总用于交叉检查。实时白名单通过只读连接调用 `etf_mapping_overview.read_overview`，查看 `charts.whitelist_funnel` 及 `tables.whitelist`。

```powershell
git -C stock_rebuild rev-parse HEAD
git -C stock_rebuild status --short --branch
ssh -o BatchMode=yes telestock 'docker ps --format "{{.Names}} {{.Image}} {{.Status}}"'
ssh -o BatchMode=yes telestock 'systemctl is-active hermes-live-follow hermes-qmt-position-sync'
```

```sql
BEGIN READ ONLY;
SET LOCAL search_path = stock_v4_stage2, public;
SET LOCAL statement_timeout = '6s';
SELECT state, count(*) FROM native_round_jobs
WHERE ns='stock-v4:prod:baseline'
  AND trade_date BETWEEN DATE '2026-12-09' AND DATE '2026-12-22'
GROUP BY state;

WITH picks AS (
  SELECT report_id, sector_id, etf, features->>'execution_eligibility' AS status
  FROM candidate_scores WHERE ns='stock-v4:prod:baseline' AND engine='AI'
    AND selected AND trade_date BETWEEN DATE '2026-12-09' AND DATE '2026-12-22'
)
SELECT count(*) AS selected, count(*) FILTER (WHERE status='READY') AS ready,
       count(DISTINCT (report_id,etf)) FILTER (WHERE status='READY') AS groups_ready
FROM picks;
ROLLBACK;
```

**本轮新增的时间差复核。** 直接展开十日完整报告计算时间差时触发了只读会话的超时限制。改用报告摘要和投递回执的查询已通过，得到 45 组时间差。执行前设置会话时区为 Asia/Shanghai。

```sql
SELECT count(DISTINCT j.report_id) AS reports,
       min(o.delivered_at - (s.body->>'data_as_of')::timestamptz) AS shortest,
       percentile_disc(0.5) WITHIN GROUP
         (ORDER BY o.delivered_at - (s.body->>'data_as_of')::timestamptz) AS median,
       max(o.delivered_at - (s.body->>'data_as_of')::timestamptz) AS longest
FROM stock_v4_stage2.native_round_jobs j
JOIN stock_v4_stage2.report_summaries s ON s.ns=j.ns AND s.id=j.report_id
JOIN stock_v4_stage2.outbox o ON o.ns=j.ns AND o.report_id=j.report_id
  AND o.target='redis' AND o.event_key='report:'||j.report_id
WHERE j.ns='stock-v4:prod:baseline' AND j.state='PUBLISHED'
  AND j.trade_date BETWEEN DATE '2026-12-09' AND DATE '2026-12-22';
```

**开发后在隔离的 Linux 调测环境运行。** 下列为现有 CLI 与回归命令示例，需装锁定依赖并配置专用测试环境文件。新增用例文件名为计划项。本次未执行迁移、服务启动或下列回归。

```bash
python -B -m modules.strategy_hermes.stage2 --env-file "$STAGE2_TEST_ENV_FILE" --input-kind FROZEN migrate
python -B -m modules.strategy_hermes.stage2 --env-file "$STAGE2_TEST_ENV_FILE" --input-kind FROZEN inspect
for suite in market_stream candidate_outcomes stock_research entry_admission execution_calendar engine_v22 v224_chase_high live_follow pending_relay; do
  python -B -m unittest discover -s tests -p "test_${suite}.py" -v || exit 1
done
python -B -m unittest discover -s tests -p 'test_stock_penetration*.py' -v
```

### 9.4 发布和回退

拟定开关 `STK_PEN_MODE=off|saved_only|forward`，`STK_PEN_NOTIFY=off`。默认全关。先调测，后经发布流程批准启用只读投影，再启用共享层补缺和实时观察。回退先停新增观察需求与通知，仅释放本模块的需求引用，保持其他消费者使用的共享任务，收尾已领取任务，保留研究表、结果和未完成清单。需要恢复时按检查点补标签，不倒填成交。无须切换 ETF 策略或实盘执行通道。

实际开发时同步更新[策略与架构](../strategy-and-architecture.md)、[数据更新](../data-updates.md)、[发布手册](../../deploy/README.md)和[变更记录](../strategy-architecture-changelog.md)。本稿是待审计划，现行策略和部署说明维持原样。
