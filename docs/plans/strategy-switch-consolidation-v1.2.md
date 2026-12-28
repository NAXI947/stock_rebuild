# 策略与模块开关整合方案（v1.2 定稿）

- **状态**：工程契约已全部定稿，待确认启动 Phase 1 开发（方案阶段，未改动代码与数据库）
- **修订说明**：`v1.2`（2026-12-28）全量合入 [strategy-switch-consolidation-v1.1-review.md](file:///C:/Users/25828/OneDrive/Desktop/strategy-switch-consolidation-v1.1-review.md) 中的 `F1–F5`、6 处事实/交叉引用修正与验收发布条款，并补齐代码全量核查新发现的 4 项跨容器/实盘耦合约束（`N1–N4`）。`strategy-switch-consolidation-v1.1.md` 原样保留，确保复核报告行号引用有效。
- **适用范围**：`stock_rebuild` Web 工作台（`股票研究` / `系统管理`）、后端策略与模块配置层、调测服 `106.53.186.201` 与执行服 `36.134.112.19`
- **明确排除项**：**QMT 实盘跟单接入 / 暂停 / 急停**继续保留在本机 Windows 交易控制台（`qmt_bridge/sync_panel.py`），本次不做迁移或改造；Web 仅只读展示在线状态与模式。
- **界面编排定稿**：采用 **菜单 A** ——「ETF 策略管理」下并列 **「ETF 交易规则与风控」+「ETF 止盈止损门限」** 两页，与「个股策略管理」严格对称。

---

## 一、设计目标与边界原则

1. **「股票研究」纯只读**：研究与追踪页只展示统计、规则贡献、回放曲线与事件明细，移除底部编辑表单；页头提供当前生效版本摘要与 `[前往策略配置 →]` 快捷跳转。
2. **「系统管理」统一收口**：所有云端策略开关、参数矩阵、研判输入模式、模块运行模式与预约/撤销/回执/历史版本统一收归 Web「系统管理」。
3. **本机交易控制台守住实盘闸门**：`ACTIVE` / `EXIT_ONLY` / `STOPPED` / 本地急停继续由本机 Windows 交易控制台独立掌控。
4. **环境变量退回基础设施与首次引导源**：`.env` 与 `automation.env` 仅承载数据库、Redis、密钥、端口、目录、外部 API 凭证与基础设施开关；数据库固化 `v0` 后，运行时只认数据库记录，严禁回退读环境变量。

---

## 二、全系统策略与模块开关现状盘点

| 类别 | 开关 / 参数 | 功能说明 | 当前位置 | 目标去向与生效规则 |
| :--- | :--- | :--- | :--- | :--- |
| **已规范标杆** | `exit_thresholds` | ETF 三档 ATR 止损、保本、目标止盈、移动回撤、滞涨与持有上限 | Web「系统管理 → ETF止盈止损门限」 | 保留于「ETF 策略管理 → ETF 止盈止损门限」（`08:55` 截止，`09:00` 生效），与止损恢复互链 |
| **已规范标杆** | `stk_pen_exit_parameter_sets` | 个股主板/创业板/科创板 × 三档硬止损、一/二级移动止盈、炸板回撤 | Web「系统管理 → 个股止盈止损门限」 | 保留于「个股策略管理 → 个股止盈止损门限」；由常驻盘前应用器统一触发（见 §5.4） |
| **藏在研究页底部** | `strategy_policies` 7 类：`caps`、`chase_guard`、`cooldown`、`range_ma20`、`red_overlay`、`band`、`weak` | 三档席位/仓位上限、禁追高、止损冷却、震荡 MA20、红灯叠加卖出、ATR 偏离带、转弱与尾盘修复 | Web「股票研究 → ETF交易规则追踪」底部折叠框 | 迁入「ETF 策略管理 → ETF 交易规则与风控」（`etf-policy-2`，`08:55` 截止，`09:00` 生效） |
| **`.env` 单行 JSON** | `priority_guard`（`v226`） | 全局硬拦截原因 + 额外严格降级范围（档位 **或** 轮次）+ 早盘成交门控（默认 `09:41:15`） | `.env` `MODEL_STRATEGY_REVISION_CONFIG` | 纳入 `etf-policy-2`，于「ETF 交易规则与风控」卡片 B 分组配置（`09:00` 生效） |
| **`.env` 单行 JSON** | `staged_entry`（`v226`） | 弱势 **两批**（`50%+50%`）建仓比例、间隔、回踩 ATR 带、企稳秒数、普通红灯豁免、极端恐慌阈值 | `.env` `MODEL_STRATEGY_REVISION_CONFIG` | 纳入 `etf-policy-2`，严格锁定两批结构以对齐 `live_follow.py`（见 §5.7 `N2`） |
| **`.env` 单行 JSON** | `stop_recovery`（`v226`） | T+0 收盘站回止损线解锁；T+1 隔夜止损复核（**三态 `LEGACY / V226 / DISABLED`**，见 §5.2 `F1`） | `.env` `MODEL_STRATEGY_REVISION_CONFIG` | 纳入 `etf-policy-2`，保留旧版历史语义，不回写旧账本 |
| **`.env` 单行 JSON** | `sys_risk`（五轮禁买 + 算子阈值） | 五轮红灯禁买轮次（`blocked_slots`）与广度触发算子阈值 | `.env` `MODEL_STRATEGY_REVISION_CONFIG` | **首批维持全部只读展示**（双端独立拦截边界见 §5.6） |
| **`automation.env`** | `STK_PEN_ENABLED`、`STK_PEN_SAMPLING`、`STK_PEN_FIXED`、`STK_PEN_EXIT_REPLAY` | 个股穿透流水线四阶段（P1 候选门禁、P2 盘口采样、P3 固定评估、P3 退出回放） | 发布目录 `automation.env` | 迁入 `module_runtime_policies`，经督导器免重启切换并回执；受双账户硬性模式依赖约束（§5.4） |
| **`automation.env`** | `STK_DUAL_MODE`、`STK_DUAL_EXPERIMENT` | 个股双账户（`PURE`/`FUSED`）模式（`off/observe/paper/drain`）及实验批次标签 | 发布目录 `automation.env` | 迁入 `module_runtime_policies`；**`paper → drain` 下一安全帧即时生效**，切 `off/observe`/换批次须先空账本且无在途帧 |
| **`automation.env`** | `HERMES_NEWS_DISCOVERY` | 新闻驱动方向发现模式（`off / shadow / on`）；`on` 将新闻板块并入五轮方向池（`market-discovery-v3`） | `automation.env` / `.env` | **策略研判输入**，移入「ETF 交易规则与风控」，**仅 `08:55` 截止、`09:00` 生效**；由 `backend` 与 `worker` 共读 DB（§5.7 `N1`） |
| **灰度二次锁** | `ENABLE_STRATEGY_POLICY`、`ENABLE_POLICY_SIMULATIONS`、`ENABLE_RULE_DIMENSIONS` | 控制配置页编辑、试算、多维规则统计 | 服务器 `.env` | 默认改为常开，仅保留显式 `false` 的紧急只读熔断并在页头明示原因 |
| **纯通知开关** | `ENABLE_QQ_PUSH` | QQ 任务与告警推送总开关 | `.env` / `automation.env` | 纳入「运行状态与开关总览」在线即时切换；联动通知生产者与 `qq-outbox`（§5.7 `N1`） |
| **本机实盘闸门（不变）** | `ACTIVE / EXIT_ONLY / STOPPED / KILL` | QMT 实盘跟单接入、只卖不买、暂停撤单与急停 | 本机交易控制台（`qmt_bridge/sync_panel.py`） | **保持本机不变**；Web 仅只读展示 |

---

## 三、整合后的 Web 导航结构

```text
股票研究（纯只读分析）
├─ 市场与板块（2 页不变）
├─ 基础信息（3 页不变）
└─ 大盘-板块-ETF穿透-个股穿透
    ├─ ETF交易规则追踪（移除底部编辑区；页头摘要 + [前往策略配置 →]）
    ├─ ETF穿透实盘记账
    ├─ 个股穿透验证（页头摘要 + [前往策略配置 →]）
    └─ 个股交易规则追踪（页头摘要 + [前往策略配置 →]）

系统管理（全部云端配置唯一入口）
├─ 数据与采集（3 页不变）
│   ├─ 数据更新与补采
│   ├─ ETF 数据采集
│   └─ ETF 映射与白名单
├─ ETF 策略管理
│   ├─ ETF 交易规则与风控  【迁入+扩容+研判输入+试算】
│   └─ ETF 止盈止损门限    【保留+互链】
├─ 个股策略管理
│   ├─ 个股策略与模块开关  【新建+依赖与清退约束+回执】
│   └─ 个股止盈止损门限    【保留+常驻盘前应用】
└─ 系统运行
    └─ 运行状态与开关总览  【总览表+QQ推送+QMT只读状态】
```

---

## 四、分页面详细设计

所有「系统管理」策略配置页统一沿用 [exit-thresholds.js](file:///D:/XTQMT/python/etf_trader/stock_rebuild/web/exit-thresholds.js) / [stock-exit-thresholds.js](file:///D:/XTQMT/python/etf_trader/stock_rebuild/web/stock-exit-thresholds.js) 的五段式布局（页头状态徽标与操作栏 → 4 张 KPI 卡 → 分组矩阵/开关与 `is-changed` 高亮 → 预览影响/原因勾选提交 → 版本历史/回执与口径折叠区）。

### 页面 1：`系统管理 → ETF 策略管理 → ETF 交易规则与风控`

- **首屏解耦加载（`N4`）**：`GET /strategy-policy` 直接返回策略状态与 `available_journal_range`（不并发拉取全量 `/restriction-impacts`）；仅当用户点击 `局部评估` 时按需加载规则事件明细。
- **卡片 A · 三档仓位上限（`caps`）**：弱势 / 震荡 / 强势席位数（1–8）、总仓 %（10%–95%）、单只 %（10%–50%），实时显示占用、预占与下一笔预算。
- **卡片 B · 入场过滤、顺位与早盘门控**：
  - 禁追高（`chase_guard`）：三档 ×（当日涨幅、日高涨幅），每格为 **`启用开关 + 阈值 %`**（禁止“留空即关闭”）。
  - 震荡档 MA20 日线多头过滤（`range_ma20`）、硬止损当日冷却模式（`cooldown`）、ATR 价格偏离带（`band`）。
  - **顺位一致性硬拦截（`priority_guard`）** —— 按 [account_v22.py:849-861](file:///D:/XTQMT/python/etf_trader/stock_rebuild/modules/strategy_hermes/account_v22.py#L849-L861) 准确拆分为两组：
    1. **全局硬拦截原因（`hard_block_reasons`）**：在**所有档位与所有轮次**均生效（默认 `PRIORITY_NOT_GIVEN`、`RATIONALE_CONTRADICTION`、`CARRIER_DIVERGENT`），例如强势档 `10:35` 命中也会拦截。
    2. **额外严格降级检查范围（满足任一即触发，“或”关系）**：`strict_block_regimes`（默认 `BEAR_DEFENSE`）**或** `strict_block_slots`（默认 `09:35`）。例如强势档 `09:35` 与弱势档 `10:35` 均会进入严格降级检查，命中普通降级警告或回退标志即返回 `SKIP_PRIORITY_DEMOTED`。
  - **早盘成交时间门控（`morning_fill_after`）**：总开关 + 最早允许成交时间（默认 `09:41:15`）。
- **卡片 C · 弱势分批建仓、研判输入与盘中红灯**：
  - **弱势分批建仓（`staged_entry`）**：总开关、生效档位、**两批比例**（数组长度固定为 `2`，首批范围 `30%–70%`，和为 `100%`）、最短间隔交易秒数、回踩 ATR 倍数/上下限、反弹幅度、企稳秒数、确认最高涨幅 ATR 倍数、普通红灯豁免补仓开关、极端恐慌拦截阈值。
  - **新闻驱动方向发现（`news_discovery`，策略研判输入）**：单选 `off` / `shadow` / `on`（`on` 切换为 `market-discovery-v3`）；**仅支持 `08:55` 截止、`09:00` 盘前切换**；若错过首轮冻结则自动延期下一交易日（见 §5.5）。
  - **盘中系统性风险红灯**：`red_overlay`（红灯持仓保护线收紧卖出，可配置）；`sys_risk.blocked_slots` 与底层广度触发阈值首批**全部只读展示**（详见 §5.6）。
- **卡片 D · 转弱退出与止损恢复**：
  - AI 转弱与尾盘修复（`weak` 5 项独立开关）；
  - **T+0 收盘站回止损线解锁（`stop_recovery.t0_close_unlock`）**：开关 + 解锁缓冲 % + 要求站上均价开关；
  - **T+1 隔夜止损早盘复核（`stop_recovery.overnight_review_mode`）**：对外展示简洁选项 —— `启用新版复核（V226，截止 09:45）` / `沿用旧版复核（LEGACY，截止 09:40）` / `主动关闭复核（DISABLED，09:30 开盘直接退出）`；附撤单缓冲 %、复核截止时间、止损上移底线比例与缓冲 %。
- **内嵌试算区**：明确标注哪些字段支持 `局部评估`（仅静态 `ENTRY_BLOCK` 规则），哪些字段变化**必须通过 `组合重放`（`PORTFOLIO`）评估**（`staged_entry`、`stop_recovery`、`morning_fill_after`、`priority_guard`）。

### 页面 2：`系统管理 → ETF 策略管理 → ETF 止盈止损门限`

- 保持现有 [exit-thresholds.js](file:///D:/XTQMT/python/etf_trader/stock_rebuild/web/exit-thresholds.js) 交互，页头增加互链至「ETF 交易规则与风控」的止损恢复规则。

### 页面 3：`系统管理 → 个股策略管理 → 个股策略与模块开关`

- **卡片 A · 个股穿透流水线（P1–P3）**：`P1 穿透候选与门禁`（总开关）、`P2 盘口采样`、`P3 T+1 固定收益评估`、`P3 模拟退出回放` 联动开关。实时展示 Worker 督导器状态（`STOPPED / STARTING / ACTIVE / DRAINING / DRAINING_STUCK / INFRA_UNAVAILABLE`）与最新回执时间。
- **卡片 B · 个股双账户（PURE / FUSED）运行控制**：
  - 顶部并列显示两项关键状态：
    1. **门限版本双显（`dual_service.py:151`）**：「个股门限表当前生效版本 `vX`」与「当前双账户实验 `setup` 冻结采用版本 `vY`（新建/切换新实验批次时才采用最新门限）」。
    2. **账本与模式状态**：两轨持仓数、在途委托数、是否有在途采集帧；若处于 `drain` 模式，明确区分 **`APPLIED` 回执态（“已停新买，进入清退”）** 与 **清退进度（“清退中：剩余 N 持仓 / M 委托” → “已清空”）**。
  - 模式单选：`off` / `observe` / `paper` / `drain`；
  - **生效节奏**：
    - `paper → drain`：**下一安全帧即时生效（`IMMEDIATE`）**，立即停止当日后续新买（并由 `checkpoint()` 复核拦截在途采集帧的新买单，见 §5.3）；
    - `off ↔ observe`：即时生效（`IMMEDIATE`），等待 Worker 回执；
    - 涉及进入 `paper` 或切换 `experiment` 实验批次：强制 `08:55` 截止、`09:00` 盘前切换（`PREMARKET`）。
  - **前端防误操作锁定**：双账户处于 `observe / paper / drain` 或非空账本时，禁用关闭 `P1` / `P2`；非空账本时禁用切 `off` / `observe` 与换实验批次，提示“请先切 `drain` 清退归零，并将双账户设为 `off` 后再关闭 P1/P2”。
- **卡片 C · 个股冻结研究参数（只读）**：展示 `v1.4` 追高线、`ADV5` 门槛、Top15 成分股范围、滑点与费率 bps。

### 页面 4：`系统管理 → 个股策略管理 → 个股止盈止损门限`

- 保持现有 [stock-exit-thresholds.js](file:///D:/XTQMT/python/etf_trader/stock_rebuild/web/stock-exit-thresholds.js) 原样；其到期应用迁移至常驻盘前应用器（见 §5.5）。

### 页面 5：`系统管理 → 系统运行 → 运行状态与开关总览`

顶部新增 **「策略与链路接入总览表」**（包含 `ETF 交易规则与风控`、`ETF 止盈止损门限`、`个股穿透流水线`、`个股双账户`、`个股止盈止损门限`、`QQ 推送开关` 与只读 `QMT 实盘跟单链路`）。若 `v0` 配置为开启但基础设施缺失，显示 **`配置为开 · 基础设施未就绪（未运行）`**。

---

## 五、后端架构与关键工程契约

### 5.1 迁移文件 `0035.sql` 与数据库约束（`F3` / `F5`）

依据 [postgres.py:91](file:///D:/XTQMT/python/etf_trader/stock_rebuild/modules/strategy_hermes/stage2/postgres.py#L91) 匹配规则 `[0-9][0-9][0-9][0-9].sql`，唯一合法迁移路径为 **`modules/strategy_hermes/stage2/migrations/0035.sql`**（仅做增量 DDL，落库后禁止修改）：

```sql
-- 1. 扩展 strategy_policies，显式记录策略格式校验器版本（兼容既有 etf-policy-1 记录）
ALTER TABLE stock_v4_stage2.strategy_policies
    ADD COLUMN IF NOT EXISTS validator text NOT NULL DEFAULT 'etf-policy-1';

-- 2. 模块运行时策略表（单活 APPLIED / 单待回执 PENDING_ACK / 单预约 SCHEDULED）
CREATE TABLE IF NOT EXISTS stock_v4_stage2.module_runtime_policies (
    ns              text        NOT NULL,
    module_key      text        NOT NULL CHECK (module_key IN ('stock_penetration','stock_dual','news_discovery','qq_push')),
    version         integer     NOT NULL,
    status          text        NOT NULL CHECK (status IN ('APPLIED','SCHEDULED','SUPERSEDED','CANCELLED','PENDING_ACK','ACK_FAILED')),
    apply_mode      text        NOT NULL CHECK (apply_mode IN ('IMMEDIATE','PREMARKET')),
    config          jsonb       NOT NULL,
    digest          text        NOT NULL,
    preview_id      text        NOT NULL,
    attempt_id      text,
    lease_until     timestamptz,
    deferred        text,
    reason          text        NOT NULL,
    operator        text        NOT NULL DEFAULT 'workspace',
    submitted_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    effective_date  date,
    applied_at      timestamptz,
    cancelled_at    timestamptz,
    UNIQUE (ns, module_key, preview_id),
    PRIMARY KEY (ns, module_key, version)
);

CREATE UNIQUE INDEX IF NOT EXISTS module_policy_one_applied
    ON stock_v4_stage2.module_runtime_policies (ns, module_key)
    WHERE status = 'APPLIED';
CREATE UNIQUE INDEX IF NOT EXISTS module_policy_one_pending_ack
    ON stock_v4_stage2.module_runtime_policies (ns, module_key)
    WHERE status = 'PENDING_ACK';
CREATE UNIQUE INDEX IF NOT EXISTS module_policy_one_scheduled
    ON stock_v4_stage2.module_runtime_policies (ns, module_key)
    WHERE status = 'SCHEDULED';

-- 3. Worker 执行回执表（记录成功、失败及被丢弃的迟到回执）
CREATE TABLE IF NOT EXISTS stock_v4_stage2.module_runtime_receipts (
    ns              text        NOT NULL,
    module_key      text        NOT NULL,
    version         integer     NOT NULL,
    attempt_id      text        NOT NULL,
    worker_boot_id  text        NOT NULL,
    lane_state      text        NOT NULL CHECK (lane_state IN ('STOPPED','STARTING','ACTIVE','DRAINING','DRAINING_STUCK','INFRA_UNAVAILABLE')),
    outcome         text        NOT NULL CHECK (outcome IN ('APPLIED','ACK_FAILED','STALE_IGNORED')),
    detail          jsonb       NOT NULL DEFAULT '{}'::jsonb,
    acked_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (ns, module_key, version, attempt_id, worker_boot_id),
    FOREIGN KEY (ns, module_key, version)
        REFERENCES stock_v4_stage2.module_runtime_policies (ns, module_key, version)
);
```

### 5.2 历史快照兼容：隔夜止损复核三态语义与跨修订回放（`F1`）

对照 [ratchet_v22.py:897-941](file:///D:/XTQMT/python/etf_trader/stock_rebuild/modules/strategy_hermes/ratchet_v22.py#L897-L941)，`v225` 已有独立的早盘隔夜止损复核（`09:30–09:40`，非急跌样本在 `09:31` 返回 `WAIT`），**严禁**把旧版本统一展开为代表“开盘直接退出”的 `False`。

内部统一使用三态枚举 **`overnight_review_mode ∈ {"LEGACY", "V226", "DISABLED"}`**：

- `"LEGACY"`：沿用 `v221–v225` 逻辑（`09:30–09:40` 复核，撤单须满足 `price >= cost`、`price >= trigger * 1.02`、`> VWAP`；未满足在 `09:31` 返回 `WAIT`）；
- `"V226"`：沿用 `v226` 逻辑（`09:30–overnight_review_deadline` 复核，撤单须满足 `> stop_loss_price * (1 + buffer)` 且 `> VWAP` 并锁死 `overnight_stop_floor`）；
- `"DISABLED"`：仅在用户于 `etf-policy-2` 主动关闭复核时写入，跳过早盘 `WAIT/CANCEL` 复核，非急跌挂单亦于 `09:30` 首个有效行情直接撮合退出。

**只读解析矩阵 `normalize_policy(raw_policy, validator, frozen_revision)`**（**绝不回写**原始 `policy` JSON、`digest`、`v22_accounts` 历史或 `strategy_journal`）：

| 场景 | `overnight_review_mode` | `t0_close_unlock` | `priority_guard` / `staged_entry` | `chase_guard` 默认源 |
| :--- | :--- | :--- | :--- | :--- |
| `frozen_revision < v226` + (`P0` 或 `etf-policy-1`) | **`"LEGACY"`** | `False` | `False` | `frozen_revision`（`v224/v225`） |
| `frozen_revision >= v226` + (`P0` 如当前线上 `P0+v226` 或 `v226` 下保存的 `etf-policy-1`) | **`"V226"`** | `True` | 取 `frozen_revision` 快照 | `frozen_revision`（`v226`） |
| `etf-policy-2` | 取 JSON 显式值 | 取 JSON 显式值 | 取 JSON 显式值 | 取 JSON 显式值 |

- **跨修订回放**：`policy_simulations.replay()` 在回放循环中遇 `kind == "strategy_revision"`（[v22_replay.py:67](file:///D:/XTQMT/python/etf_trader/stock_rebuild/modules/strategy_hermes/stage2/v22_replay.py#L67)）时同步更新当前 `active_revision`，后续事件的 `P0` / `etf-policy-1` 衍生字段按新 `active_revision` 解析，**不把整个回放窗口锁死在 `opening` 起始修订上**。
- **存量状态作用域**（对齐 `account_v22.py:1388-1399`）：
  - 在途 `BUY`/`ADD`/`queue`/`add_budget`：正常日 `14:55` `cutoff()` 已归零释放；异常跨夜时 `strategy_policy.due()` 置 `deferred="PENDING_BUY"` 顺延，绝不强切。
  - 跨夜持仓：`caps` 与入场/分批规则仅管切换后的新单；`red_overlay`、`weak`、`stop_recovery` 在不突破持仓开仓版本基线能力下按新策略执行，预览卡片显式列出受影响存量持仓代码。
  - 跨夜 `EXIT`/`REDUCE` 挂单：保留原挂单、`fee_binding` 与 `trigger_price`；隔夜 `STOP_LOSS_HIT` 按上述三态执行。

### 5.3 双账户硬性依赖、全局锁顺序、在途帧版本复核与 PG 16.15 SQL（`F2` / `F5`）

1. **硬性运行模式依赖**：
   - 有效 `stock_dual.mode ∈ {"observe", "paper", "drain"}`（或存在进入上述模式的 `PENDING_ACK` / 到期 `SCHEDULED`）期间，**`P1 (STK_PEN_ENABLED)` 与 `P2 (STK_PEN_SAMPLING)` 必须保持开启**；空账本同样不允许在 `stock_dual != "off"` 时关闭 `P1` / `P2`。
   - 开启 `observe/paper/drain` 时，必须同时校验 `P1=True`、`P2=True`、采集基础设施就绪（非 `INFRA_UNAVAILABLE`）与交易日历有效。
   - 关闭 `P1/P2` 前提：`stock_dual` 已为 `APPLIED="off"`、两轨空账本、且无在途采集帧。
2. **全局固定锁顺序（消除死锁与竞态）**：
   - 所有跨模块写路径、`PremarketPolicyApplier`、`checkpoint()` 与回执落库统一按顺序获取：
     1. `pg_advisory_xact_lock(hashtextextended(ns || ':module_policies', 0))`
     2. 读取并复核当前 `current_experiment`
     3. 按字典序获取 `pg_advisory_xact_lock(hashtextextended(ns || ':dual:' || exp, 0))`（涉及实验切换时同时锁定旧/新两个实验）
3. **采集帧冻结 `config_version` 与 `checkpoint()` 提交前复核（[dual_service.py:70,102,196](file:///D:/XTQMT/python/etf_trader/stock_rebuild/modules/stock_penetration/dual_service.py#L70)）**：
   - `dual_service.tick()` 在发起 HTTP `FrameBatch` 采集前冻结 `(pen_version, dual_version, dual_mode, experiment)`；
   - 进入 `checkpoint()` 事务后按上述锁顺序重读数据库最新配置与 `PENDING_ACK` 状态：
     - 若 `experiment` 已变更、`dual_mode == "off"`、或 `P1/P2` 正在 `DRAINING / STOPPED`：**丢弃该陈旧帧的账本写入**（零新单、零持仓变更）；
     - 若采集期间发生 `paper → drain`（或存在 `drain` 的 `PENDING_ACK`）：**剥离本帧所有新 `BUY` 委托**，仅保留已有持仓盯市、退出单撮合与在途买单撤单。
4. **PG 16.15 合法空账本校验与损坏账本 Fail-Closed（`F5`）**：
   - 彻底移除 PostgreSQL 16.15 不存在的 `jsonb_object_length()`（`SQLSTATE 42883`）。
   - 在事务锁内执行三分类判定：
     - **无行** → `UNINITIALIZED_FLAT`（视为未建账，持仓 `0` / 委托 `0`）；
     - **结构损坏**（不满足 `jsonb_typeof(body) = 'object' AND jsonb_typeof(body->'positions') = 'object' AND jsonb_typeof(body->'orders') = 'object'`）→ **`500 DUAL_LEDGER_CORRUPTED`** Fail-Closed，严禁当成空账本；
     - **正常对象** → 用 `(body->'positions' <> '{}'::jsonb OR body->'orders' <> '{}'::jsonb)` 判非空，用 `(SELECT count(*) FROM jsonb_object_keys(body->'positions'))` 与 `(SELECT count(*) FROM jsonb_object_keys(body->'orders'))` 展示计数。
5. **进入 `STOPPED` / 换实验前二次复核**：督导器在写入回执前重新执行上述账本校验与无在途帧核验；若发现竞态暴露，则落库 `ACK_FAILED (EXPOSURE_CREATED_DURING_FLIGHT)` 并保持维护运行。

### 5.4 Worker 督导器生命周期、单活回执 CAS 与重启恢复（`F3`）

- **常驻可控督导器（`ManagedLaneSupervisor`）**：只要基础设施就绪即常驻挂载控制器（关闭态 `STOPPED` 下零外部 HTTP 请求、零业务写库）；缺失依赖固定报 `INFRA_UNAVAILABLE`，UI 灰显开启按钮。
- **并发 `IMMEDIATE` 策略（明确选定 `BUSY` 拒绝）**：同一 `(ns, module_key)` 存在有效租约（`lease_until > now()`）的 `PENDING_ACK` 行时，新 `IMMEDIATE` 请求直接返回 **`409 MODULE_SWITCH_IN_PROGRESS`**，禁止重叠启停。
- **CAS 回执推进与防迟到覆盖**：
  - 回执事务严格校验 `WHERE ns=%s AND module_key=%s AND version=%s AND attempt_id=%s AND status='PENDING_ACK'` 且当前进程持有 `ensure_owner()`；
  - 匹配时同事务把旧 `APPLIED` 置 `SUPERSEDED`、新行置 `APPLIED` 并写入 `outcome='APPLIED'`；
  - 任何版本或 `attempt_id` 不匹配的迟到回执仅写入 `outcome='STALE_IGNORED'` 审计记录，**绝不覆盖当前有效配置**。
- **`ACTIVE → ACTIVE` 热变更回执**：`P3` 单项开关变化、`paper → drain` 均走同一 `PENDING_ACK → 应用新版本 → CAS 回执 → APPLIED` 闭环。
- **90 秒收尾超时与进程重启对账**：
  - 关闭/排空超过 `90s` 仍有在途任务未退出：保持 `DRAINING_STUCK`（停止认领任何新任务、**不宣告 `STOPPED`、不启动第二个重复任务**），写回执 `ACK_FAILED (DRAIN_TIMEOUT)` 并触发健康告警。
  - Worker 重启（新 `worker_boot_id`）或租约超时（`lease_until` 设为 `120s`）：启动引导时扫描残留 `PENDING_ACK` 行；前序内存帧已随旧进程销毁，若前置条件满足则直接收敛至目标态并按新 `worker_boot_id` 写入 `APPLIED` 回执，若前置条件不满足（如非空账本冲突）则记 `ACK_FAILED (WORKER_RESTART_ABORTED)` 并继续维持既有 `APPLIED` 状态。
- **`v0` 配置固化与执行就绪分离**：`v0` 初始化写入后，若缺基础设施则同步写入 `lane_state='INFRA_UNAVAILABLE'`，防止“配置显示为开但实际未运行”的假象。

### 5.5 独立常驻盘前应用器与晚启动规则（`F4`）

- 将 [consumer.py:57](file:///D:/XTQMT/python/etf_trader/stock_rebuild/modules/stock_penetration/consumer.py#L57) 中的 `exit_thresholds.apply_due()` 抽离至独立常驻线程/循环 **`PremarketPolicyApplier`**（不依赖 `P1/P2` 或 `qq_lane` 是否开启），统一基于 `Asia/Shanghai` 与 `runtime_calendar` 执行。
- **`09:00:00` 同日确定性应用顺序**：
  1. `stk_pen_exit_parameter_sets`（先更新个股门限，确保同日启动的新双账户实验冻结新门限）；
  2. `stock_penetration`（到期 `P1–P3` 开关）；
  3. `stock_dual`（到期实验切换 / `paper` 开启）；
  4. `news_discovery`；
  5. ETF `_switch_revision` → `_premarket`（`strategy_policies` + ETF `exit_thresholds`）。
- **晚启动（`> 09:00`）规则（`news_discovery` 确定性二选一落地）**：
  - 检视当日 `EXISTS (SELECT 1 FROM stock_v4_stage2.round_tasks WHERE ns=%s AND trade_date=%s)`：
    - **当日尚无轮次启动**（如 `09:12` 恢复，首轮未开始准备）：立即补应用，确保当日全部 5 轮统一采用新模式；
    - **当日已有轮次启动或发布**（如 `10:00` 恢复）：**禁止盘中切换**，将 `effective_date` 顺延至下一交易日并标记 `deferred='MISSED_FIRST_ROUND_CUTOFF'`，当日剩余轮次继续沿用原模式。
  - 每个轮次在 `OctopAnalyst._news()` 开始时冻结 `(news_policy_version, news_mode)` 并写入 `report.discovery`。
- **撤销覆盖延期预约**：`effective_date == 今日` 且 `>= 08:55` 的未延期预约禁止撤销（`409 POLICY_CUTOFF`）；任何 `deferred IS NOT NULL`（含 `PENDING_BUY` 与 `MISSED_FIRST_ROUND_CUTOFF`）的未应用预约均允许人工撤销解挂。

### 5.6 盘中红灯双端拦截边界（准确事实修正）

- **模拟端**（`account_v22.py`）：按 `sys_risk.blocked_slots` 拦截/撤回对应轮次买单，`late_slots` 按修订规则执行。
- **实盘跟随器端**（[live_follow.py:351,392](file:///D:/XTQMT/python/etf_trader/stock_rebuild/qmt_bridge/live_follow.py#L351)）：独立读取 Redis `snap:hermes:intraday_risk`；**当风险快照未知/超时（`>180s`）时仅阻止新买（不自动撤回在途买单）**；**仅在有效 `RED` 时撤回对应的初始在途买单**（普通 `RED` 对二段低位补仓另有豁免）。
- **首批（v1）定稿**：`sys_risk.blocked_slots` 与底层广度触发算子阈值**全部维持只读**；仅开放双端一致的 `red_overlay`（红灯持仓保护线收紧卖出）。后续若开放轮次开关，须先同步 Redis 快照并完成 `live_follow.py` 协同放行协议与联调。

### 5.7 跨容器、二段建仓、规则追踪与事务规范（`N1–N4` + §5.6 完整契约）

- **`N1` · 跨容器单源读取与 `qq_push` 完整停推边界**：
  - `HERMES_TRIGGER_MODE=octop` 下 `NativeRounds → OctopAnalyst._news()` 运行于 **`stock-v4-backend`**（MCP 8001，[runtime.py:127-134](file:///D:/XTQMT/python/etf_trader/stock_rebuild/modules/strategy_hermes/runtime.py#L127-L134)），必须让 `OctopAnalyst._news()` 直接读取 PostgreSQL `module_runtime_policies`，使 `backend` 与 `worker` 共享同一生效版本。
  - `qq_push` 同时控制**全部通知生产者**（`qq_task_notices.py`、`etf_maintenance.py`、`IntradayBreadth`、`LiveV22Worker`、`LiveAccount` 的实时 DB 开关查询，去除启动期静态冻结 `qq_enabled`）与**投递线程 `qq-outbox`**：停推时，生产者停写新 `target='octop'` 任务，在途 RPC 完成当前条，队列中未发送的 `PENDING` 通知标记 `SKIPPED_BY_POLICY`，重新开启后绝不补发积压的历史旧消息。
- **`N2` · `staged_entry` 两批约束**：锁定 `tranche_ratios` 长度固定为 `2`（首批 `0.30–0.70`，和为 `1.00`）；关闭时回退标准 `100%` 单笔建仓（`tranche_count=1`），与 `live_follow.py` 完全兼容。
- **`N3` · 规则追踪与月表联动**：同步更新 `restriction_impacts._rule_live_status()`（覆盖 `PRIORITY_DEMOTION_BLOCK`、`SKIP_ADD_EXTREME_PANIC`、`T0_CLOSE_RECOVERED_CANCELLED`、`SUPERSEDED_BY_STAGED_ADD`、`WEAK_CONFIRMATION_HOLD` 对 `etf-policy-2` 开关的联动）、`policy_events` 与 `tools/monthly_book.py`。
- **事务并发、幂等、`08:55` 截止、初始化与 DB 故障**：
  - `SET LOCAL lock_timeout='2s'` + 全局咨询锁；`preview_id` 绑定 `[ns, schema_version, frozen_revision, config_digest, current_version, top_version, pending_version, effective_date]`，失配返回 `409 PREVIEW_EXPIRED`；替换旧预约标 `SUPERSEDED`；同 `preview_id` 同参幂等，异参返回 `409 POLICY_CONFLICT`。
  - `< 08:55` 当日 `09:00` 生效，`>= 08:55` 顺延下一交易日；`>= 08:55` 禁撤当日未延期预约（`409 POLICY_CUTOFF`）。
  - `module_runtime_policies` 仅在 `(ns, module_key)` 行数为 `0` 时由启动引导事务固化环境变量为 `v0`；此后**永不回退读 `.env` / `automation.env`**。DB 故障下：API 报 `503/409`；盘前事务回滚维持 Fail-Closed；督导器保持内存 `last_known_applied` 并报 `CONFIG_SYNC_DEGRADED`。

### 5.8 API 接口清单（前缀 `/api/v2/workspace`）

- `GET /strategy-policy`（轻量返回，含 `available_journal_range` 与只读 `sys_risk`）、`POST /strategy-policy/preview`、`POST /strategy-policy`、`POST /strategy-policy/cancel`
- `GET /module-policies`（含督导器状态、最新回执、双账户持仓/委托计数及冻结门限版本）、`POST /module-policies/preview`、`POST /module-policies`、`POST /module-policies/cancel`

---

## 六、分阶段实施、验收用例与发布回退

| 阶段 | 核心工作 | 必过验收 |
| :--- | :--- | :--- |
| **Phase 1：迁移与内核** | 新增 `migrations/0035.sql`；`etf-policy-2` + `normalize_policy` 三态矩阵 + 跨修订回放；`module_runtime_policies` + `ManagedLaneSupervisor` + CAS 回执 + `PremarketPolicyApplier`；双账户锁序与 `checkpoint()` 复核；`backend`/`worker` 实时读 `news_discovery` 与 `qq_push`；同步 `restriction_impacts` 与 `monthly_book.py` | 全量单测覆盖以下 6 组强制故障用例：① 空账本+在途采集帧时关闭；② `v1` 迟到回执晚于 `v2`；③ `90s` 收尾超时保持 `DRAINING_STUCK`；④ Worker 重启恢复 `PENDING_ACK`；⑤ `P1=off` 仍执行预约与个股门限；⑥ 首轮后 `10:00` 恢复将 `news_discovery` 顺延次日。另加：PG 16.15 空/非空/损坏账本校验、`v225` 09:31 `WAIT` 兼容探针、幂等/并发/`08:55`/DB 故障不回退测试 |
| **Phase 2：前端收口** | 新增「ETF 交易规则与风控」「个股策略与模块开关」两页；升级「运行状态与开关总览」；研究页移除底部编辑区并加跳转摘要条；更新 Node UI 测试 | `node --check` 与全量 UI 测试通过；桌面/窄屏核验双显冻结门限、`drain` 回执与清退进度分离、`localImpact` vs `PORTFOLIO` 提示 |
| **Phase 3：调测服全链路** | 在 `106.53.186.201` 用真实事件样本（待 `2026-12-29` 线上 `strategy_journal` 落库后补齐验证，缺口按 `PARTIAL/gaps` 显式展示）完整跑通预约、`09:00` 切换、存量持仓与隔夜复核、双账户清退归零、免重启启停与回执 | 真实全链路零报错；截图留存核验 |
| **Phase 4：执行服发布与回退** | 严格基于已验证提交与固定 GHCR 镜像 digest 发布；变更前备份 PostgreSQL、`live_follow.sqlite`（及在途状态对账）、`.env` 与 `automation.env`；执行 `0035.sql` 增量迁移与 `v0` 固化 | 全容器/systemd 健康；账本无损。**回退路径**：`0035.sql` 仅为增量表与默认列，若需回退旧镜像，先确认无 `etf-policy-2` 已生效/预约记录（若有则先通过新版本切回 `etf-policy-1` 兼容字段或停写保护），再切回上一 digest，严禁删表 |

**文档同步清单（按 `CLAUDE.md`）**：随 Phase 1/2 同步更新 `docs/strategy-and-architecture.md`、`docs/strategy-architecture-changelog.md`、`docs/strategy-policy.md`、`deploy/README.md`、`deploy/AUTOMATION.md` 与 `tools/monthly_book.py` 对账口径。
