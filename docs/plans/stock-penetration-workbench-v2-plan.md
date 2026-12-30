# 个股穿透交易工作台开发方案 v2.0（审阅修订版）

2026 年 12 月 30 日　开发方案 v2.0　适用基线 `e982cff05b4a`

> 关联文档：[原整改计划 v1.0](stock-penetration-redesign-plan.md) · 审阅稿 `stock-penetration-workbench-review.md`
> 本文档在 v1.0 草案与产品审阅稿的基础上，结合现网前后端代码、双账户引擎（`dual-v1.1`）、模块开关约束与 CI UI 测试契约完成交叉核对，形成可直接进入五阶段开发的工程实施方案。本文阶段仅输出开发方案，现行代码、表结构与发单配置保持原状。

---

## 一、审阅稿核查结论与修订决议

### 1. 完整采纳的 3 项关键架构改进

1. **单选账户主视角与账本严格隔离**：`PURE` 与 `FUSED` 各持独立 50,000 元账本（`stk_dual_accounts`）。首屏单选一个账户呈现总权益、可用/冻结资金、盈亏与持仓，双账户并排对比归入「策略验证」页签；未入账候选股仅显示成熟后的回放收益率，隐藏假设盈亏金额，保证所有金额均源自当前账户真实账本。
2. **「策略评价 — 账户资格 — 委托执行」三维正交状态**：每只穿透标的拆分为三列独立状态，彻底消除旧版单一状态码把选股结论、账户席位限制与盘口撮合结果混为一谈的问题。
3. **同股多母基主来源冻结与同股人工混仓归属核对**：下单时冻结主来源母基，成交金额只归属主来源；其余关联命中母基仅显示跳转链接，不参与求和。实盘阶段按「账户 + 证券 + 成交来源」拆分策略仓、人工隔离仓与待核仓，解决仅凭代码白名单无法核对同股混仓的问题。

### 2. 对照现网代码核查出的 8 项问题与 v2 修正方案

| 编号 | 审阅稿问题与代码根因 | v2.0 工程修正方案 |
| --- | --- | --- |
| **1** | **图表过度折叠与纯表化，偏离“尽量用图表表示”诉求**：审阅稿将《账户权益与盈亏走势》放在页尾默认收起（`[展开]`），将图 B 改为纯文字表，将图 C 移入第 4 页签，导致首屏几乎没有可视化图表。 | ① **图表 A（日净盈亏柱 + 累计净盈亏线 + 底部机会数圆点轨）置于四页签上方默认展开**，采用 190px 紧凑高度并支持手动 `[收起走势]`；② 「今日机会」保留母 ETF 分组容器（避免交叉连线），在每只个股行内**内嵌原生 SVG 0 轴双向水平收益条 + 母 ETF 同期基准刻度竖线**；③ 「当前持仓」在「距保护线」列内嵌迷你风险距离进度条。 |
| **2** | **现行 `stk_dual_events` 与盘中监控帧缺母 ETF 实时报价，无法精确计算盘中配对 `etf_ret`**：`modules/stock_penetration/dual_account.py::match()`（第 129–175 行）成交事件未记录母 ETF 报价；`dual_service.py::tick()`（第 150–161 行）在无新报告的监控帧（`monitor:*`）中 `etfs` 集合为空，平仓时刻未取母 ETF 报价。 | ① 在 `dual_service.py::tick()` 中将持仓关联的主母基 `{p["etf"] for a in accounts.values() for p in a["positions"].values() if p.get("etf")}` 并入 `etfs` 复用集合（复用既有 ETF 实时源，零新增接口），在 `match()` 产出的 `FILL`/`PARTIAL` 事件中追加 `etf`、`etf_price`、`etf_quote_at`；② 历史存量周期优先按成交时刻匹配本地 `supplier_etf_quote_observations` / `v22_quotes` 快照，无盘中快照时降级取 `supplier_daily_bars` 日线基准并显式标注 `日线基准`；仍无行情时从跑赢比例分母剔除并列出缺口数。 |
| **3** | **双账户 `p["invested"]` 与 `p["cost"]` 含费口径不同，且无持久化 `position_cycle_id`**：`dual_account.py` 第 147–167 行中，`p["invested"]` 为含买费剩余总成本（部分卖出按 `money(invested * qty / p_qty)` 扣减，清仓直接 `del a["positions"][code]`），`p["cost"]` 为不含买费成交均价（专供 `compute_protection_line` 算保护线 `stop`）。若按 `last * qty - cost * qty` 计算浮盈，会漏扣买费并在清仓瞬间造成盈亏跳变。 | ① 强制规定持仓浮盈公式 `unrealized_pnl = money(last * qty) - invested`，确保 `周期净盈亏 = cycle_realized + unrealized_pnl` 在部分卖出与清仓前后严格守恒；`p["cost"]` 仅展示为“不含费成交均价（保护线基准）”；② 验证期在 `board_view.py` 按 `(account_id, code)` 依 `(occurred_at, seq)` 对 `stk_dual_events` 做确定性 FIFO `0 → 持仓 → 0` 归并，派生幂等 `position_cycle_id = f"{experiment}:{track}:{code}:{first_entry_order}"`；实盘阶段建表时显式落库该字段。 |
| **4** | **`stock_dual` 在 `off / observe`、实验首日或 `REPLAY` 模式下缺少账本，强制选户与前一日收盘基准易空屏**：`module_policies.py` 允许 `off / observe / paper / drain` 四态，`observe` 只写 `stk_dual_frames` 不写 `stk_dual_accounts`，`REPLAY` 无双账户数据；新实验首日（`setup.start`）在 `stk_dual_daily` 中不存在前一日收盘行。 | ① 取消首次进入的阻断式选户弹窗，**默认选中 `FUSED` 并用 `localStorage` 记忆选择**，页头常驻 `[FUSED 融合榜 | PURE 纯分榜]` 一键切换；② 当 `dual.mode` 为 `off / observe`、账户未初始化或处于 `REPLAY` 模式时，自动切至「今日机会 / 策略验证」，账户 KPI 卡优雅展示 `未建账（仅观察）`；③ 期初权益基准：仅当 `起始日 == setup.start` 且无更早日结行时取初始本金 `50,000.00` 元；建账日之后任一日缺前一日 `closed=true` 快照或含 `stale` 持仓时，标 `待复核估值` 并在走势图断线，禁止填 0。 |
| **5** | **“双榜共识”未锚定 `summary.reference` 与 `summary.leaders`**：`dual_account.py` 第 282–333 行每帧同时产出 `summary.reference`（空账户同资金首个合格可买候选，`PURE_eligible == 1` 且 `FUSED_eligible == 1`）和 `summary.leaders`（扣除各自旧仓位与板块占位后的实际首单）。若用 `leaders` 判共识，会因旧持仓占席而误伤当日客观共识。 | 明确字段锚点：**「双榜共识」严格定义为同一实验、同一决策帧 `summary.reference.PURE == summary.reference.FUSED == code`**；同日跨帧或跨轮次分别进入 `reference` 另标「日内两榜入选」；账户因已有持仓或同板块占位无法下单由第二列「当前账户买入资格」独立呈现。 |
| **6** | **侧栏命名受 CI 硬断言约束，且与《个股交易规则追踪》存在职责重叠**：`web/index.html` 侧栏名 `个股穿透验证` 受 `tests/test_stock_penetration_ui.mjs` 与 `CLAUDE.md` 约束；同文件的 `renderStockRuleTracking` 已覆盖 18 项风控规则归因与 60 日配对检验。 | 验证期保留侧栏菜单名 `个股穿透验证`（`data-page="stock-penetration"`），页内主标题保持 `个股穿透验证`、眉标升级为 `个股穿透 · 交易工作台`（阶段 5 实盘放行时再连同 `CLAUDE.md` 与测试同步更名）；「策略验证」页签聚焦双户并排对比与图表 C 四轨成熟样本对比，底部提供跳转《个股交易规则追踪》入口，避免重复建设 18 项规则表。 |
| **7** | **有状态 `snapshot_id` 缓存与只读无状态 Web 层及 `temp_manager` 约束冲突**：`CLAUDE.md` 要求 GET 只读无副作用，且临时文件统一经 `temp_manager` 进入 `APP_TMP_ROOT`、低磁盘优先暂停导出。 | 改为**无状态确定性水位锚点 `watermark.as_of`**：`/board` 在单个 `REPEATABLE READ, READ ONLY` 事务中返回 `watermark: {as_of, dual_revision, pen_revision, quote_time, ledger_time}`；`/export` 接收该 `as_of` 对不可变帧/事件做 `<= as_of` 过滤，零服务端缓存即可保证导出与页面逐行一致；`.xlsx` 构建优先走内存 `BytesIO`（超阈值走 `temp_manager`），低磁盘返回 `503 LOW_DISK_EXPORT_PAUSED`。 |
| **8** | **共用前端文件 `web/stock-penetration.js` 存在 CI 契约耦合**：该文件同时承载 `renderStockPenetration` 与 `renderStockRuleTracking`，`tests/test_stock_penetration_ui.mjs`（533 行）依赖 `window.ruleEventPage`、`srtCsvDownload`、`dualPanel(..., true)` 与现有 `data-testid`。 | 重构时将新工作台逻辑模块化，完整保留 `renderStockRuleTracking` 依赖的全部共享函数不变，保留顶层核心 `data-testid`（`sp-conclusion`、`sp-badge`、`sp-kpis`、`sp-caliber`、`sp-alerts`），在阶段 2 同一提交内同步更新 `renderStockPenetration` 对应的旧版断言并补充新工作台回归用例。 |

### 3. 五项产品决策定稿表

| 决策项 | v2.0 定稿方案 | 生效阶段 |
| --- | --- | --- |
| 首屏默认页签 | 验证期默认 `今日机会`，实盘期默认 `当前持仓` | 阶段 2 / 阶段 5 |
| 模拟账户展示方式 | `PURE`、`FUSED` 单选切换；默认选中 `FUSED` 并以 `localStorage` 记忆上次选择，取消阻断式首次弹窗；双榜对比归入 `策略验证` | 阶段 2 |
| 双榜共识定义 | 严格按同实验、同决策帧 `summary.reference.PURE == summary.reference.FUSED == code` 判定；跨帧同日命中标 `日内两榜入选` | 阶段 1 |
| 未买入股票展示 | 显示拦截/等待原因，成熟后展示回放净收益率（附 `模拟回放` 标记），隐藏假设盈亏金额 | 阶段 2 |
| 实盘跟随策略 | 默认仅观察；阶段 5 上线前单独审批冻结唯一执行策略、版本与资金范围，前端切换查看账户不影响后端发单策略 | 阶段 5 |

---

## 二、工作台页面布局与图形化规范

### 1. 四层视觉线框图

```text
┌────────────────────────────────────────────────────────────────────────────────┐
│ [第1层] 个股穿透 · 交易工作台                                                    │
│ 个股穿透验证  [模拟验证] [FUSED融合榜|PURE纯分榜]  dual-v1.1 · 门限v1             │
│ 行情 14:35:05 · 账本 14:35:06             [近5日|近20日|自定义] [导出▾] [刷新]   │
├──────────────────┬──────────────────┬──────────────────┬───────────────────────┤
│ [第2层]          │                  │                  │                       │
│ 账户总权益(元)    │ 今日净盈亏(元)    │ 区间净盈亏(元)    │ 当前仓位              │
│ 51,420.50        │ +320.00          │ +1,420.50        │ 36.00%  ████░░░░      │
│ 可用 32,000      │ 今日 +0.63%      │ 区间 +2.84%      │ 持仓 2 只 · 在途 0 笔 │
│ 冻结 0.00        │ 12-30 盘中       │ 截至 14:35:06    │ 今日机会 3 只         │
├──────────────────┴──────────────────┴──────────────────┴───────────────────────┤
│ [按需告警条 - 无异常且检查完成时隐藏]                                            │
│ ⚠ 待处理 2 项：持仓行情过期 1 只 · 委托超时 1 笔                 [定位处理]      │
├────────────────────────────────────────────────────────────────────────────────┤
│ [第3层-上] 图表 A：账户日盈亏与机会走势 (默认展开 · 高190px)  [金额|收益率][收起]│
│   盈利柱(红) / 亏损柱(绿) + 累计净盈亏折线 (缺快照断线 · 0盈亏画点)              │
│   ── 机会数轨道 ──  ●3   ●1   ○0(无入选)   ●2   ●4   ◌(数据未齐)                │
│   (点击盈亏柱切换当日权益/成交；点击机会圆点跳转「机会 · YYYY-MM-DD」)            │
├────────────────────────────────────────────────────────────────────────────────┤
│ [第3层-下] 页签: [当前持仓] [今日机会(默认-验证期)] [成交记录] [策略验证]         │
│                                                                                │
│ ▶ 页签「当前持仓」（风险优先排序，含迷你保护线距离条）                            │
│   股票简称/代码   建仓主母基   持有/可卖  成本(均价)/现价  含费浮盈/比例  距保护线  状态 │
│   └ 展开：本周期已实现 · 周期总净盈亏 · 保护线/峰值/版本 · 在途委托 · 归属/依据   │
│                                                                                │
│ ▶ 页签「今日机会」（按母 ETF 分组 + 行内双向盈亏/回放条 + 三维状态）              │
│   [★ 仅双榜共识] [展开普通拦截(N)]   当前日期: 2026-12-30 [回到今日]              │
│   ┌─ 半导体ETF (512480.SH · 半导体 · 母基同期 +1.10%) ───────────────────────┐ │
│   │ 中芯国际 688981.SH [科创] | ★双榜共识 | 可买 | 已成300/500余撤            │ │
│   │   盈亏条:  0 ──██████▏(竖线=母基+1.10%)  +535.50元 (+3.57%) [展开依据]    │ │
│   │ 北方华创 002371.SZ [主板] | 单榜(融合) | 资金不足 | 未委托                 │ │
│   │   回放条:  0 ──███▏    (竖线=母基+1.10%)  回放 +1.40% [模拟回放]          │ │
│   └──────────────────────────────────────────────────────────────────────────┘ │
│   ┌─ 芯片ETF (159995.SZ · 半导体) ───────────────────────────────────────────┐ │
│   │ ↳ 中芯国际：已归入主母基 半导体ETF (512480.SH)，不重复计额 [定位]          │ │
│   └──────────────────────────────────────────────────────────────────────────┘ │
│                                                                                │
│ ▶ 页签「成交记录」：已清仓 FIFO 周期汇总(近20日|全部) + 委托/成交/费用核销明细    │
│ ▶ 页签「策略验证」：PURE vs FUSED 并排对比 + 图表 C 四轨胶囊图 + 规则追踪跳转    │
├────────────────────────────────────────────────────────────────────────────────┤
│ [第4层 · 默认折叠 <details class="tech-fold">]                                  │
│ ▸ 运行与门禁状态明细（日级ST/停复牌覆盖、直接供应商请求数、账户尾号、采集批次）   │
│ ▸ 账本与收益口径说明（含费成本守恒、双账户7.5bp vs 四轨30bp、回放与超额口径）     │
└────────────────────────────────────────────────────────────────────────────────┘
```

### 2. 页面交互与模式流转图

```mermaid
flowchart TD
    A["打开工作台 (读取 localStorage 记忆账户，默认 FUSED)"] --> B{"stock_dual 是否已建账?"}
    B -->|"paper / drain 已建账"| C["渲染第1层页头 + 第2层单账户 4 张 KPI 卡 + 图表 A"]
    B -->|"off / observe / REPLAY"| D["KPI 卡展示未建账提示 + 自动切至今日机会或策略验证"]
    C --> E{"是否存在数据/风控/对账异常?"}
    E -->|"是"| F["常驻显示按需风险告警条 (支持一键定位)"]
    E -->|"否 (核查完成且无异常)"| G["隐藏告警条，释放首屏空间"]
    F --> H["四页签工作区"]
    G --> H
    D --> H
    H --> I["图表 A 点击盈亏柱 → 切换当日权益与成交"]
    H --> J["图表 A 点击机会圆点 → 切换至「机会 · YYYY-MM-DD」"]
    H --> K["当前持仓 / 今日机会行内展开 → 完整轮次、关联母基与决策依据"]
    H --> L["策略验证 → 双户并排对比 + 图表 C 四轨胶囊图 + 跳转规则追踪"]
    C --> M["导出表格 (携带当前 watermark.as_of，保证同快照一致)"]
```

### 3. 各页签核心展示与空状态规范

| 页签 | 默认展示 | 展开 / 交互 | 特殊空状态 |
| --- | --- | --- | --- |
| **当前持仓**（实盘期默认） | 风险优先排序（对账/保护线异常 → 距保护线比例升序 → 浮亏优先）；7 列含迷你保护线距离条 | 行内展开：本周期已实现、周期总净盈亏、保护线/峰值/冻结版本、未完成委托、三方股数归属与入场依据 | `当前无在途持仓`（仍显示在途买单数量） |
| **今日机会**（验证期默认） | 按母 ETF 分组展示首选、已委托、已成交与异常标的；普通风控拦截折叠并显示条数；行内嵌原生 SVG 双向盈亏/回放条与母基基准刻度 | 展开单股全部命中轮次、关联母基、五档盘口、评分与拦截原因；非主来源行一键跳转主母基 | 明确区分三种零机会：`今日正常无入选标的`、`今日候选全部被风控拦截（共 N 只）`、`状态源或行情数据未齐` |
| **成交记录** | 上半：已清仓 FIFO 周期汇总表（右上 `近20日 | 全部` 切换闭合胜率与盈亏比）；下半：委托与成交明细表（支持中文简称/代码搜索、状态筛选） | 部分成交后撤单显示 `已成 300 / 委托 500，余量已撤`；实盘期开放交割单费用核销与历史买入补录 | `所选区间暂无委托或成交记录` |
| **策略验证** | `PURE vs FUSED` 双账户并排对比卡 + 双净值叠加 SVG 曲线；图表 C《四轨对比胶囊图》（母 ETF / 第一权重股 / PURE / FUSED） | 显示总样本、`FILLABLE` 可买数、已成熟数、缺报价数，优先同批四轨共同可比样本；底部跳转《个股交易规则追踪》 | `样本积累中（配对 X/60 日 · 分歧 Y/30 次）` |

- **历史查询隔离规则**：顶部区间控件（`近5日 / 近20日 / 自定义`）仅控制区间盈亏、图表 A、成交记录与策略验证；`当前持仓` 与 `今日盈亏` 始终绑定最新有效快照并常驻风险告警。从图表 A 选中历史机会日后，页签文案变为 `机会 · YYYY-MM-DD`，并提供 `[回到今日]` 按钮。
- **只读与编辑保护**：只读验证期隐藏补录、费率核销和发单按钮；实盘期打开弹窗或输入草稿期间暂停自动刷新，关闭恢复刷新时优先拉取最新快照与告警。

---

## 三、核心数据映射、三维状态与账本精确公式

### 1. 本地只读中文简称字典解析（零外部请求）

查询层在 `REPEATABLE READ, READ ONLY` 事务内按 `as_of` 水位一次性批量补齐名称，历史日期优先使用当时可用版本：

| 名称类型 | 首选表与筛选条件 | 兜底表与筛选条件 | 缺失展示 |
| --- | --- | --- | --- |
| **母 ETF 简称** | `maintained_mappings`（`ns = %s AND available_at <= %s ORDER BY available_at DESC, version DESC LIMIT 1`，取 `body->'products'->code->>'name'`，复用 `v22_views.py::read_etf_names`） | `supplier_etf_catalog.display_name`（迁移 `0019.sql` 已清洗 `csname`） | `code` + `名称待补` |
| **个股简称** | `supplier_reference_rows`（`dataset = 'stock_basic' AND entity_key = ANY(%s) AND business_date <= %s AND observed_at <= %s`，取 `body->>'name'`，与 `left_right_views.py::_metadata` 同源） | `stk_pen_observations`（`dataset = 'INSTRUMENT' AND symbol = ANY(%s) AND available_at <= %s`，取 `payload->>'name'`） | `code` + `名称待补` |
| **板块中文名** | `maintained_mappings.body->'sectors'` | `tools/sector_families.json` | 原始 `sector_id` |

前端统一使用 `securityCell(name, code, boardTag)`：主行粗体中文简称，副行浅灰等宽代码与板别（主板 / 创业板 / 科创板）。图表标签与搜索框均支持中文简称与代码双匹配。

### 2. 三维独立状态精确映射表

| 维度 | 中文状态 | 后端判定表达式（锚定现行表字段） |
| --- | --- | --- |
| **策略评价** | `★ 双榜共识` | 同一实验、同一决策帧 `summary.reference.PURE == summary.reference.FUSED == code` |
| | `日内两榜入选` | 同日跨帧或跨轮次，`PURE` 与 `FUSED` 各自曾将 `code` 列为 `summary.reference[track]`，且未满足同帧共识 |
| | `单榜首选` | 当日仅单一轨道（`PURE` 或 `FUSED`）将 `code` 列为 `summary.reference[track]` |
| | `其他候选` | 落入 `stk_pen_candidates`（前 15 成分）且未进入任何轨道同帧 `reference` |
| **当前账户买入资格** | `可买` | `r[track+"_eligible"] != null` 且 `r[track+"_reason"]` 为空或 `SUBMIT` |
| | `等待` | `r[track+"_reason"]` ∈ `{WAIT_SECOND, WAIT_DEPTH, WAIT_CALENDAR}` |
| | `风控拦截` | `r[track+"_reason"]` ∈ `{LOW_E, NOT_RISING, CHASE, ETF_CHASE, WEAKER_THAN_ETF, DEFENSIVE_GATE, DRIFT, LIMIT_POLICY, ST, HALTED, RED, RISK_STALE, LATE, STATUS_UNKNOWN, QUOTE_STALE, PAIR_SKEW, BOOK_STALE, BOOK_SKEW, NO_ASK, SPREAD, THIN_BOOK, RULE_PARTIAL}` |
| | `资金不足` | `r[track+"_reason"] == "BUDGET"` |
| | `已有持仓` / `同板块占位` / `席位已满` | `ALREADY_USED` / `SECTOR_BUSY` / `NO_SEAT` / `FRAME_LIMIT` |
| | `仅观察` | `r[track+"_reason"] == "OBSERVE"` 或 `mode in ("observe", "drain")` |
| **委托执行** | `未委托` | 当日无对应 `order_id` |
| | `已委托` | 存在 `SUBMIT` 且无 `FILL`/`PARTIAL`/`CANCEL` 终态（仍在 `account.orders`） |
| | `部分成交` | 累计 `0 < filled_qty < order_qty`（如仍在途标 `已成 300 / 500`；若余量已撤则标 `已成 300 / 委托 500，余量已撤`） |
| | `全部成交` | `filled_qty == order_qty`（出现 `FILL` 事件且 `remaining == 0`） |
| | `已撤单` / `拒单` | `filled_qty == 0` 且终态为 `CANCEL`（附中文撤单原因）/ 实盘柜台拒单回执 |

> 说明：验证样本中的 `FILLABLE` 仅描述五档可成交性研究标签，与账户 `SUBMIT / PARTIAL / FILL` 严格区分。卖出受限（跌停待出/停牌）与研究样本未成熟（`待 T+1 结算`）分别提示。

### 3. 同股多轮、多母基合并与主来源冻结规则

- **机会去重计数**：区间同时统计并展示两项指标——`opportunity_stock_days`（按 `交易日 × 实验 × 策略版本 × 股票` 去重的机会股日数）与 `distinct_stocks`（去重后的不同股票数），避免将“3 只股票各命中 2 天”与“6 只不同股票”混淆。
- **主来源冻结**：下单时由 `dual_account.py::place()` 冻结 `o["etf"]`（主来源母基）、`o["report"]`、决策帧 `frame_key` 与 `sources` 列表（按最大成分权重 → 较小有效板块优先序 → ETF 代码 → 板块代码决定，复用 `dual_rank.py::pool()`）。同一持仓周期内后续轮次再命中其他母基时，主来源保持不变；展开抽屉列出当日全部命中轮次与关联母基。历史无法关联帧或报告的记录标 `来源待核`。
- **金额汇总守恒**：一切已实现盈亏、持仓浮盈、费用均按唯一 `fill_id` / `position_cycle_id` 汇总后再归属主来源母基；其他母基下的关联行只做定位跳转，不计入任何求和。清仓后再买入开启新的 `position_cycle_id`。

### 4. 账本与收益核算公式

| 指标 | 精确公式 / 边界条件 |
| --- | --- |
| **账户总权益（NAV）** | `nav = money(cash + sum(last * qty))`（`cash` 已含冻结资金一次，不可重复累加 `locked`）；`free = cash - locked` 单独列出 |
| **今日净盈亏与收益率** | `today_pnl = nav_now - prev_close_nav - today_net_inflow`；无出入金时除以 `prev_close_nav`；非交易日标注最近交易日收盘快照日期 |
| **区间净盈亏与收益率** | `period_pnl = end_nav - base_nav - period_net_inflow`（含今日时标明盘中截至时间）。仅当 `start == setup.start` 且无更早日结行时 `base_nav = 50000.00`；否则取起始日前一交易日 `closed=true` 收盘权益。缺前日收盘快照或含 `stale` 持仓估值时标 `待复核估值`，走势图断线。实盘存在出入金时，按现金流发生时点分段计算并复合时间加权收益率（TWR） |
| **持仓浮盈（含买费口径）** | `unrealized_pnl = money(last * qty) - invested`（`invested` 为 `dual_account.py` 维护的含买费剩余成本）；`p["cost"]` 仅作为不含买费的保护线基准均价展示 |
| **部分卖出与周期净盈亏** | 卖出分摊成本 `alloc = money(invested * sell_qty / prev_qty)`，单笔已实现 `realized = sell_qty * sell_px - sell_fee - alloc`；`cycle_net_pnl = sum(cycle_realized) + remaining_unrealized`。清仓前不计入闭合胜率 |
| **闭合胜率与盈亏比** | 按**清仓日**落入筛选区间筛选已闭合 FIFO 周期：`win_rate = 盈利周期数 / 有效闭合周期数`（平局计入分母）；`payoff_ratio = 平均盈利金额 / abs(平均亏损金额)`，缺盈利或亏损任一侧时显示 `—` |
| **四轨对比胜率与样本数** | `胜率 = 净收益 > 0 的成熟样本数 / 有效成熟样本数`（平局计入分母，无样本显示 `—`）；单列总样本、`FILLABLE` 可买数、已成熟数、缺报价数，跨轨对比优先取四轨共同可比样本；标注原四轨 30bp 与双账户单边 7.5bp 费率差异 |
| **母 ETF 同期基准与超额** | ① 新成交记录直接使用 `match()` 落库的 `etf_price` 按个股入场→退出（或当前估值）配对计算 `etf_ret`（分笔买卖按对应成本加权）；② 历史存量周期优先按成交时刻匹配本地 `supplier_etf_quote_observations` / `v22_quotes`，无盘中快照时降级取 `supplier_daily_bars` 日线涨跌并标 `日线基准`；③ 缺行情样本从跑赢比例分母剔除并列明数量；超额单位用百分点（pp） |

**核算样例校验**：
- 跨期持仓：建仓成本 10,000 元，区间开始前收盘市值 11,000 元，期末市值 11,500 元，无出入金 → 区间净盈亏 `+500.00` 元，持仓累计浮盈 `+1,500.00` 元。
- 部分卖出：买入 1,000 股（含买费 `invested = 10,007.50`）后卖出 400 股（分摊成本 `4,003.00`，扣除卖费后已实现 `+300.00`），剩余 600 股浮盈 `+200.00` → 周期净盈亏 `+500.00` 元，清仓前不入闭合胜率。

---

## 四、接口契约、无状态水位快照与导出规范

### 1. `GET /api/v2/workspace/stock-penetration/board`

- **只读与事务约束**：单个 `REPEATABLE READ, READ ONLY` 事务，零外部供应商请求，零写入副作用。
- **查询参数白名单**：
  - `start`、`end`（`YYYY-MM-DD`，默认近 20 个交易日，跨度上限 400 天）
  - `focus_date`（`YYYY-MM-DD`，可选，控制 `opportunities` 聚焦日，默认最新交易日）
  - `account_id`（`FUSED` | `PURE` | 实盘账户别名，默认 `FUSED`）
  - `experiment`（可选，默认当前 `module_runtime_policies` 或环境生效实验）
  - `strategy_version`、`account_revision`（可选，隔离不同版本）
  - `mode`（`FORWARD` | `REPLAY` | `ALL`；`ALL` 仅在「策略验证」页签按模式分组展示，严禁跨模式混算）
  - `track`（可选研究轨道筛选）、`consensus_only`（`true` | `false`）、`as_of`（ISO-8601 带时区时间戳，用于复现指定水位）
- **响应顶层结构**：
  - `runtime_mode`（`SIM_PAPER` | `OBSERVE_ONLY` | `SHADOW_DRY_RUN` | `QMT_LIVE`）
  - `watermark`：`{ as_of, quote_time, ledger_time, dual_revision, pen_revision, completeness, alerts[] }`
  - `account_kpis`：`{ status, account_id, equity, cash_available, cash_frozen, today_pnl, today_ret, today_date, period_pnl, period_ret, period_base_nav, period_base_source, position_ratio, position_count, open_order_count, today_opportunity_count }`
  - `daily_timeline[]`：`{ day, daily_pnl, daily_ret, cum_pnl, cum_ret, nav, net_inflow, closed, stale, opportunity_stock_days, zero_reason, regime }`
  - `positions[]`：`{ position_cycle_id, code, name, board_type, primary_etf, primary_etf_name, source_etfs, qty, sellable_qty, avg_price_ex_fee, invested_cny, last_price, market_value, unrealized_pnl, unrealized_ret, cycle_realized_pnl, cycle_net_pnl, stop_price, peak_price, dist_to_stop_pct, exit_policy_version, open_orders[], recon, quote_stale, entry_ref }`
  - `opportunities`：`{ focus_date, zero_reason, opportunity_stock_days, distinct_stocks, intercepted_count, groups[] }`（`groups[]` 按主母基聚类，含 `etf_code`、`etf_name`、`sector_name`、`etf_ret`、`etf_ret_source`、`hit_rounds[]`、`items[]` 与 `redirect_links[]`）
  - `trades`：`{ closed_summary: { recent_20d, all }, closed_cycles[], order_fills[] }`
  - `validation`：`{ dual_comparison, four_tracks }`

### 2. `GET /api/v2/workspace/stock-penetration/export`

- **无状态同快照导出**：接收 `/board` 返回的 `watermark.as_of` 及相同筛选参数，在只读事务中对不可变帧与事件执行 `<= as_of` 过滤，零服务端内存缓存即可确保页面与导出逐行一致；在导出表头元数据写明快照时间 `as_of`、当前查询时间、账户、实验、策略版本、费率口径与计量单位。
- **三张标准导出表**：

| `kind` | 格式 | 结构与防重约束 |
| --- | --- | --- |
| `summary`（决策与机会汇总表） | `.xlsx` / `.csv` | 每行注明 `是否主归属母基(Y/N)`；关联母基行仅作索引，金额列留空不重复求和；同时导出简称与代码 |
| `ledger`（单账户委托成交与周期流水） | `.xlsx` / `.csv` | `.xlsx` 双 Sheet：`闭合周期汇总` + `逐笔委托成交费用`；保留 `order_id`、`fill_id`、`position_cycle_id`、费用状态与 `pnl_source` |
| `candidates`（候选评分与五档明细） | `.csv` | 承接从主屏剥离的前 15 成分股 `W/R/Q/E/RIGHT/F` 评分、权重、ADV5、卖一价量、滑点(bp)与四层门限原始码 |

- **临时文件与低磁盘保护**：复用 `tools/monthly_book.py` 原生 OpenXML 构建器（`ZipFile + xml.etree.ElementTree`）；中小文件在内存 `BytesIO` 直接流出，超出阈值经 `temp_manager` 写入 `APP_TMP_ROOT`。磁盘可用空间低于阈值时返回 `503 LOW_DISK_EXPORT_PAUSED`，前端提示切换轻量化 CSV 或稍后重试。

---

## 五、影子跟单与 QMT 实盘接入边界

### 1. 三态运行隔离

1. **研究模拟态（现行）**：只读 `stk_dual_*` 与 `stk_pen_*` 表；无 QMT 快照时，持仓对账列固定显示 `未接入`，禁止显示 `一致`。
2. **影子跟单态**：新建独立表保存目标股数、`dry_run` 模拟回执与差异，完整演练重复回执、部分成交、撤单、断线恢复与 worker 重启，核验真实物理发单数为 `0`。
3. **QMT 实盘态**：上线前单独书面审批冻结**唯一执行策略**（如 `FUSED` 指定版本与资金上限）、账户与授权标的池。页面切换查看账户绝不修改后端执行策略。切换策略前先校验在途委托、既有持仓（沿用原入场冻结退出门限）与同股冲突，严禁新旧策略并行管理同一持仓。

### 2. 同股人工混仓四方平衡核对模型

实盘账户按 `(account_alias, symbol, source_bucket)` 记录股数归属：`STRATEGY`（策略自动或人工确认归属策略的成交）、`MANUAL_ISOLATED`（人工独立持仓）、`UNASSIGNED`（来源未确认持仓）。每次持仓同步执行两步核对：

1. **总账守恒校验**：`QMT 柜台总股数 == 策略实际股数 + 人工隔离股数 + 待核股数`
   - 算例验收：柜台 1,300 股、人工 1,000 股、策略 300 股、策略目标 300 股 → 总账守恒，策略差额为 `0`。
2. **策略三方对账**：`策略实际股数 vs 跟单目标股数 vs 策略本地账本股数`。
3. **熔断保护**：当某只股票 `待核股数 != 0` 或总账不守恒时，**立即暂停该股自动加减仓指令**，在页头告警条常驻提示人工确认归属。

### 3. A 股个股实盘适配要点

- **独立个股费率表**：与 ETF `actual_fee_rules` 物理隔离，包含佣金率、单笔最低佣金（默认 `5 元`，支持免五开关）、过户费率（默认 `0.00001`）、卖出印花税率（默认 `0.0005`）。
- **板别与数量规则**：界面单位统一为 `股`；主板/创业板 `100 股` 整手，科创板 `200 股` 起、`1 股` 递增；价格步长 `0.01 元`。
- **执行通道**：沿用现行 `stock_rebuild/qmt_bridge` 命名共享内存信号通道（零 TCP/HTTP 回环），信号载荷显式区分 `asset_type = STOCK` 与 `ETF`。

---

## 六、代码改造入口、五阶段实施计划与回归验收清单

### 1. 代码与文档改动清单

| 层级 | 文件路径（相对 `stock_rebuild/`） | 变更类型 | 核心职责 |
| --- | --- | --- | --- |
| 后端 | `modules/stock_penetration/board_view.py` | 新增 | 批量中文简称解析、FIFO 周期归并、母 ETF 基准配对、三维状态映射、`board` 聚合与 `export` 生成 |
| 后端 | `modules/stock_penetration/dual_service.py` | 修改 | 盘中监控帧 `etfs` 集合并入持仓主母基，确保平仓时刻可复用母 ETF 实时报价 |
| 后端 | `modules/stock_penetration/dual_account.py` | 修改 | `match()` 产出的 `FILL`/`PARTIAL` 事件追加 `etf`、`etf_price`、`etf_quote_at` |
| 后端 | `modules/stock_penetration/dual_view.py` | 修改 | 附加中文简称与板块名，复用统一周期与口径工具 |
| 后端 | `modules/stock_penetration/queries.py` | 修改 | 保留版本/模式/时点筛选，响应附加中文简称 |
| 后端 | `modules/strategy_hermes/workspace_web.py` | 修改 | 注册 `GET /api/v2/workspace/stock-penetration/board` 与 `/export` |
| 前端 | `web/stock-penetration.js` | 修改 | 重构 `renderStockPenetration` 为四层工作台 + 图表 A/C + 行内双向条 + 四页签；完整保留 `renderStockRuleTracking` 共享函数 |
| 前端 | `web/stock-penetration.css` | 修改 | 新增紧凑图表 A、迷你保护线进度条、行内双向收益条、母基分组卡与三维状态徽标样式 |
| 测试 | `tests/test_stock_penetration_board.py` | 新增 | 覆盖简称解析、FIFO 含费浮盈守恒、首日基准、共识消歧、水位导出一致性与缺口标记 |
| 测试 | `tests/test_stock_penetration_ui.mjs` | 修改 | 同步更新 `renderStockPenetration` 新 DOM 断言，新增四页签、图表联动与 `renderStockRuleTracking` 共存回归 |
| 实盘（阶段 4–5） | `modules/stock_penetration/stock_actual_trades.py`、`stock_qmt_sync.py` | 拟新增 | 影子回执、个股独立实盘账本、独立费率、混仓四方核对与费用核销 |
| 文档与对账 | `docs/strategy-and-architecture.md`、`docs/stock-dual-paper.md`、`docs/strategy-architecture-changelog.md`、`tools/monthly_book.py` | 随代码提交同步 | 按 `stock_rebuild/CLAUDE.md` 记录变更、接口与离线 Excel 口径对齐 |

### 2. 五阶段实施顺序与放行条件

| 阶段 | 交付内容 | 数据库迁移 | 放行条件 |
| --- | --- | --- | --- |
| **1 账本核对与只读接口** | 完成历史快照/关联键/费用/版本覆盖率抽查；`dual_service.py` / `dual_account.py` 补记平仓母基价；上线 `board_view.py` 与 `/board` 路由 | 无 | 两户分别对平；跨期持仓、部分卖出、清仓重买与含费浮盈守恒测试通过；历史缺口单独列清单 |
| **2 页面四层重构** | 中文简称补齐、页头模式/账户单选、`当前持仓`/`今日机会`/`成交记录` 三页签、三维状态、按需告警、同步更新 `test_stock_penetration_ui.mjs` | 无 | 一屏识别环境、账户、持仓与异常；任一成交可追至原始报告/帧；`off/observe/REPLAY` 降级正常；`renderStockRuleTracking` 用例全绿 |
| **3 图表总览与同快照导出** | 默认展开图表 A（联动筛选日）、行内双向盈亏/回放条、`策略验证` 页签（双户对比 + 图表 C 四轨胶囊图）与 `/export`（XLSX/CSV） | 无 | 回放不改动账户金额；相同 `watermark.as_of` 下页面与导出行数、金额、账户与版本完全一致；低磁盘暂停导出返回 `503` |
| **4 影子跟单演练** | 独立目标/回执表、同股人工混仓四方核对演练、重复回执/部分成交/撤单/断线恢复与重启幂等测试 | 新建迁移（取当时首个未占用号） | 真实物理发单数为 `0`；混仓不守恒自动暂停该股并告警；重启后无重复委托或记账 |
| **5 QMT 实盘接入** | 书面冻结唯一执行策略；接入共享内存个股通道、个股费率设置、人工补录、费用核销及侧栏命名同步更新 | 新建迁移 | 实盘审批留痕；科创板 200 股规则、印花税/过户费/最低佣金及暂停恢复验收通过 |

### 3. 回归检查清单

- [ ] 两账户同时买入同股，各自只记一次；双榜同帧共识但未成交时账户盈亏不变。
- [ ] 同股五轮三母基命中时，主母基唯一归属金额，其余母基只显示跳转链接且不参与求和；展开可查全部三母基五轮记录。
- [ ] `summary.reference` 判定同帧双榜共识，不受单户旧持仓/板块占席影响；`summary.leaders` 仅反映实际报单。
- [ ] 部分成交后撤单正确显示 `已成 X / 委托 Y，余量已撤`；部分卖出后 `含费浮盈 + 已实现 = 周期净盈亏` 守恒；清仓前不计闭合胜率，清仓后重买开启新周期。
- [ ] 跨区间持仓、实验建账首日（`setup.start` 取 `50,000.00`）、出入金 TWR、缺前一日收盘快照（`待复核估值` + 断线）、费用核销均通过核对。
- [ ] `stock_dual` 处于 `off / observe` 或切入 `REPLAY` 模式时，无阻断弹窗、无报错白屏；正常零入选、全部拦截、数据未齐三种状态正确区分。
- [ ] 同股人工混仓（如柜台 1,300 = 人工 1,000 + 策略 300）、待核归属熔断、重复回执、重启恢复及切换执行策略均无重复记账或重复指令。
- [ ] 相同 `watermark.as_of` 水位下核对页面与导出的行数、金额、中文简称、账户、轨道、费率与版本；导出触发零外部请求。
- [ ] 新成交记录正确写入 `etf_price` 与 `etf_quote_at`；历史存量缺盘中报价时降级 `日线基准` 或剔除跑赢分母并列出缺口。
- [ ] `renderStockRuleTracking` 共享函数与全部原有断言无回归。

### 4. 候选回归测试命令

在 `stock_rebuild/` 根目录执行（阶段 1–3 完成后追加 `test_stock_penetration_board.py`）：

```powershell
python -B -m unittest discover -s tests -p "test_stock_penetration*.py" -v
python -B -m unittest discover -s tests -p "test_monthly_book.py" -v
node --test tests/test_stock_penetration_ui.mjs
```
