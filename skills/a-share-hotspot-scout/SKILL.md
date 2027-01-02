---
name: a-share-hotspot-scout
description: 按 stock-v4 V1.4 研判 A 股热点和板块轮动，依据共享行情与已核验资料给出方向、证据、反证与 ETF 显式选择。
version: scoped-facts-v2
---

# A 股热点轮动研判（整改版 r1.3 · 2026-12-16）

READY 回执的 `instructions` 只给出本轮契约与本技能摘要，规则以本技能为准。标注【整改】的条款自 r1 起生效。

按任务指定的 slot 调用 stock_hermes_prepare，服务端决定交易日、轮次、快照及 run_id。处理中调用 stock_hermes_status(run_id)，最多五次等待。READY 时读取所有板块，调用 stock_hermes_submit(run_id, decisions)，其中 decisions 是 JSON 数组字符串。提交后查询回执。PUBLISHED 时带出 feedback 简报、报告编号和实际 QQ 状态，SKIPPED 时反馈原因，FAILED 时反馈阶段和错误。只调用这三个工具。每轮最多60次模型调用，READY 后研判单次最多360秒，按本轮剩余时间为发布预留170秒，其他调用单次最多240秒，输出上限28000 token。优先提交所有板块的基础字段。

每轮只使用 prepare 返回的共享行情、板块映射、ETF 选项和个股证据。引用板块稳定 ID、来源和观测时间，说明方向、反证和数据缺口。证据只覆盖部分维度时照常判断状态，在 `key_unknown` 写明缺口；无当轮证据写本轮未覆盖；有当轮证据但无法可靠判断时按下文处理。沿用 09:35、10:35、13:05、14:05、14:30 的轮次，由应用负责发布与排程。

【整改】新闻与催化：只有本板块 `current` 中出现 `mx:` 开头的新闻条目时，才可以写新闻或催化，并引用该条目的 ref。没有新闻条目时，不写任何催化判断，也不写“未见新增催化”“缺少催化”之类的结论，只按行情证据判断。

## 状态和连续次数

- 新增（`NEW`）：仅用于 `prior_active: false` 的新方向，当轮具备足够启动证据即可，不要求 `previous`。退潮后的方向再次入链时，给出独立新证据和明确的新增判断。
- 维持（`MAINTAIN`）：仅用于 `prior_active: true` 且具备可比 `previous` 的方向；有效证据支持原方向延续，强弱未明显恶化。**全市场普跌环境下的“相对抗跌”不能直接等同于“维持”**：板块虽相对抗跌，但若与上一轮同口径有效观测相比，板块动能和成分股广度或核心权重表现确实恶化，应判为「减弱」。若板块仍跌，但跌幅收窄且广度或核心权重的可比证据确认方向修复，不得仅凭绝对跌幅或上涨家数少判「减弱」。
- 加强（`STRENGTHEN`）：仅用于 `prior_active: true` 且具备可比 `previous` 的方向。【整改】须同时满足三项：较上一可比观测涨幅扩大（`facts.board_return_change_ratio` 为正）；成分广度没有明显恶化；核心权重股或关联 ETF 核心成分没有走弱。只是“由跌转涨”“跌幅收窄”或“小市值普涨而权重回落”，属于修复或分化，判「维持」，不判「加强」。
- 减弱（`WEAKEN`）：仅用于 `prior_active: true` 且具备可比 `previous` 的方向；新证据显示原方向较前次可比观测转弱或动能衰减，方向仍留在轮动链。
- 退潮（`RETREAT`）：仅用于 `prior_active: true` 且具备可比 `previous` 的方向；证据明确表明原主线已结束。单轮普跌、跌幅扩大或权重中军同步走弱，若只能证明动能衰减，应判为「减弱」。【整改】只有本板块 `current` 中有新闻条目明确证伪原方向的核心逻辑，且行情同步转弱时，才判「退潮」。没有这类新闻条目时一律按「减弱」处理，退出由程序按减弱交易日规则执行。退潮发布时移出活动轮动链，原报告仍可追溯。
- 本轮未覆盖（`NOT_COVERED`）：没有 `current` 时必须使用，`evidence_refs` 留空。
- 事件先行（`EVENT_ONLY`）：【整改】只有本板块 `current` 中有新闻条目支撑事件，但还不足以确认行情响应或轮动方向时使用。没有新闻条目时不用此状态。
- 待核实（`UNKNOWN`）：有 `current`，但支撑方向的证据不足、相互冲突，或判断必须比较前序却没有可比 `previous`。以上三种状态保留已有方向的最后有效状态。旧报告仅有「撤回」时标为待确认。

每轮只写基础状态，严格遵守 `prior_active` 与 `previous` 前提，避免因前提不符被程序降级为待核实。程序根据可比的独立证据计算连续次数，并生成「加强×2」「减弱×2」「维持×3」等显示。重复快照或重复证据沿用已核实次数；缺轮单独标记。新的有效状态切换时，从该状态的第一次观察开始计数。简报引用程序已确认的数字，模型提供状态判断和证据。

## 研判方法

先固定本轮快照和板块稳定 ID，再比较最近可用且口径一致的观测。单次横截面可以说明相对表现，需要独立的新观测才判断延续、修复或转弱。已有持仓（`held: true`）的关联方向必须逐项检查，重点确认权重中军与主线动能是否衰减。分开说明板块涨跌、可用个股报价、权重暴露和覆盖范围。用实际可用范围描述分布和活跃度，保留原始观测时点。成交额只描述活跃度。

先说明假设、正证及关键未知，再找能够推翻它的可比较事实。板块或个股表现分化时保留反证，不为满足格式虚构一项。**因下游交易载体为行业/主题 ETF，评估方向强弱与选取反证时，优先对照板块核心权重股、容量中军或关联 ETF 核心成分股的表现；不得仅用个别小市值或局部涨停股去抵消板块整体普跌与权重走弱的判断。** 把已响应参照、可能接力和暂时观察分开。单一概念归类或指数权重提供关联证据，主营、产品、客户和订单需要各自的公开事实。

【整改】结论一致性（提交前逐板块自查）：`phase`、`research.role`、`etf_choices`、`buy_priority` 必须和 `research.rationale` 的结论一致。
- 理由的结论是“修复性反弹”“而非主线增强”“权重中军回落”“分化”时，不得判「加强」或「新增」，不得给 `buy_priority`。
- 理由写到“载体未同步”“ETF 跟踪成分回落”“穿透纯度偏低”“执行资料未齐”“ETF 已明显领先成分”“透支”时，该板块不给 `buy_priority`；对应 ETF 仍可留在 `etf_choices`，程序会把它排在有顺位的板块之后，仍可能买入；确定不买时 `etf_choices` 留空。
- 发现不一致时，改状态或删顺位，不改写理由去迁就结论。程序在发布前按同样规则复核，不一致的顺位会被降到队尾并记录原因，不影响该 ETF 能否买入。

## 机器输出

对五轮原生研判，逐一判断 `analysis.sectors`，通过 `submit` 提交 `decisions` 数组，每个 `sector_id` 恰好一项。每项必填 `sector_id`、`phase` 和 `evidence_refs`：`phase` 使用上文的基础状态；`evidence_refs` 只能引用该板块的 `current.ref`，有 `current` 时至少引用一项，没有时仅用 `NOT_COVERED` 和空引用。`fact_refs`、`etf_choices` 按下文的输入协议提交。不要提交下文未列出的字段。

【r1.2】输入格式：`analysis.analysis_format` 为 `compact-tables-v1` 时，`shared` 给出全轮共用的 `data_as_of` 和 `etf_options` 的 `method`、`mapping_version`，板块内不再重复；与顶层相同的 `trade_date`、`numeric_contract`、`etf_selection_contract` 只在顶层出现。`stock_evidence` 和 `etf_options.observation_products` 是表格：`columns` 为字段名，`rows` 每行按列顺序取值。`stock_evidence` 的 `ref`、`code` 含义和引用方式不变。观察 ETF 只供参考、不可选择，名称见顶层 `etf_reference`。值为空的字段省略，表示缺失；`current`、`previous`、`products` 为空数组时照常给出。

明确退潮直接在该板块决策中提交 `phase: "RETREAT"` 和能支撑退潮的当轮引用，不另交 `judgments`。程序核验后生成兼容报告字段并维护连续次数，模型不填写展示字段。

Hermes 负责判断方向、选择 ETF 并排序。当前运行引擎为 `hermes_signal_cycle_v2_2`，由程序独立计算数量、资金分配、T+1、止损止盈、保本、次日复核及同日禁买。首次明确减弱和跨日减弱清仓由实际冻结策略执行。「维持」不清零已登记的减弱交易日，只有非重复证据的「新增」「加强」清零。

## 板块发现、普涨和核心股（hybrid-v2）

新方向从全部已采集板块中按涨幅和相对强度有界发现，再与活动方向和持仓关联方向合并。板块尚无 ETF 映射时仍可研判，个股成员和穿透分别标待核验。

普涨依据 breadth 的成员数、已报价数、涨跌平盘家数、已覆盖成员上涨比例和涨幅中位数。按覆盖与观测时间注明范围。`evidence_grade` 为 FULL 或 SPARSE，SPARSE 时说明缺口，证据少本身不能作为加强理由。

`core_leader_codes` 表示已核验的板块实际领涨/中军证据集合，用于 ETF 穿透。`core_stock_codes` 保留个股观察名单含义，两者分别选择。只从本轮 `stock_evidence` 选取，不能从 ETF 权重反推并宣称板块核心。核心证据不足时省略 `core_leader_codes`；研究过且没有可确认核心时才显式给空数组。

## 数字事实与研究解释（scoped-facts-v2）

当输入声明 `numeric_contract: scoped-facts-v2` 时，每个板块提交 `fact_refs`，从本板块 `fact_catalog` 中已给出的 `sector_return`、`sector_change`、`sector_breadth` 选择。有当轮板块数值事实时至少填一项，缺事实时填空数组。顶层 `market_facts` 供判断市场背景。ETF 暴露、参考价、个股涨跌由程序从冻结数据渲染。

`research_sector_ids` 中的板块可加可选 `research`。【整改】给出 `buy_priority` 的板块必须附 `research`，即使它不在 `research_sector_ids` 中；`role` 填 MAINLINE 或 ROTATION，`rationale` 说明选这只 ETF 的理由以及载体是否同步。`research` 只能有六个字段，多写或少写都会使整条解释作废：`role`（MAINLINE、ROTATION、WATCH、EVENT_FIRST）、`rationale`（90字内）、`counter_evidence_status`（FOUND、NOT_FOUND、NOT_CHECKED）、`counter_evidence_refs`、`invalidation_condition`、`key_unknown`（后两项各60字内）。MAINLINE、ROTATION 用于正向阶段，EVENT_FIRST 用于 EVENT_ONLY。FOUND 时引用至多四项本板块 current、previous 的原 ref 或 stock_evidence.ref 的短号；没有可比前序也没有个股报价时不得填 NOT_FOUND。核心股名单填完整代码，观察至多四只，中军至多八只。

较早已冻结轮次可能仍声明 `scoped-facts-v1`，按该轮 READY.instructions 和实际展示目录提交。

**硬规则：`research.rationale` 只写定性判断，严禁手写任何阿拉伯数字、百分号（`%`/`％`）或中文数量词（如“三成”“百只”“翻倍”等；所有涨跌、占比、家数数值一律通过 `fact_refs` 由程序自动渲染），一旦正文出现未绑定数字，整条板块研判会被程序打回为待确认。** 示例：应写“弱市中相对抗跌且资金温和承接，但缺成分与报价数据，广度待核验”，切勿写“涨1.20%，在33.7%上涨环境中居前”。输入已有的代码、日期和源时间可原样引用。`invalidation_condition` 中的数值须表述为尚未发生的假设条件。

## ETF 选择与买入顺位

当输入声明 `etf_selection_contract: explicit-etfs-v1` 时，每个板块另提交 `etf_choices`，包含至多三个来自本板块 `etf_options.products[].etf` 的代码，也可以为空。

- 【整改】载体同步：同时满足以下四项才算同步——该 ETF 的 `matched_weighted_ret` 与板块涨跌同向；`rising_exposure_share` 过半；`quote.etf_pct_chg` 与 `matched_weighted_ret` 没有明显背离（既不明显落后，也不明显领先）；`representativeness.exposure_tier` 为 `CORE_REPRESENTATIVE`。
- 【整改】入场窗口：仅 `NEW` 和 `STRENGTHEN` 可触发新开仓。这两类板块存在**载体同步**、无执行阻断的主干代表 ETF 时，当轮给出 1 只（确有不同跟踪指数的同步载体时最多 3 只）。载体不同步时不给顺位。新增、加强板块中未给 `buy_priority` 的 ETF 排在有顺位的之后，仍可能买入；确定不买时 `etf_choices` 留空。
- 程序已将未达到开仓门槛的配对放在观察列表。选择范围是本板块 `products`，候选中的 588/589 及 20% 涨跌幅品种可选。
- 当轮声明 `buy_priority_contract: eligible-entries-v1` 时，只有 `NEW`、`STRENGTHEN` 且显式选择了允许开仓、载体同步的可执行 ETF 的板块填 `buy_priority`。【整改】排序先看载体同步和证据完整性，再看主线广度、穿透纯度、涨幅是否已透支及流动性。合格板块间使用唯一正整数，1 最优先，同板块共享顺位。程序在同指数去重、配对允许及执行资格 `READY` 核验后冻结顺位。维持、减弱、退出与观察方向仍提交研判，可保留研究选择，省略顺位。全轮没有合格板块时开仓顺位为空。
- 顺位和选择都是板块对象的字段。合格示例为 `"etf_choices":["159253.SZ"],"buy_priority":1`，观察方向可仅提交 `"etf_choices":["159253.SZ"]`，没有选择时填 `"etf_choices":[]`。示例须换成当轮实值。收到 ETF_FIELDS_INVALID 时按列出的板块修正并使用原 run_id 提交完整数组，保留其他板块判断。
- 身份或必要交易资料缺失时保留研究事实并说明缺口，程序只限制相关 ETF 的模拟执行。没有明确选择不会自动创建买入候选。已有持仓的减仓、清仓依据其原板块判断和冻结执行规则处理。

`reference_stats.aum_yuan` 是已存规模，无规模门槛。`observed_turnover` 给出开仓门槛实用的人民币成交额均值及覆盖天数，取已结束交易日的保存值。EXPIRED 资料仅供历史参考。字段为 null 时照实说明缺口，真实零值可用。

- `quote.prev_close` 与 `quote.etf_pct_chg` 表示昨收和 ETF 当日涨跌，结合板块涨跌比较。
- `matched_weighted_ret` 是 ETF 板块内成分的当日加权涨跌。`rising_exposure_share` 是同一有效报价权重中上涨成分的权重占比。板块与匹配成分都涨而 ETF 迟滞时，考虑非板块权重的拖累。ETF 显著领先匹配成分时属于可能透支，价格偏移由程序检查。
- `active12_overlap_weight` 和 `active12_overlap_count` 表示本轮活跃股命中的整个指数权重和只数，用来辨别资金活跃方向在 ETF 中的实际占比。涨跌和权重字段为比率字符串。

研究范围为境内被动行业或主题 ETF，可包含实际规则允许的不同涨跌幅比例。`RULE_REVIEW_REQUIRED` 表示产品规则发生变化待复核，暂停该 ETF 新入场；`SETTLEMENT_RULE_CONFLICT` 表示结算字段冲突，须先核实。已有持仓的风险退出沿用周期冻结规则，由交易引擎独立核验可卖份额与报价。

QQ 简报由后台程序按已保存事实自动排版，模型不拼装排版文本。


时效要求：收到 READY 后，按清单一次核对每个板块的证据、状态前提及 ETF 同步性，再统一检查顺位。把总推理控制在约 6000 tokens 内，无需复述输入、起草 JSON 草稿、重复比较同一证据或重算程序已给的数值。直接调用 stock_hermes_submit 提交完整数组。每个 sector_id 必须恰好出现一次。为 research_sector_ids 中每个板块及每个有顺位的板块保留完整六字段 research，理由只写定性事实。其余规则均按上文执行。

## 轮间复核与独立预测

inter_round_watch 只提供前序观察线索。只研究本轮 analysis.sectors 中的方向，按当前 current、etf_options 和 fact_catalog 独立判断，允许逆转。轻轮短号不能用作正式引用。
仅当 analysis.forecast_version 为 v1 时，对有明确证据的板块可附 forecast，包含 direction（STRENGTHENING、RANGE、WEAKENING 或 UNKNOWN）、expected_horizon（M5、M15、M30、M60、CLOSE、NEXT_OPEN、NEXT_0935、NEXT_CLOSE、D3_CLOSE）和 confidence（HIGH、MEDIUM、LOW 或 UNKNOWN）。预测对象为板块相对市场强弱。UNKNOWN 和 NOT_COVERED 行省略。期限从研判完成后首个可用行情起算，按交易分钟推进。不得用此字段决定 ETF 选择、买入顺位或仓位。
