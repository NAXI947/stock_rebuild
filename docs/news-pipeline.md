# 新闻窗口与板块新闻热度（新闻驱动改造 P2）

交易日由 OCTOP 专家「热点新闻研判」在 6 个固定窗口抓取和打分新闻，程序计算每个开盘啦板块的新闻热度。**P2 只记录和展示热度，研判、开仓顺位、下单和卖出都不读取这些数据。** 工作台「研判对比」页按热度分组比较候选 ETF 的 T+1 结果，供 P3 校准权重。总体规划和阶段状态见[改造计划说明书](plans/news-etf-plan.md)。

## 窗口与时序

| 窗口 | OCTOP 定时 | 发布期限 | 服务的轮次 | 开盘啦 | 妙想（系统自用） |
|---|---|---|---|---|---|
| N0 | 08:50 | 09:20 | 09:35 | 096 翻页 + 095 头条 + 097 热点文章 | 市场 1 次 + 热度前列板块 2 次 |
| N1 | 09:28 | 09:33 | 09:35 | 096 增量 + 097 | 热度前列板块 2 次 |
| N2 | 10:28 | 10:33 | 10:35 | 同上 | 2 次 |
| N3 | 12:58 | 13:03 | 13:05 | 同上（含午间） | 2 次 |
| N4 | 13:58 | 14:03 | 14:05 | 同上 | 2 次 |
| N5 | 14:23 | 14:28 | 14:30 | 同上 | 2 次 |

- 服务端在计划时刻前 5 分钟至发布期限之间接受 `stock_news_prepare(window)`，按交易日 + 窗口去重。非交易日返回 `SKIPPED/NON_TRADING_DAY`，窗口外返回 `SKIPPED/OUTSIDE_NEWS_WINDOW`。
- 每个窗口抓取「上一个已采集窗口的截止时刻」之后的新闻；当天第一个窗口从上一交易日 15:00 起抓。
- 采集在 worker 的新闻线程里运行（独立线程、自己的 OCTOP 桥接连接和数据库锁），不占行情、交易和回测的容量。采集时限 N0 为 100 秒，其他窗口 40 秒；妙想单次 20 秒，剩余时间不足时跳过。
- 发布期限前没有打分完的窗口，由 worker 按程序结果发布（`PROGRAM_ONLY`，`error=NEWS_UNSCORED`），未打分的条目不计入热度。期限后提交的打分不再接受。

## 数据来源与预筛

| 来源 | 接口 | 说明 |
|---|---|---|
| 开盘啦 096 | `PCNewsFlash.GetList`，`st=100`、`Index` 翻页 | 主数据源（财联社快讯）。从最新往回翻，翻到窗口起点为止，最多 12 页 |
| 开盘啦 095 | 头条 | 只在 N0 抓 |
| 开盘啦 097 | 明天炒什么（列表） | 标题和 `HotVal`，每个窗口 1 次请求 |
| 开盘啦 099 | 明天炒什么·文章内容（`Topic.InfoGet`，参数 `ID`） | 每个窗口给热度最高的至多 3 篇新文章补正文；文章带 `ZSCode` 时按板块代码直连 |
| 妙想 | 经 OCTOP 桥接的 `mx` 通道 | 按板块查询；每日硬上限 40 次，计数持久保存在 `mx_daily_usage`；当天无成功且失败 3 次后当日停用 |

098「利好个股」已确认不用，链接文件已删除。

**预筛（不调用模型）：** 按条目 ID 去重，再按标题 + 正文前 50 字去重；不带个股和板块、正文短于 120 字、符合「××期货/指数/汇率 涨跌」格式的行情播报丢弃；带个股或板块代码、或命中政策与产业关键词的保留，其余丢弃。095、097 和妙想条目全部保留。

**板块对应（程序）：** 条目里 `80xxxx` 格式的代码直接对应 `kaipanla:80xxxx`（`DIRECT`）；只带个股时，按最近一份覆盖 100 个以上板块的 046 成员页反查，取命中个股最多、强度排名靠前的 2 个板块（`STOCK`）；妙想条目带查询板块（`QUERY`）。专家可从本条候选或窗口目录 `catalog`（候选板块 + 041 强度排名前列，至少 60 个）里补充，最多 3 个（`AI`）。程序直连的板块始终保留。

## 打分契约 `news-score-v1`

READY 回执给出 `items`（每个 part 最多 150 条）、`catalog` 和 `instructions`。专家每个 part 调用一次 `stock_news_submit(window_id, part, scores)`，`scores` 为 JSON 数组字符串：

```json
{"i":12,"p":"+","s":4,"n":"F","h":"D","e":"IND","sec":["kaipanla:801001"],"r":"一句不含数字的理由"}
```

`p` 正负面（`+`/`-`/`0`），`s` 力度 1–5，`n` 新旧（F 首发 / U 跟进 / S 旧闻），`h` 周期（I/D/W），`e` 事件类型（POL/IND/COM/ORD/PRC/TEC/MAC/OTH）。字段不合格的条目记为驳回，缺失的记为未打分；不在候选或目录里的板块 ID 删除并计数。评分标准见[新闻专家技能](../skills/news-event-scorer/SKILL.md)。

## 热度公式 `news-heat-v1`

```
heat_pos(板块) = Σ w_rel × s × w_nov × 0.5^(Δt / 120)    （只累计 p = +）
heat_neg(板块) 同上，只累计 p = -
```

| 参数 | 值 |
|---|---|
| `w_rel` | DIRECT 1.0；STOCK 0.6；QUERY 0.6；AI 0.4 |
| `w_nov` | F 1.0；U 0.6；S 0.1 |
| `Δt` | 发布时刻到窗口截止时刻的**交易分钟**（09:30–11:30、13:00–15:00）。盘前和隔夜新闻按 09:30 计，午间新闻按 13:00 计 |
| 097 热点文章 | 再乘 `min(1, log10(HotVal) / 5)` |

范围：当天各窗口已打分的条目（上一交易日 15:00 之后发布）。每个窗口发布一份快照，写入 `sector_news_heat`：`heat_pos`、`heat_neg`、`heat_rank`（按 `heat_pos` 排名）、`heat_change`（较当天上一份快照）、条目数和贡献最大的 5 条新闻。改参数时新建版本号。

## 存放与清理

| 位置 | 内容 |
|---|---|
| `supplier_market_batches` | 开盘啦 095/096/097/099 原始页（`provider=kaipanla`，`scope.purpose=news`）；妙想原始结果（`provider=octop`，`endpoint=mx-news`） |
| `news_windows` | 每个窗口一行：状态、起止时刻、期限、part 进度、打分方式、采集统计、READY 载荷 |
| `news_items` | 预筛后的条目：来源、发布时间、标题、正文（≤ 600 字）、个股、程序候选板块 |
| `news_scores` | 每条一份打分（或未打分 / 驳回），带契约版本 |
| `sector_news_heat` | 每个窗口的板块热度快照 |
| `mx_daily_usage` | 系统自用妙想的每日次数 |

worker 新闻线程每天 15:30 后清理一次：删除 180 天前的窗口（级联删除条目、打分和热度）、妙想计数，以及 180 天前的新闻原始页。其他供应商数据和候选记录不受影响，继续长期保留。

## 时效评估（P2 观察期 5 个交易日）

工作台「运行状态」页的「新闻窗口」表逐窗口列出：抓取数、入选数、打分数、能对应到板块的比例、096 翻页数、最新一条距截止的分钟数、CID 断档率、妙想成功次数和异常。说明：

- 096 的 `CID` 与其他内容共用编号，正常就有约 11% 的空号（12-04 实测），断档率只作参考；抓取完整性看 `reached_since`（是否翻到窗口起点）。
- 「运行状态」页的「新闻时效」表按最近 30 天计算两项指标：
  - **新闻领先价格**：板块热度跳升（较上一窗口升 ≥ 3，或首次进入前 10 且热度 ≥ 3）后，下一轮研判时板块涨幅仍不到 1%、当天后续轮次涨到 1% 以上，记为领先；第一轮已涨 1% 以上记为价格先动；全天未到 1% 记为未跟涨。领先比例 = 领先 /（领先 + 价格先动）。低于 30% 时，P3/P4 的新闻分权重从 0.20 降到 0.10。
  - **盘前批价值**：N0 热度前 10 的板块，在当日最后一轮所有已观测板块中的平均涨幅分位和收涨占比。板块涨幅取各轮报告的 `market_evidence`。

## 配置与运维

- 开盘啦链接：执行服务器 `automation/feed/kaipanla/095_headlines.json`、`096_news.json`、`097_topics.json`、`099_topic-article.json`，权限 600，属主 10001。worker 只在 096 文件存在、正式采集开启的 LIVE 环境启动新闻线程。
- OCTOP：`tools/configure_octop_news.py --apply` 创建或更新专家「热点新闻研判」（标记 `stock-v4-news-windows-v1`，模型 `magpie_tel/trae-cn/deepseek-v4.1-flash-max`（2026-12-10 前为 `octop新闻分析/deepseek-v4.1-flash`），输入上限 128,000、输出上限 16,000），给该模型写入 `reasoning_config`（`default_mode=disabled`，`adapter=thinking`），并创建 6 个**停用**的定时任务；全部读回核验。`--enable-cron` 单独启用。
- 守卫：`deploy/octop_native_guard.py` 识别「执行热点新闻研判 N0–N5」，只放行三个新闻工具，每个窗口最多 8 次模型调用，以本窗口的 `PUBLISHED` 或服务端 `SKIPPED` 回执为完成条件。
- QQ 告警：开盘啦 096 整窗抓取失败（`NEWS_SOURCE_DOWN`）或窗口失败（`NEWS_WINDOW_FAILED`）时，各类每天最多 1 条状态通知，不含新闻正文；未打分的窗口只在工作台显示。
- 接口：`GET /api/v2/workspace/news-windows?start=&end=&day=&window=`。

## 代码与测试

[采集与预筛](../modules/strategy_hermes/stage2/news_collect.py) · [窗口、打分与热度](../modules/strategy_hermes/stage2/news_rounds.py) · [迁移 0027](../modules/strategy_hermes/stage2/migrations/0027.sql) · [MCP 工具](../modules/strategy_hermes/native_mcp.py) · [守卫](../deploy/octop_native_guard.py) · [OCTOP 配置](../tools/configure_octop_news.py)

```bash
python -B -m unittest discover -s tests -p test_news_pipeline.py -v
python3 -B tools/configure_octop_news.py            # 打印无凭据计划
```

## 新闻发现板块（F3，开关 `STOCK_NEWS_DISCOVERY`）

研判轮次准备时，读取当天报告截点前最近一个已发布窗口的热度前 20，挑出价格发现未选中、当天有板块行情、正向热度 ≥ 3 的板块，至多 4 个：

| 模式 | 行为 |
|---|---|
| `shadow`（默认） | 只把候选写进报告 `input_meta.octop.discovery.news_led`，研判输入不变 |
| `on` | 把候选加入当轮研判板块（`market-discovery-v3`），AI 和规则引擎都会看到 |
| `off` | 不读新闻 |

在发布用的自动化设置文件里加一行 `STOCK_NEWS_DISCOVERY=on` 并重新发布即可切换，回退改回 `shadow`。新闻读取失败只记录原因，不影响轮次。「研判对比」页的「新闻时效」表显示记录了候选的轮次数。
