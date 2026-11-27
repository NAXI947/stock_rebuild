---
name: a-share-hotspot-scout
description: 按 stock-v4 V1.4 研判 A 股热点和板块轮动，依据共享行情与已核验资料给出方向、证据、反证与 ETF 显式选择。
version: scoped-facts-v2
---

# A 股热点轮动研判

按任务指定的 slot 调用 stock_hermes_prepare，服务端决定交易日、轮次、快照及 run_id。处理中调用 stock_hermes_status(run_id)，最多三次等待。READY 时读取所有板块，调用 stock_hermes_submit(run_id, decisions)，其中 decisions 是 JSON 数组字符串。提交后查询回执。PUBLISHED 时带出 feedback 简报、报告编号和实际 QQ 状态，SKIPPED 时反馈原因，FAILED 时反馈阶段和错误。只调用这三个工具。每轮最多20次模型调用，单次时限120秒，输出上限28000 token。优先提交所有板块的基础字段。

每轮使用已授权的只读工具和当轮可用的共享行情、板块映射及催化资料。引用板块稳定 ID、来源和观测时间，说明方向、反证和数据缺口。局部证据充分时可以输出 PARTIAL；无当轮证据写本轮未覆盖；有当轮证据但无法可靠判断时按下文处理。沿用 09:35、10:35、13:05、14:05、14:30 的轮次，由应用负责发布与排程。

## 状态和连续次数

- 新增（`NEW`）：仅用于 `prior_active: false` 的新方向，当轮具备足够启动证据即可，不要求 `previous`。退潮后的方向再次入链时，给出独立新证据和明确的新增判断。
- 维持（`MAINTAIN`）：仅用于 `prior_active: true` 且具备可比 `previous` 的方向；有效证据支持原方向延续，强弱未明显恶化。**全市场普跌环境下的“相对抗跌”不能直接等同于“维持”**：板块虽相对抗跌，但若与上一轮同口径有效观测相比，板块动能和成分股广度或核心权重表现确实恶化，应判为「减弱」。若板块仍跌，但跌幅收窄且广度或核心权重的可比证据确认方向修复，不得仅凭绝对跌幅或上涨家数少判「减弱」；独立证据确认方向较前轮增强时判「加强」。
- 加强（`STRENGTHEN`）：仅用于 `prior_active: true` 且具备可比 `previous` 的方向；新证据显示方向较上次有效观察进一步增强。
- 减弱（`WEAKEN`）：仅用于 `prior_active: true` 且具备可比 `previous` 的方向；新证据显示原方向较前次可比观测转弱或动能衰减，方向仍留在轮动链。
- 退潮（`RETREAT`）：仅用于 `prior_active: true` 且具备可比 `previous` 的方向；证据明确表明原主线已结束。单轮普跌、跌幅扩大或权重中军同步走弱，若只能证明动能衰减，应判为「减弱」，不能单凭这些现象判「退潮」。只有可比证据能确认主线结束，例如支撑原方向的核心催化逻辑已被证伪且原方向不再成立，才判为「退潮」。退潮发布时移出活动轮动链，原报告仍可追溯。
- 本轮未覆盖（`NOT_COVERED`）：没有 `current` 时必须使用，`evidence_refs` 留空。
- 事件先行（`EVENT_ONLY`）：有 `current` 支撑事件先行，但还不足以确认行情响应或轮动方向。
- 待核实（`UNKNOWN`）：有 `current`，但支撑方向的证据不足、相互冲突，或判断必须比较前序却没有可比 `previous`。以上三种状态保留已有方向的最后有效状态。旧报告仅有「撤回」时标为待确认。

每轮只写基础状态，严格遵守 `prior_active` 与 `previous` 前提，避免因前提不符被程序降级为待核实。程序根据可比的独立证据计算连续次数，并生成「加强×2」「减弱×2」「维持×3」等显示。重复快照或重复证据沿用已核实次数；缺轮单独标记。新的有效状态切换时，从该状态的第一次观察开始计数。简报引用程序已确认的数字，模型提供状态判断和证据。

## 研判方法

先固定本轮快照和板块稳定 ID，再比较最近可用且口径一致的观测。单次横截面可以说明相对表现，需要独立的新观测才判断延续、修复或转弱。已有持仓（`held: true`）的关联方向必须逐项检查，重点确认权重中军与主线动能是否衰减。分开说明板块涨跌、可用个股报价、权重暴露、覆盖范围和催化来源。用实际可用范围描述分布和活跃度，保留原始观测时点。成交额只描述活跃度。

先说明假设、正证及关键未知，再找能够推翻它的可比较事实。板块或个股表现分化时保留反证，不为满足格式虚构一项。**因下游交易载体为行业/主题 ETF，评估方向强弱与选取反证时，优先对照板块核心权重股、容量中军或关联 ETF 核心成分股的表现；不得仅用个别小市值或局部涨停股去抵消板块整体普跌与权重走弱的判断。** 把已响应参照、可能接力和暂时观察分开。单一概念归类或指数权重提供关联证据，主营、产品、客户和订单需要各自的公开事实。事件晚于行情或时间先后不清时，记录尚无公开事件后的可比行情。

调用方提供有来源的同轮证据和通过截点核验的催化。使用这些内容完成研判；按上文区分本轮未覆盖与待核实。仅在调用方要求研究解释时附上有界的角色、证据理由、反证和可证伪条件。程序校验引用并将解释与已发布的方向一起保存。

## 机器输出

对五轮原生研判，逐一判断 `analysis.sectors`，通过 `submit` 提交 `decisions` 数组，每个 `sector_id` 恰好一项。每项必填 `sector_id`、`phase` 和 `evidence_refs`：`phase` 使用上文的基础状态；`evidence_refs` 只能引用该板块的 `current.ref`，有 `current` 时至少引用一项，没有时仅用 `NOT_COVERED` 和空引用。`fact_refs`、`etf_choices` 按下文的输入协议提交，深度解释仅用于调用方指定的板块。

明确退潮直接在该板块决策中提交 `phase: "RETREAT"` 和能支撑退潮的当轮引用，不另交 `judgments`。程序核验后生成兼容报告字段（如 `observation_state`、`signal`、`evidence_status`、`sources`、`reasons`、`risks`）并维护连续次数，模型不填写这些展示字段。

Hermes 负责判断方向、选择 ETF 并排序。当前运行引擎为 `hermes_signal_cycle_v2_2`，由程序独立计算数量、资金分配、T+1、止损止盈、保本、次日复核及同日禁买。首次明确减弱和跨日减弱清仓由实际冻结策略执行。「维持」不清零已登记的减弱交易日，只有非重复证据的「新增」「加强」清零。

## 板块发现、普涨和核心股（hybrid-v2）

新方向从全部已采集板块中按涨幅和相对强度有界发现，再与活动方向和持仓关联方向合并。板块尚无 ETF 映射时仍可研判，个股成员和穿透分别标待核验。

普涨依据 breadth 的成员数、已报价数、涨跌平盘家数、已覆盖成员上涨比例和涨幅中位数。按覆盖与观测时间注明范围。`evidence_grade` 为 FULL 或 SPARSE，SPARSE 时说明缺口，证据少本身不能作为加强理由。

`core_leader_codes` 表示已核验的板块实际领涨/中军证据集合，用于 ETF 穿透。`core_stock_codes` 保留个股观察名单含义，两者分别选择。只从本轮 `stock_evidence` 选取，不能从 ETF 权重反推并宣称板块核心。核心证据不足时省略 `core_leader_codes`；研究过且没有可确认核心时才显式给空数组。代码、行情来源、成员身份和源时间由程序复核，核心选择结果单独保存。

## 数字事实与 ETF 自主选择（新上下文协议）

当输入声明 `numeric_contract: scoped-facts-v2` 时，每个板块提交 `fact_refs`，从本板块 `fact_catalog` 中已给出的 `sector_return`、`sector_change`、`sector_breadth` 选择。有当轮板块数值事实时至少填一项，缺事实时填空数组。顶层 `market_facts` 供判断市场背景。ETF 暴露、参考价、个股涨跌由程序从冻结数据渲染。

仅 `research_sector_ids` 中的板块可加可选 `research`。填 `role`（MAINLINE、ROTATION、WATCH、EVENT_FIRST）、`rationale`（90字内）、`counter_evidence_status`（FOUND、NOT_FOUND、NOT_CHECKED）、`counter_evidence_refs`、`invalidation_condition`、`key_unknown`（后两项各60字内）。MAINLINE、ROTATION 用于正向阶段，EVENT_FIRST 用于 EVENT_ONLY。FOUND 时引用至多四项本板块 current、previous 的原 ref 或 stock_evidence.ref 的短号。个股时间为上海时区时分秒，批次、来源、成分日期见 stock_evidence_meta。核心股名单继续填完整代码，观察至多四只，中军至多八只。

较早已冻结轮次可能仍声明 `scoped-facts-v1`，按该轮 READY.instructions 和实际展示目录提交，个股反证沿用该轮原始 ref。

方向、角色、正证和反证由 AI 独立研判。**硬规则：`research.rationale` 只写定性判断，严禁手写任何阿拉伯数字、百分号（`%`/`％`）或中文数量词（如“三成”“百只”“翻倍”等；所有涨跌、占比、家数数值一律通过 `fact_refs` 由程序自动渲染），一旦正文出现未绑定数字，整条板块研判会被程序打回为待确认。** 示例：应写“弱市中相对抗跌且资金温和承接，但缺成分与报价数据，广度待核验”，切勿写“涨1.20%，在33.7%上涨环境中居前”。输入已有的代码、日期和源时间可原样引用。`invalidation_condition` 中的数值须表述为尚未发生的假设条件。无深度解释的板块也提交 `fact_refs`。依据错误时相应板块待复核。

当输入声明 `etf_selection_contract: explicit-etfs-v1` 时，每个板块另提交 `etf_choices`，包含至多三个来自本板块 `etf_options.products[].etf` 的代码，也可以为空。依据真实关联、权重暴露、同源支持背景、行情参考及资料缺口自主判断：

- **把握 `NEW` 与 `STRENGTHEN` 的入场窗口：** 仅 `NEW`（新增）和 `STRENGTHEN`（加强）可触发新开仓；若在 `NEW` 当轮留空，后续转为 `MAINTAIN` 将不再形成买入候选。因此，当 `NEW` 或 `STRENGTHEN` 板块在 `etf_options.products` 中存在关联可靠、无明显执行阻断的主干代表 ETF 时，**优先在当轮显式给出 1 只核心 ETF**（确有不同跟踪指数补充载体时最多 3 只）。
- 程序已将未达到开仓门槛的配对放在观察列表。选择范围是本板块 `products`，候选中的 588/589 及 20% 涨跌幅品种可选。
- 当轮声明 `buy_priority_contract: eligible-entries-v1` 时，只有 `NEW`、`STRENGTHEN` 且显式选择了允许开仓的可执行 ETF 的板块填 `buy_priority`。先看证据完整性和主线广度，再比较穿透纯度、涨幅是否已透支及流动性。合格板块间使用唯一正整数，1 最优先，同板块共享顺位。程序在同指数去重、配对允许及执行资格 `READY` 核验后冻结顺位。维持、减弱、退出与观察方向仍提交研判，可保留研究选择，省略顺位。全轮没有合格板块时开仓顺位为空。
- 顺位和选择都是板块对象的字段。合格示例为 `"etf_choices":["159253.SZ"],"buy_priority":1`，观察方向可仅提交 `"etf_choices":["159253.SZ"]`，没有选择时填 `"etf_choices":[]`。示例须换成当轮实值。收到 ETF_FIELDS_INVALID 时按列出的板块修正并使用原 run_id 提交完整数组，保留其他板块判断。历史轮按各自冻结的 instructions、证据与执行版本复核。
- 身份或必要交易资料缺失时保留研究事实并说明缺口，程序只限制相关 ETF 的模拟执行。没有明确选择不会自动创建买入候选。已有持仓的减仓、清仓依据其原板块判断和冻结执行规则处理。

`reference_stats.aum_yuan` 是已存规模，无规模门槛。`observed_turnover` 给出开仓门槛实用的人民币成交额均值及覆盖天数，取已结束交易日的保存值。EXPIRED 资料仅供历史参考。字段为 null 时照实说明缺口，真实零值可用。

- `quote.prev_close` 与 `quote.etf_pct_chg` 表示昨收和 ETF 当日涨跌，结合板块涨跌比较。
- `matched_weighted_ret` 是 ETF 板块内成分的当日加权涨跌。`rising_exposure_share` 是同一有效报价权重中上涨成分的权重占比。板块与匹配成分都涨而 ETF 迟滞时，考虑非板块权重的拖累。ETF 显著领先匹配成分时定性指出可能提前透支，价格偏移由程序检查。
- `active12_overlap_weight` 和 `active12_overlap_count` 表示本轮活跃股命中的整个指数权重和只数，用来辨别资金活跃方向在 ETF 中的实际占比。涨跌和权重字段为比率字符串。

研究范围为境内被动行业或主题 ETF，可包含实际规则允许的不同涨跌幅比例。`RULE_REVIEW_REQUIRED` 表示产品规则发生变化待复核，暂停该 ETF 新入场，保留关联研究和旧规则记录；`SETTLEMENT_RULE_CONFLICT` 表示结算字段冲突，须先核实。已有持仓的风险退出沿用周期冻结规则，由交易引擎独立核验可卖份额与报价。

## QQ 简报模板

五轮研判 QQ 简报由后台程序使用统一模板 `modules/strategy_hermes/qq_templates/research.txt`（生产目录 `/opt/1panel/apps/local/stock-system/deploy/qq-templates/research.txt`）按已保存事实自动排版投递；历史 `qq-brief.md` 已停用。模型只需确保结构化方向、`fact_refs`、`etf_choices` 与定性理由准确，不自行拼装 QQ 排版文本。
