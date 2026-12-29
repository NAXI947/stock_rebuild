# 策略与模块开关整合方案（v1.1）

- **状态**：待审核（方案阶段，未改动代码与数据库）
- **修订说明**：`v1.1`（2026-12-28）按审阅意见修正迁移文件名、历史快照冻结兼容、Worker 免重启生命周期与执行回执、双账户清退状态约束、红灯双端拦截边界、事务并发/截止/初始化/DB 故障规则及新闻发现归类
- **适用范围**：`stock_rebuild` Web 工作台（`股票研究` / `系统管理`）、策略与模块后端配置层、调测服 `106.53.186.201` 与执行服 `36.134.112.19`
- **明确排除项**：**QMT 实盘跟单接入 / 暂停 / 急停**继续保留在本机 Windows 交易控制台（`qmt_bridge/sync_panel.py`），本次不做任何迁移或改造；Web 仅只读展示链路在线状态与当前跟单模式。

---

## 一、设计目标与边界原则

当前系统中，同属“策略行为与模块开关”的配置分散在 **4 套不同入口与生效机制**（Web「系统管理」、Web「股票研究」页面底部折叠框、服务器 `.env` 单行 JSON、发布目录 `automation.env`）。以现有的 **「系统管理 → 个股止盈止损门限」** 为体验标杆，整合目标如下：

1. **「股票研究」纯只读**：研究与追踪页面只负责展示统计结果、规则贡献、回放曲线和事件明细，不再嵌入任何编辑表单或提交按钮；页头保留生效版本摘要与 `[前往策略配置 →]` 快捷跳转。
2. **「系统管理」统一收口**：所有云端策略开关、参数矩阵、研判输入模式、模块运行模式与预约/撤销/回执/历史版本统一收归 Web「系统管理」。
3. **本机交易控制台守住实盘闸门**：`ACTIVE` / `EXIT_ONLY` / `STOPPED` / 本地急停继续由本机 Windows 交易控制台独立掌握，Web 端不提供实盘下单启停按钮。
4. **环境变量退回纯基础设施与首次引导源**：`.env` 与 `automation.env` 只保留数据库、Redis、密钥、端口、目录、外部 API 凭证与基础设施开关（如 `ENABLE_OFFICIAL_COLLECTION`、`APP_TICKFLOW_CONFIG`、`APP_OCTOP_SOCKET`）；策略与模块配置一旦在数据库固化 `v0`，运行时只认数据库记录，不再回退读环境变量。

---

## 二、全系统策略与模块开关现状盘点

| 类别 | 开关 / 参数 | 功能说明 | 当前位置 | 当前修改与生效方式 | 目标去向与生效规则 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **已规范标杆** | `exit_thresholds` | ETF 三档 ATR 止损、保本、目标止盈、移动回撤、滞涨与持有上限 | Web「系统管理 → 策略参数 → ETF止盈止损门限」 | 网页填表 → 预览影响 → 勾选提交（`08:55` 截止，`09:00` 生效） | 保留于「ETF 策略管理 → ETF 止盈止损门限」，并与止损恢复规则互链 |
| **已规范标杆** | `stk_pen_exit_parameter_sets` | 个股主板/创业板/科创板 × 三档硬止损、一/二级移动止盈、炸板回撤 | Web「系统管理 → 策略参数 → 个股止盈止损门限」 | 网页填表 → 预览影响 → 勾选提交（`08:55` 截止，`09:00` 生效） | 保留于「个股策略管理 → 个股止盈止损门限」 |
| **藏在研究页底部** | `strategy_policies` 现有 7 类：`caps`、`chase_guard`、`cooldown`、`range_ma20`、`red_overlay`、`band`、`weak` | 三档席位/仓位上限、禁追高、止损冷却、震荡 MA20、红灯叠加卖出、ATR 偏离带、转弱与尾盘修复 | Web「股票研究 → ETF交易规则追踪」最底部折叠框 | 网页勾选预约，但受 `.env` 中 `ENABLE_STRATEGY_POLICY` 二次锁控制 | 迁入「ETF 策略管理 → ETF 交易规则与风控」（`08:55` 截止，`09:00` 生效） |
| **`.env` 单行 JSON** | `priority_guard`（`v226`） | 顺位一致性硬拦截、生效档位/轮次（默认弱势 `09:35`）、早盘成交门控（默认 `09:41:15`） | `.env` 的 `MODEL_STRATEGY_REVISION_CONFIG` | SSH 改单行 JSON + 递增修订号 + 重建容器 | 纳入 `etf-policy-2`，于「ETF 交易规则与风控」卡片 B 配置（`09:00` 生效） |
| **`.env` 单行 JSON** | `staged_entry`（`v226`） | 弱势 `50%+50%` 分批比例、间隔、回踩 ATR 带、企稳秒数、普通红灯豁免、极端恐慌拦截阈值 | `.env` 的 `MODEL_STRATEGY_REVISION_CONFIG` | SSH 改单行 JSON + 递增修订号 + 重建容器 | 纳入 `etf-policy-2`，于「ETF 交易规则与风控」卡片 C 配置（`09:00` 生效） |
| **`.env` 单行 JSON** | `stop_recovery`（`v226`） | T+0 收盘站回止损线解锁、T+1 隔夜止损早盘复核（截止 `09:45:00`、撤单缓冲、止损上移底线） | `.env` 的 `MODEL_STRATEGY_REVISION_CONFIG` | SSH 改单行 JSON + 递增修订号 + 重建容器 | 纳入 `etf-policy-2`，于「ETF 交易规则与风控」卡片 D 配置（`09:00` 生效） |
| **`.env` 单行 JSON** | `sys_risk`（五轮禁买 + 算子阈值） | 五轮盘中红灯禁买轮次（`blocked_slots`）及广度触发阈值（涨跌比、跌停家数、回落幅度等） | `.env` 的 `MODEL_STRATEGY_REVISION_CONFIG` | SSH 改单行 JSON + 递增修订号 + 重建容器 | **首批维持全部只读展示**（模拟端与跟随器独立拦截，见 §5.4） |
| **`automation.env`** | `STK_PEN_ENABLED`、`STK_PEN_SAMPLING`、`STK_PEN_FIXED`、`STK_PEN_EXIT_REPLAY` | 个股穿透流水线四阶段（P1 候选与门禁、P2 盘口采样、P3 固定评估、P3 模拟退出回放） | 服务器发布目录 `automation.env` | SSH 改文件 + `release.sh apply` 发版 | 迁入 `module_runtime_policies`，经 Worker 督导器免重启切换并回执；双账户非空时禁关 P1/P2 |
| **`automation.env`** | `STK_DUAL_MODE`、`STK_DUAL_EXPERIMENT` | 个股双账户（`PURE`/`FUSED`）模式（`off/observe/paper/drain`）及实验批次标签 | 服务器发布目录 `automation.env` | SSH 改文件 + `release.sh apply` 发版 | 迁入 `module_runtime_policies`；**非空账本禁切 `off/observe` 或换批次**，须先 `drain` 清退归零 |
| **`automation.env`** | `HERMES_NEWS_DISCOVERY`（`STOCK_NEWS_DISCOVERY`） | 新闻驱动方向发现模式（`off / shadow / on`）；`on` 会把新闻板块并入五轮研判方向池（`market-discovery-v3`） | `automation.env` / `.env` | SSH 改文件 + 发版 | **按策略研判输入管理**，移入「ETF 交易规则与风控」研判输入区，**仅支持 `08:55` 截止、`09:00` 盘前切换** |
| **灰度二次锁** | `ENABLE_STRATEGY_POLICY`、`ENABLE_POLICY_SIMULATIONS`、`ENABLE_RULE_DIMENSIONS` | 控制网页策略配置页是否可编辑、是否开放试算、是否开启多维规则统计 | 服务器 `.env` | SSH 改 `.env` + 重建容器 | 默认改为常开，仅保留显式 `false` 时的紧急只读熔断并在页头明示原因 |
| **纯通知开关** | `ENABLE_QQ_PUSH` | QQ 任务与告警推送总开关 | 服务器 `.env` / `automation.env` | SSH 改文件 + 重建容器 | 纳入「运行状态与开关总览」在线即时切换（经 `qq-outbox` 控制器启停回执） |
| **本机实盘闸门（不变）** | `ACTIVE / EXIT_ONLY / STOPPED / KILL` | QMT 实盘跟单接入、只卖不买、暂停撤单与急停 | 本机 Windows 交易控制台（`qmt_bridge/sync_panel.py`） | 本机 GUI 控制台一键切换 | **保持本机不变**；Web「运行状态」页仅只读展示在线状态与模式 |

---

## 三、整合后的 Web 导航结构与职责划分

```text
【整合前】                                     【整合后】
股票研究                                       股票研究（纯只读分析）
├─ 市场与板块（2 页不变）                      ├─ 市场与板块（2 页不变）
├─ 基础信息（3 页不变）                        ├─ 基础信息（3 页不变）
└─ 大盘-板块-ETF穿透-个股穿透                  └─ 大盘-板块-ETF穿透-个股穿透
    ├─ ETF交易规则追踪（底部藏着配置表单）         ├─ ETF交易规则追踪（只读 + 页头快捷跳转）
    ├─ ETF穿透实盘记账                             ├─ ETF穿透实盘记账
    ├─ 个股穿透验证                                ├─ 个股穿透验证（只读 + 页头快捷跳转）
    └─ 个股交易规则追踪                            └─ 个股交易规则追踪（只读 + 页头快捷跳转）

系统管理                                       系统管理（全部云端配置唯一入口）
├─ 数据与采集（3 页不变）                      ├─ 数据与采集（3 页不变）
│   ├─ 数据更新与补采                          │   ├─ 数据更新与补采
│   ├─ ETF 数据采集                            │   ├─ ETF 数据采集
│   └─ ETF 映射与白名单                        │   └─ ETF 映射与白名单
└─ 策略参数                                    ├─ ETF 策略管理
    ├─ ETF止盈止损门限                         │   ├─ ETF 交易规则与风控  【迁入+扩容+研判输入】
    ├─ 个股止盈止损门限                        │   └─ ETF 止盈止损门限    【保留】
    └─ 运行状态                                ├─ 个股策略管理
                                               │   ├─ 个股策略与模块开关  【新建+清退约束】
                                               │   └─ 个股止盈止损门限    【保留】
                                               └─ 系统运行
                                                   └─ 运行状态与开关总览  【增强+QQ推送+回执】
```

- 移除 `web/app.js` 中 `renderValidation()` 底部挂载的 `window.StrategyPolicy.center(...)`，保留 `StrategyPolicy.dimensions` 只读筛选/导出/影子历史对照面板。
- 在 `ETF交易规则追踪`、`个股穿透验证`、`个股交易规则追踪` 三个页面顶部统一增加一行摘要栏：展示当前生效修订号、策略/门限版本、待生效预约与 `[前往策略配置 →]` 跳转按钮。

---

## 四、分页面详细设计

所有「系统管理」策略配置页统一沿用 [exit-thresholds.js](file:///D:/XTQMT/python/etf_trader/stock_rebuild/web/exit-thresholds.js) / [stock-exit-thresholds.js](file:///D:/XTQMT/python/etf_trader/stock_rebuild/web/stock-exit-thresholds.js) 的五段式布局：

1. **页头与操作栏**：页面标题、一行结论（`≤30` 字）+ 状态徽标（`生效中` / `待生效` / `下发中` / `异常`）；右侧提供 `恢复当前生效值`、`填入默认值`、`预览影响 / 试算`。
2. **KPI 摘要条**：4 张卡片（当前大盘档位、生效版本、影响对象数/持仓数、待生效/待回执状态）。
3. **分组编辑卡片**：矩阵表格 + 明确布尔开关（**禁用“留空即关闭”**），改动项自动高亮 `is-changed`。
4. **预览与提交区**：显示字段级差异、存量持仓/在途单/挂单影响清单；强制填写修改原因（`≤200` 字）并勾选确认后提交；预约变更支持生效前一键撤销（截止规则见 §5.5）。
5. **版本历史与口径折叠区**：展示历史版本、状态（`APPLIED` / `SCHEDULED` / `SUPERSEDED` / `CANCELLED` / `PENDING_ACK` / `ACK_FAILED`）、计划生效日、实际生效/回执时间、原因及一键 `载入`。

### 页面 1：`系统管理 → ETF 策略管理 → ETF 交易规则与风控`

- **卡片 A · 三档仓位上限（`caps`）**：弱势 / 震荡 / 强势席位数（1–8）、总仓 %（10%–95%）、单只 %（10%–50%），实时显示已占用、在途预占与下一笔预算。
- **卡片 B · 入场过滤、顺位与早盘门控**：
  - 禁追高（`chase_guard`）：三档 ×（当日涨幅、日高涨幅），每格采用 **`启用开关 + 阈值 %`**；
  - 震荡档 MA20 日线多头过滤（`range_ma20`）、硬止损当日冷却模式（`cooldown`）、ATR 价格偏离带（`band`）；
  - **顺位一致性硬拦截（`priority_guard`）**：总开关 + 生效档位 + 生效轮次（默认弱势 `09:35`）+ 硬拦截原因勾选；
  - **早盘成交时间门控（`morning_fill_after`）**：总开关 + 最早允许成交时间（默认 `09:41:15`）。
- **卡片 C · 弱势分批建仓、研判输入与盘中红灯**：
  - **弱势分批建仓（`staged_entry`）**：总开关、生效档位、比例（和为 `100%`）、最短间隔交易秒数、回踩 ATR 倍数/上下限、反弹幅度、企稳秒数、确认最高涨幅 ATR 倍数、普通红灯豁免补仓开关、极端恐慌拦截阈值；
  - **新闻驱动方向发现（研判输入，原 `HERMES_NEWS_DISCOVERY`）**：单选 `off`（忽略新闻）/ `shadow`（仅记录候选，不入池）/ `on`（并入五轮研判方向池 `market-discovery-v3`）；**强制走 `08:55` 截止、`09:00` 盘前切换，禁止盘中即时变更**；
  - **盘中系统性风险红灯**：`red_overlay`（红灯持仓保护线收紧卖出，可配置）；**五轮红灯禁买轮次（`blocked_slots`）与底层广度触发算子阈值（`sys_risk`）首批全部只读展示**（标注“双端协同保护，暂不开放单端修改”）。
- **卡片 D · 转弱退出与止损恢复**：
  - AI 转弱与尾盘修复（`weak` 5 项独立开关）；
  - **T+0 收盘站回止损线解锁（`stop_recovery`）**：总开关 + 解锁缓冲 % + 要求站上均价开关；
  - **T+1 隔夜止损早盘复核（`stop_recovery`）**：总开关 + 复核截止时间（默认 `09:45:00`）+ 撤单缓冲 % + 止损上移底线比例与缓冲 %；
  - 底部快捷链接：`[查看/修改 ETF 止盈止损门限 →]`。
- **内嵌试算区**：迁入 `局部评估`、`组合重放`、`取消试算` 与分页差异表，直接基于草稿试算后原地预览预约。

### 页面 2：`系统管理 → ETF 策略管理 → ETF 止盈止损门限`

- 保持现有 [exit-thresholds.js](file:///D:/XTQMT/python/etf_trader/stock_rebuild/web/exit-thresholds.js) 交互，页头增加一行提示并链接至「ETF 交易规则与风控」的止损恢复规则。

### 页面 3：`系统管理 → 个股策略管理 → 个股策略与模块开关`

- **卡片 A · 个股穿透流水线阶段开关**：`P1 穿透候选与门禁`（总开关）、`P2 盘口采样`、`P3 T+1 固定收益评估`、`P3 模拟退出回放` 联动开关。实时显示督导器运行态（`STOPPED / STARTING / ACTIVE / DRAINING / INFRA_UNAVAILABLE`）与最新 Worker 执行回执时间。
- **卡片 B · 个股双账户（PURE / FUSED）运行控制**：
  - 顶部显式展示当前实验批次 `PURE` 与 `FUSED` 两轨的 **持仓数、在途委托数、最后行情时间**；
  - 模式单选：`off`（关闭）/ `observe`（仅观察）/ `paper`（正式模拟记账）/ `drain`（只平不买清退）；
  - 实验批次标签（如 `forward-20261227`）；
  - **前端防误操作锁定**：任一轨存在持仓或在途委托时，自动禁用 `off`、`observe`、切换实验批次、关闭 `P1` 和关闭 `P2`，并给出引导：“请先切换至 `drain` 清退，待两轨持仓与委托归零后再关闭或切换批次”；
  - 生效规则：`off ↔ observe` 支持即时下发（等待 Worker 回执）；涉及 `paper` / `drain` 或切换实验批次强制走 `08:55` 截止、`09:00` 盘前切换。
- **卡片 C · 个股冻结研究参数（只读）**：展示 `v1.4` 追高线、`ADV5` 门槛、Top15 成分股范围、滑点与费率 bps。

### 页面 4：`系统管理 → 个股策略管理 → 个股止盈止损门限`

- 保持现有 [stock-exit-thresholds.js](file:///D:/XTQMT/python/etf_trader/stock_rebuild/web/stock-exit-thresholds.js) 原样。

### 页面 5：`系统管理 → 系统运行 → 运行状态与开关总览`

顶部新增 **「策略与链路接入总览表」**，一屏核对：
- ETF 交易规则与风控（修订号、生效版本、新闻发现模式、待生效预约、`[配置]`）
- ETF 止盈止损门限（生效版本、待生效预约、`[配置]`）
- 个股穿透流水线（P1–P3 状态、Worker 运行态与回执、`[配置]`）
- 个股双账户（模式、实验批次、两轨持仓/在途单、`[配置]`）
- 个股止盈止损门限（生效版本、待生效预约、`[配置]`）
- **纯通知通道**：QQ 推送开关 `ENABLE_QQ_PUSH`（在线即时切换，显示 `qq-outbox` 运行态与回执）
- **QMT 实盘跟单链路（只读）**：执行机 `hermes-live-follow` 状态及本机交易控制台同步状态（仅只读提示，不设网页按钮）

---

## 五、后端架构、数据模型与关键工程约束

### 5.1 迁移文件命名规范（修正项 #1）

现有迁移加载器 [postgres.py](file:///D:/XTQMT/python/etf_trader/stock_rebuild/modules/strategy_hermes/stage2/postgres.py#L91-L102) 严格匹配：

```python
sorted(MIGRATIONS.glob("[0-9][0-9][0-9][0-9].sql"))
```

并以 `migration.stem`（四位数字字符串）作为 `schema_revisions` 主键及 SHA-256 摘要校验依据。因此本次迁移文件必须命名为：

- **`modules/strategy_hermes/stage2/migrations/0035.sql`**（严禁加描述性后缀；落库后禁止原地修改）。

`0035.sql` 创建两张表：

```sql
CREATE TABLE IF NOT EXISTS stock_v4_stage2.module_runtime_policies (
    ns              text        NOT NULL,
    module_key      text        NOT NULL,  -- 'stock_penetration' | 'stock_dual' | 'news_discovery' | 'qq_push'
    version         integer     NOT NULL,
    status          text        NOT NULL,  -- 'APPLIED' | 'SCHEDULED' | 'SUPERSEDED' | 'CANCELLED' | 'PENDING_ACK' | 'ACK_FAILED'
    apply_mode      text        NOT NULL,  -- 'IMMEDIATE' | 'PREMARKET'
    config          jsonb       NOT NULL,
    digest          text        NOT NULL,
    preview_id      text        NOT NULL,
    reason          text        NOT NULL,
    operator        text        NOT NULL DEFAULT 'workspace',
    submitted_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    effective_date  date,
    applied_at      timestamptz,
    cancelled_at    timestamptz,
    UNIQUE (ns, module_key, preview_id),
    PRIMARY KEY (ns, module_key, version)
);

CREATE TABLE IF NOT EXISTS stock_v4_stage2.module_runtime_receipts (
    ns              text        NOT NULL,
    module_key      text        NOT NULL,
    version         integer     NOT NULL,
    worker_boot_id  text        NOT NULL,
    lane_state      text        NOT NULL,  -- 'STOPPED' | 'STARTING' | 'ACTIVE' | 'DRAINING' | 'INFRA_UNAVAILABLE'
    outcome         text        NOT NULL,  -- 'APPLIED' | 'ACK_FAILED'
    detail          jsonb       NOT NULL DEFAULT '{}'::jsonb,
    acked_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (ns, module_key, version, worker_boot_id),
    FOREIGN KEY (ns, module_key, version)
        REFERENCES stock_v4_stage2.module_runtime_policies (ns, module_key, version)
);
```

### 5.2 历史快照冻结兼容与存量资产作用域（修正项 #2）

#### (a) 历史快照兼容：严禁用当前配置反向补齐旧快照

- 升级 `strategy_policies` 至 `etf-policy-2`，新记录写入完整自包含 JSON（含 `priority_guard`、`staged_entry`、`stop_recovery`）及当时的 `revision` ID、`validator` 与 `sha256`。
- 新增纯函数 `normalize_policy(raw_policy, frozen_revision)`：
  - **强制输入快照生效当时的冻结修订 `frozen_revision`**（回放取 `opening["body"]["strategy_revision"]`；历史表与影子对照取 `strategy_policies.revision` 并按 `revision_history` 在 `effective_at` 校验；**严禁读取当前实时 `state["strategy_revision"]`**）。
  - 对于 `frozen_revision < v226`（如 `v225-20261225`）的 `etf-policy-1` 旧记录：展开时 `priority_guard.enabled`、`staged_entry.enabled`、`stop_recovery.t0_close_unlock_enabled`、`stop_recovery.overnight_review_enabled` 一律置为 `False`，`chase_guard` 默认值取该冻结修订值（`v224/v225`）。
  - `policy_simulations`、`policy_events.baseline` 与 `rule_dimensions` 按历史各自冻结快照执行，历史回放零漂移。

#### (b) 新策略 `09:00` 盘前切换对存量状态的作用域矩阵

对齐 [account_v22.py](file:///D:/XTQMT/python/etf_trader/stock_rebuild/modules/strategy_hermes/account_v22.py) 实际撮合与 `14:55` 收盘清理语义：

| 账户存量对象 | `09:00` 盘前新策略生效行为 | 风险控制与预览提示 |
| :--- | :--- | :--- |
| **在途买单 / 加仓单与分批预留资金**（`BUY` / `ADD` / `queue` / `staged_add_budget` / `pos.add_budget`） | 正常交易日 `14:55` `cutoff()` 已撤销所有未成交 `BUY`/`ADD`、清空 `queue` 并归零释放 `pos["add_budget"]`，预留资金不跨夜。 | 若异常导致 `09:00` 仍存在 `queue` 或 `PENDING` 的 `BUY`/`ADD`，`strategy_policy.due()` 保持 `deferred="PENDING_BUY"` 顺延，绝不强切。同日已下达买单冻结 `o["strategy_policy"]`，成交转持仓时继承。 |
| **已有持仓：仓位上限 `caps`** | 仅约束切换后的新开仓分配。 | 上限下调后，存量超限持仓不强制减仓/清仓，等待自然退出释放额度。 |
| **已有持仓：入场与分批规则**（`chase_guard`、`range_ma20`、`cooldown`、`band`、`priority_guard`、`staged_entry`） | 仅作用于切换后的新入场候选与新开仓周期。 | 昨仓 `add_budget` 已在前日 `14:55` 归零，不会跨日触发补仓；旧持仓保持开仓冻结的 `strategy_revision` / `strategy_policy` 归属。 |
| **已有持仓：持仓保护与退出确认**（`red_overlay`、`weak` 转弱确认与尾盘修复、`stop_recovery`） | 在不突破该持仓开仓修订基线能力（如 `v222_position`）前提下，自 `09:00` 起对存量持仓按新策略执行。 | 网页「预览影响」卡片显式列出当前受影响的存量持仓代码与开关变化。 |
| **已有退出单（跨夜 `PENDING/WAIT_T1` 的 `EXIT` / `REDUCE` 卖单）** | 挂单本身完整保留，不删单、不改 `fee_binding` 与 `trigger_price`。 | 对隔夜 `STOP_LOSS_HIT`（`WAIT_T1`）卖单：若新策略 `stop_recovery.overnight_review_enabled=True`，则在 `09:30`–截止时间按新参数复核（达标撤单并锁死 `overnight_stop_floor`）；若改为 `False`，则跳过早盘撤单复核，`09:30` 首个有效行情按原止损单直接撮合卖出。 |

### 5.3 Worker 免重启生命周期与执行回执机制（修正项 #3）

当前 [runtime.py](file:///D:/XTQMT/python/etf_trader/stock_rebuild/modules/strategy_hermes/runtime.py#L247-L356) 与 [schedule.py](file:///D:/XTQMT/python/etf_trader/stock_rebuild/modules/strategy_hermes/stage2/schedule.py#L33-L80) 在进程启动时根据静态环境变量决定是否实例化 `StockPenetrationConsumer`、`SharedPenetrationCollector` 与 `qq_lane`，因此仅增加数据库缓存无法实现真正的免重启启停。

本次引入 **常驻可控督导器（`ManagedLaneSupervisor`）**：

1. **基础设施挂载与业务开关解耦**：
   - 只要底层基础设施就绪（`collect=True` 且 `APP_TICKFLOW_CONFIG` 存在 → 挂载个股穿透控制器；`APP_OCTOP_SOCKET` 可用 → 挂载 `qq-outbox` 控制器），Worker 启动时**始终常驻挂载控制器对象**。
   - 业务开关为关闭态时，控制器处于 `STOPPED` 空转：零外部 HTTP 请求、零业务表写入、零任务认领。
   - 若底层基础设施缺失，控制器固定上报 `INFRA_UNAVAILABLE`，网页对应开启按钮置灰并显示缺失项。
2. **四态生命周期状态机**：
   - `STOPPED → STARTING → ACTIVE`：检测到数据库新版本启用某模块后，按需惰性初始化依赖（如校验 `ensure_daily_status` 与日历缓存），就绪后切至 `ACTIVE` 并开始认领任务。
   - `ACTIVE → DRAINING → STOPPED`：检测到关闭/降级指令后，立即停止认领新报告与新队列任务；等待正在执行的单次 `tick` / 共享采集 HTTP 批次在超时上限（`≤90s`）内完成并落盘；对尚未开始采集的遗留 `PENDING` 日内需求统一标为 `CANCELLED_BY_POLICY` 干净收尾后切为 `STOPPED`。
3. **执行回执（Ack）闭环**：
   - 网页提交 `IMMEDIATE` 开关变更后，记录写入为 `status='PENDING_ACK'`（界面明确显示「下发中，等待 Worker 确认」）；
   - Worker 完成 `STARTING → ACTIVE` 或 `DRAINING → STOPPED` 后，在同一事务内写入 `module_runtime_receipts`（含 `worker_boot_id`、`lane_state`、`outcome`、`detail`），并将配置状态更新为 `APPLIED`（失败则记 `ACK_FAILED` 并保留失败原因供页面展示与重试）。
   - 对于 `news_discovery`（`PREMARKET` 模式）：因按轮次无状态读取生效配置，`09:00` 盘前切换由 Worker `maintenance` 事务落库 `APPLIED` 并写入回执，**禁止盘中热切**。

### 5.4 个股双账户与穿透开关跨模块状态约束（修正项 #4）

依据 [dual_service.py](file:///D:/XTQMT/python/etf_trader/stock_rebuild/modules/stock_penetration/dual_service.py#L100-L195) 与 [consumer.py](file:///D:/XTQMT/python/etf_trader/stock_rebuild/modules/stock_penetration/consumer.py#L94-L115)，双账户的实时盯市、T+1 止损与时间退出依赖 `P1`（`STK_PEN_ENABLED`）+ `P2`（`STK_PEN_SAMPLING`）驱动共享采集。

因此在 **`preview`、提交事务锁、`09:00` 盘前应用** 三处同时取事务锁：
`pg_advisory_xact_lock(hashtextextended(ns || ':dual:' || current_experiment, 0))` 与 `pg_advisory_xact_lock(hashtextextended(ns || ':module_policies', 0))`，查询当前实验批次下 `stk_dual_accounts`（`PURE`、`FUSED` 两轨）是否存在未平仓持仓（`jsonb_object_length(body->'positions') > 0`）或未结委托（`jsonb_object_length(body->'orders') > 0`）：

| 当前双账户状态 | 允许的操作 | 被阻断的操作与错误码 |
| :--- | :--- | :--- |
| **有持仓或在途委托（非空账本）** | 保持 `paper`；或切至 **`drain`（只平不买清退）**；调整 `P3` 固定评估/退出回放 | • 直切 `off` 或 `observe` → `409 DUAL_ACCOUNT_NOT_FLAT`<br>• 切换 `experiment` 实验批次 → `409 DUAL_EXPERIMENT_HAS_HOLDINGS`<br>• 关闭 `P1`（`STK_PEN_ENABLED`）或 `P2`（`STK_PEN_SAMPLING`）→ `409 PENETRATION_REQUIRED_BY_DUAL_HOLDINGS` |
| **两轨持仓与委托均已归零（空账本）** | 全部操作开放（切 `off / observe / paper`、切换新实验批次、关闭 `P1 / P2`） | — |

- 若 `drain` 模式在盘中完成最后一笔平仓使两轨归零，系统在页面自动解锁 `off / observe / 切实验批次 / 关 P1-P2`，但不会未经人工确认自动关闭流水线。

### 5.5 盘中红灯双端拦截边界（修正项 #5）

当前系统存在 **双端独立红灯拦截**：
1. **模拟账户端**（[account_v22.py](file:///D:/XTQMT/python/etf_trader/stock_rebuild/modules/strategy_hermes/account_v22.py)）：按修订配置中的 `sys_risk.blocked_slots` 对指定轮次禁买/撤单。
2. **实盘跟随器端**（[live_follow.py](file:///D:/XTQMT/python/etf_trader/stock_rebuild/qmt_bridge/live_follow.py#L351-L410)）：独立读取 Redis `snap:hermes:intraday_risk`，在 `RED` 或快照超时未知（`>180s`）时 Fail-Closed 阻断新开仓与撤回在途买单，且**不读取** `strategy_policies`。

**首批（v1）收敛定稿**：
- `sys_risk.blocked_slots`（五轮禁买轮次）与底层广度触发算子阈值（`a_up_ratio`、`a_panic_limit_down`、`b_drop` 等）在网页上**全部维持只读展示**，防止模拟端单独放开而实盘跟随器拒跟造成双端分叉。
- 仅保留双端行为已完全一致的 **`red_overlay`（红灯持仓保护线收紧卖出）** 在网页开放配置。
- 后续若需开放红灯轮次开关，前置条件为：将生效 `blocked_slots` 写入 Redis 快照并先完成 `live_follow.py` 协同放行协议与双端联调验收。

### 5.6 事务并发、`08:55` 截止撤销、初始化来源、DB 故障与新闻发现归类（修正项 #6）

1. **新闻发现（`HERMES_NEWS_DISCOVERY`）按策略研判输入管理**：
   - 按 [discovery.py](file:///D:/XTQMT/python/etf_trader/stock_rebuild/modules/strategy_hermes/stage2/discovery.py#L72-L84)，`on` 模式会将 `news_led` 板块并入五轮研判方向池（方法切为 `market-discovery-v3`），直接改变研判方向与交易信号。
   - 因此严禁放在「运行状态」页做盘中即时开关，必须归入「ETF 交易规则与风控」，严格走 **`08:55` 截止、`09:00` 盘前切换**（保证单日五轮口径一致、可回溯可审计）。
2. **并发互斥与防覆盖**：
   - 所有写接口统一 `SET LOCAL lock_timeout = '2s'` + `pg_advisory_xact_lock`（按 `ns` 或 `ns:module_key` 序列化）。
   - `preview_id` 摘要绑定：`[ns, schema_version, frozen_revision, config_digest, current_version, top_version, pending_version, effective_date]`。若预览后状态发生变化（如他人提交或跨 `08:55` 截止），提交直接返回 **`409 PREVIEW_EXPIRED`**，严禁静默覆盖。
   - 新预约替换旧预约时，旧记录标为 **`SUPERSEDED`**（区分于人工撤销 **`CANCELLED`**），版本号严格单调递增。
3. **重复提交幂等**：
   - `UNIQUE (ns, module_key, preview_id)`（ETF 策略侧沿用 `(ns, preview_id)` 校验）：相同 `preview_id` + 相同 `config_digest` + 相同 `reason` 重试幂等返回原版本；异参数复用返回 **`409 POLICY_CONFLICT`**。
4. **`08:55` 后提交与撤销规则**：
   - 交易日 `< 08:55` 提交：计划 `effective_date` 为当日 `09:00`；`>= 08:55` 或非交易日提交：自动顺延至下一交易日 `09:00`。
   - 跨 `08:55` 提交旧预览返回 `409 PREVIEW_EXPIRED` 并提示重新预览确认新日期。
   - 对 `effective_date == 今日` 且当前时间 `>= 08:55` 的预约**禁止撤销**（返回 `409 POLICY_CUTOFF`）；唯一例外：当预约因 `deferred`（如 `PENDING_BUY`）挂起尚未应用时，允许人工撤销解挂。
5. **初始化值来源（单源固化，杜绝双源漂移）**：
   - ETF 策略 `P0` 基线唯一来源：`v22_accounts.body["strategy_revision"]` 账本已存快照。
   - `module_runtime_policies` 各 `module_key`：仅在该 `(ns, module_key)` 行数为 `0` 时，由 Worker 启动引导事务（持咨询锁）一次性将进程当前环境变量值固化写入 `version = 0, status = 'APPLIED', reason = 'INIT_FROM_ENV'`；一旦 `v0` 落库，后续重启与运行时**永远只认数据库记录**，环境变量不再参与覆盖。
6. **数据库故障降级（严禁回退读 `.env`）**：
   - 管理 API 读写遇数据库异常或锁超时：直接失败返回 `503 SERVICE_UNAVAILABLE` / `409 LOCK_TIMEOUT`。
   - Worker 盘前 `_premarket` 遇数据库异常：事务整体回滚，维持 Fail-Closed 阻断当日开仓决策直至重试成功。
   - `ManagedLaneSupervisor` 轮询数据库失败：**严禁回退读取 `.env` / `automation.env`**；保持内存 `last_known_applied` 状态不变（不盲目启停），连续失败超过阈值上报 `CONFIG_SYNC_DEGRADED` 健康状态与告警。

### 5.7 API 接口清单（统一前缀 `/api/v2/workspace`）

| 方法与路径 | 用途 |
| :--- | :--- |
| `GET /strategy-policy` | 返回 `etf-policy-2` 当前生效、默认、待生效、历史及只读 `sys_risk` |
| `POST /strategy-policy/preview` / `POST /strategy-policy` / `POST /strategy-policy/cancel` | 延续预览 → 预约 → 撤销链路（含 `08:55` 截止、幂等与存量持仓影响清单） |
| `GET /module-policies` | 返回 `stock_penetration`、`stock_dual`、`news_discovery`、`qq_push` 生效版本、待生效/待回执、双账户持仓计数与 Worker 督导器状态 |
| `POST /module-policies/preview` | 校验依赖、双账户清退约束与切换模式（`IMMEDIATE` vs `PREMARKET`），生成 `preview_id` |
| `POST /module-policies` | 提交即时下发（置 `PENDING_ACK`）或盘前预约（置 `SCHEDULED`） |
| `POST /module-policies/cancel` | 撤销未过 `08:55` 截止的盘前预约 |

---

## 六、分阶段实施与验收路线图

| 阶段 | 工作内容 | 验收标准 |
| :--- | :--- | :--- |
| **Phase 1：迁移与后端内核** | 新增 `migrations/0035.sql`；`strategy_policy.py` 升级 `etf-policy-2` 并实现 `normalize_policy(raw, frozen_revision)`；实现 `module_runtime_policies` 服务、`ManagedLaneSupervisor` 四态生命周期与回执、`drain` 清退锁校验；`news_discovery` 改为盘前策略读取；去除生产只读二次锁 | 迁移脚本与单测全量通过；`etf-policy-1` 旧快照回放零差异；覆盖幂等/并发 `409`/跨 `08:55`/非空清退阻断/DB 故障不回退 `.env` 全部边界单测 |
| **Phase 2：前端统一收口** | 新增「ETF 交易规则与风控」「个股策略与模块开关」两页；升级「运行状态与开关总览」；研究页移除底部编辑区并增加摘要跳转条；补齐回执等待态与清退禁用引导；更新 Node UI 测试 | `node --check` 与全部 UI 测试通过；桌面与窄屏核对无“留空即关闭”与无提示二次锁 |
| **Phase 3：调测服全链路验收** | 部署 `106.53.186.201`，用真实盘后数据跑：修改 `v226` 参数与 `news_discovery` → 预览/预约/`09:00` 切换 → 存量持仓与隔夜止损复核验证 → 局部评估与组合重放 → 双账户非空阻断 → `drain` 清退归零 → 免重启关停/重启穿透流水线与回执 | 全链路真实数据零报错；截图核验各页交互与回执状态 |
| **Phase 4：执行服无感升级** | 盘后备份库与 `.env` → 执行 `0035.sql` → 推送并切换镜像 → 启动自动固化 `v0` 基线 → 核验网页总览、25 条规则状态与本机 QMT 链路只读状态 | 容器与 systemd 全部健康；`v22_accounts` 与实盘跟单账本无损；次日 `09:00` 正常自动切换 |

---

## 七、最终确认项

审阅意见第 1–6 项已全部按技术规范定稿写入本方案（`0035.sql`、冻结快照兼容与存量作用域、督导器四态与回执、双账户先清退再关闭/切换、红灯轮次与算子阈值首批只读、事务并发/`08:55` 撤销/单源初始化/DB 故障不回退及新闻发现归入 `09:00` 盘前策略输入）。

仅剩 1 项界面编排偏好待您拍板，确认后即可启动 Phase 1 开发：

- **ETF 策略页面结构**：
  - **选项 A（推荐）**：保留 **「ETF 交易规则与风控」+「ETF 止盈止损门限」两个并列菜单**（与「个股策略管理」两页完全对称，单页信息密度适中）。
  - **选项 B**：合并为一个「ETF 策略中心」菜单，内部用顶部 Tab 切换「交易规则与风控 / 止盈止损门限」。
