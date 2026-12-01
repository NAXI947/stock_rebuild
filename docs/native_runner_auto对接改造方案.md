# native_runner 对接 prod/live/auto 改造方案（B）

> 状态：B 方案代码落地 + 联调验收单测全通（2026-12-01）
> 前置：信号桥接器 `signal_bridge.py` 三隐患已修复（见 §1）
> 目标：梳理 Windows 侧 `native_runner` 对接独立 `prod/live/auto` 目录的改造，**两端文件协议与目录结构完全对齐**，触发边界 `dry_run` 起步。

---

## 0. 结论速览

- **新协议，不碰 first-trial**。`first_trial` 是「单账户、单标的、单次限价、人工签发、budget≤5000」的验收入口，蓝图 §2.3/§5 已定死不可复用。auto 走全新 `account_alias=hermes-auto`、`bridge_mode=live`、独立 scope `(prod, live, hermes-auto)`。
- **两端协议字段已在本轮对齐**（见 §3 字段表），桥接器产出的 `order()` 消息可直接被 native_runner 的 `pending` 队列消费，无需改 `protocol.py` 的校验结构（已向后兼容）。
- **native_runner 改造 = 新增一个独立 enrollment + 复用现有 `serve` 主循环**，不是重写。核心工作量在「破开 first-trial 单笔锁死」和「回传终态回执给桥接器解锁」两点。
- **触发边界 `dry_run` 起步**，`semi_auto`/`full_auto` 留配置项，通信跑稳后再切。

---

## 1. 桥接器三隐患修复记录（本轮已完成）

| # | 隐患 | 根因 | 修复 |
|---|------|------|------|
| 1 | 目标份数缩放 vs 单笔限额 | `build_order` 把 Redis 10700 份原样塞 `target_shares`，Windows 侧 `local.py` L237 二次截断，下轮 diff `held<target` 无限补买绕过限额 | 差分前新增 `_scaled_target()`：`live_scale_ratio`（线性缩放）+ `max_position_cny`（单标的金额上限）→ 换算份数向下取整到 100 股，桥接器侧一次性截断 |
| 2 | 动作枚举歧义 | `REDUCE_HALF` 名实不符（实为"卖超额"），`sell_ratio` 硬编码 0.5 暗示半仓 | 枚举改为 `REDUCE_TO`（卖到目标值），显式携带 `target_shares`；`protocol.py` 与 `local.py` 的 `owned` 逻辑同步语义化，`REDUCE_HALF` 保留为 dry_run 遗留枚举向后兼容 |
| 3 | 终态未成后幂等死锁 | `client_order_id=day\|symbol\|action\|target` 确定性，撤单/拒单后持仓仍缺口 → 相同 id 被 `insert or ignore` 永久吞掉 | `_order_id` 增加 `attempt` 序号 → `day\|symbol\|action\|target\|attempt`，终态未成交时新 attempt 生成新 id 可重试；native_runner 账本按 id 幂等（同 id 不重执行、异 id 可重试） |

验证：`tests/test_signal_bridge.py` 22 项全通过；`tests/test_qmt_native`/`test_qmt_first_trial`/`test_qmt_bridge` 51 项全通过（4 项需 PG 集成跳过）。

---

## 2. 两端文件协议与目录结构（完全对齐）

### 2.1 目录结构（执行机侧 `queue_root`）

```
/srv/hermes-qmt-bridge/prod/live/auto/          # 独立 auto 根目录（root:root 0755，与 first-trial 完全隔离）
├── pending/            # 桥接器写入，sftp_qmt_auto 只读 (hermes_bridge:sftp_qmt_auto 2750)
├── control/            # 撤单控制，sftp_qmt_auto 只读 (2750)
├── receipts/           # native_runner 写入，桥接器/执行机只读 (2770) ← 终态回执（解锁信号）
├── receipts_archive/   # 桥接器归档 (2750)
├── heartbeat/          # native_runner 写入，执行机只读 (2770)
├── heartbeat_archive/  # (2750)
├── pending_archive/    # 已消费订单归档 (2750)
├── control_archive/    # (2750)
├── quarantine/         # 协议校验失败隔离 (2750)
└── snapshot/
    └── latest_snapshot.json   # native_runner 写入 (2770)，OpenSSH Chroot 下不可写 / 根目录故落于子目录

# 桥接器状态库（不跨 SFTP，位于执行机本地）:
/var/lib/hermes-signal-bridge/bridge.sqlite    # hermes_bridge:hermes_bridge 0750
```

> 队列集合复用 `transport.QUEUES`（9 个标准队列），无需改传输层。`latest_snapshot.json` 是新增的持仓回传通道，见 §4。

### 2.2 文件协议（`qmt_bridge_v2`，复用现有 `protocol.py`）

桥接器产出的 `order()` 消息（`build_order`）已含以下字段，与 native_runner `ingest`/`local.py` 消费契约一致：

| 字段 | 值 | 说明 |
|------|-----|------|
| `schema_version` | `qmt_bridge_v2` | 复用现有校验 |
| `environment`/`bridge_mode`/`account_alias` | `prod`/`live`/`hermes-auto` | 独立 scope，与 first-trial `(prod,live,first-trial)` 无交集 |
| `client_order_id` | `br-<sha256(day\|symbol\|action\|target\|attempt)[:16]>` | 幂等键，含 attempt 序号 |
| `action_type` | `OPEN_BUY` / `REDUCE_TO` / `CLOSE_ALL` | 语义无歧义（§1 隐患2） |
| `target_shares` | 缩放后份数（100 股整数倍） | 显式数量，native_runner 严格按此执行 |
| `sell_ratio` | `None`(买) / `0.5`(REDUCE_TO) / `1.0`(CLOSE_ALL) | 仅 schema 兼容，非执行依据 |
| `target_amount_cny` | 买单预算 | 与缩放后份数挂钩 |
| `bridge_emit.trigger_boundary` | `dry_run`/`semi_auto`/`full_auto` | 触发边界标记 |

> **native_runner 消费侧改动**：`local.py` L206 的 `owned` 已支持 `REDUCE_TO`（按显式 `target_shares` 执行，不再 `(total//200)*100` 隐式半仓）。这是隐患2在消费侧的落地，已完成。

---

## 3. native_runner 改造清单

### 3.1 破开 first-trial 单笔锁死（核心）

`native.py::binding()` 当前硬约束（L44-56）把 native runner 锁死在单笔验收入口：

```python
from .first_trial import approved
m = cfg['manifest']
approved(m)                                  # 强制走 approved() 校验
require(... cfg['trading_days']==[m['opening_day']] ...)   # 单日锁死
require(approval['approved'] is True and token(approval['parent']) ...)  # 单笔人工签发
```

**改造**：新增 `binding_auto(cfg)`，与 `binding` 平级，对 `account_alias=='hermes-auto'` 走独立校验：
- 去掉 `approved()` 依赖与 `live_trial` 单笔约束；
- 去掉 `trading_days==[opening_day]` 单日锁，改为从配置读交易日集合；
- 保留风控硬约束（`allowed_etfs`、`max_single_buy_cny≤5000`、`max_daily_buy_cny`、`max_daily_buy_count≤6`、`session`、`token≥32`）；
- `broker_live` 模式下仍要求 `sftp` + 无 editor 字段（沿用现有 transport）。

### 3.2 持续多标的自动领单（复用 `serve` 主循环）

`native_runner.run()` → `sync()` → `ledger.run_once(files, ...)` 已是「持续 poll SFTP → ingest pending → execute → 回传 receipts」的循环，**天然支持多标的**（`run_once` 遍历 `pending` 队列所有订单）。auto 无需重写领单循环，只需：

- enrollment 阶段用 `binding_auto` + 独立 `ledger` 路径（`prod/live/auto` 对应的本机 SQLite）；
- 确认 `run_once` 的 `SYMBOL_BUSY` 检查（`local.py` L171）对多标的并发正确（已确认：按 symbol 判断，跨标的互不阻塞）。

### 3.3 回传终态回执 + 持仓快照（解锁在途锁的关键）

桥接器的在途锁解锁需**双条件**：① 终态回执 ② 采集时间晚于回执的新持仓快照（蓝图 §5 阶段B）。

- **终态回执**：`native_runner` 现有 `receipts` 回传机制（`local.py` L403-424）已把 `ORDER_STATE` 终态写到 `receipts` 队列。桥接器需**新增订阅 `receipts` 队列**，识别 `is_final` 回执 → 调 `ledger.record_terminal(symbol, reported_at)`。
- **持仓快照**：`sync()` 的 heartbeat 已带 `positions`（`native_runner.py` L184-186）。新增把 `sample['positions']` 单独落一份 `latest_snapshot.json`（带 `snapshot_at`）到 auto 根目录，供桥接器 `actual_positions()` 读取。桥接器读到新快照 → `record_snapshot(symbol, snapshot_at)`。

> 这两条回传是**纯增量**，不破坏现有 heartbeat/receipts 语义。桥接器侧 `resolve_locks` 已在读这两个时间戳（`bridge_lock.last_terminal_at`/`last_snapshot_at`），本轮已实现。

### 3.4 触发边界三档开关

| 档位 | 行为 | 现阶段 |
|------|------|--------|
| `dry_run` | 桥接器不发真实 order，native_runner 只消费+差分化+落盘 dry_run 报告，不回环下单 | **默认启用** |
| `semi_auto` | 每笔需 operator 确认（`operator_approve`）才放行到回环下单 | 预留 |
| `full_auto` | 信号直达回环下单，仅风控兜底 | 预留，需程序化报告门禁先行 |

`trigger_boundary` 已是配置项（`signal_bridge.example.json` 默认 `dry_run`），native_runner 侧需在 `deny_reason`/`binding_auto` 读取同一配置，dry_run 时强制 `deny_reason` 返回 `DRY_RUN`（不回环下单）。

---

## 4. 端到端数据流（对齐后）

```
执行机 Hermes worker (Redis snap:hermes:*)
        │  目标持仓（模拟份数，如 10700）
        ▼
信号桥接器 signal_bridge.py（执行机侧，独立容器/venv 跑，见 A 方案）
        │ ① 读 latest_snapshot.json（QMT 真实持仓，唯一基准）
        │ ② _scaled_target() 缩放+限额+取整到 100 股
        │ ③ diff 目标 vs 实际 → OPEN_BUY / REDUCE_TO / CLOSE_ALL
        │ ④ 标的级全方向锁 + 双条件解锁 + 快照 TTL
        ▼
SFTP /prod/live/auto/pending/<client_order_id>.json（原子写）
        │
        ▼
Windows native_runner（binding_auto + serve 主循环）
        │ ① ingest pending → SQLite 账本（按 client_order_id 幂等）
        │ ② dry_run: 只记账不下单 / full_auto: 回环 HTTP
        ▼
回环 127.0.0.1:51791 → QMT 模型 passorder 下单
        │
        ▼
柜台回报 → native_runner 回传：
        │  receipts/<id>__rN.json（终态回执）
        │  latest_snapshot.json（新持仓快照）
        ▼
桥接器读到 ①终态 ②新快照 → 双条件解锁 → 下一轮差分
```

---

## 5. 与 A 方案（桥接器部署）的衔接

- **A 方案**：桥接器用**独立轻量容器或独立 venv** 运行，不塞进 `stock-v4-worker`（该容器是 Hermes 生产策略，隔离是硬要求）。只需 `redis-py` 一个依赖 + 对 `/srv/hermes-qmt-bridge/prod/live/auto` 目录读写 + 对 Redis `snap:hermes:*` 只读。
- **顺序**：先 B（协议对齐 + native_runner 改造方案定稿）→ 再 A（桥接器独立部署）→ 端到端 dry_run 联调。
- B 方案定稿后，A 的桥接器 `main()` 已具备 `--observe`（只读诊断）与 `--once`，可直接在独立 venv 里 dry_run 验证差分/锁/TTL，无需等 native_runner 改完。

---

## 6. 待办与验收标准

### 6.1 native_runner 侧与桥接器联调改造项（B 方案已落地）

- [x] `native.py` 新增 `binding_auto(cfg)`、`is_auto(cfg)`，破开 first-trial 单笔锁死并保留风控硬约束（§3.1）
- [x] `native_runner.py` 通过 `binding(cfg)` 分发自动支持 `account_alias=hermes-auto` 独立 enrollment/ledger，且 `sync()` 隔离 `manifest`/`trial_digest`（§3.2）
- [x] `transport.py` + `native_runner.py` 新增 `publish_snapshot` / `build_auto_snapshot`，`sync()` 回传 `latest_snapshot.json`（含 `position_versions`、`position_cycles`）（§3.3）
- [x] `native.py::deny_reason` 增加 `DRY_RUN` / `SEMI_AUTO_WAITING_APPROVAL` 边界短路及 `max_single_buy_cny` 校验（§3.4）
- [x] `signal_bridge.py` 新增 `ingest_receipts()` 消费并归档 `receipts/` + `pending/`、更新终态回执与 `bridge_attempt` 重试计数；同步修复 `observe()` **先缩放后差分**（避免 capped 持仓无限补买/反向差分）及 `build_order()` 预算上限/价格精度（§3.3）
- [x] 新增 `native_runner_auto.example.json`，更新 `signal_bridge.example.json`（`position_version=0`, `budget_cny=5000`）
- [x] 新增端到端验收测试 `tests/test_qmt_auto.py`（12 项全过，含 Stage A 外部白名单单测）+ `tests/test_signal_bridge.py`（22 项全过），共 34 项全通；`tests/test_qmt_first_trial.py` + `tests/test_qmt_bridge.py` 44 项运行通过（4 项需 PG 集成跳过，注：`test_qmt_native.py` 在 Windows 下存在既有 `time.time()` 15.6ms 时钟滴答竞态）
- [x] **阶段 A 模型侧外部白名单**：`embedded_native.py` 新增 `WHITELIST_CONFIG` / `allowed_symbols()`，`auto_windows.py` 提供 `render` CLI（待 QMT 编辑器导入并实测 `QMT_HERMES_AUTO.py`）
- [x] **A 方案执行机独立部署**：`telestock` 已建 `hermes_bridge` + `sftp_qmt_auto`、`/srv/hermes-qmt-bridge/prod/live/auto`、`sshd` 独立 `Match User sftp_qmt_auto`、`/opt/hermes-signal-bridge/.venv`（离线安装 `redis 6.4.0`）、`/etc/systemd/system/hermes-signal-bridge.service`（已重载，暂未开机/启动，待 Windows `native_runner` 就绪后同启）
- [x] **跨机 dry_run 联调预验**：Windows 侧 `SftpFiles` 验证 `sftp_qmt_auto` 对 `pending/` OS 级 `PermissionError` 只读隔离并成功上传 `snapshot/latest_snapshot.json`；执行机 `--observe --once` 实读线上 Redis（`revision=5659`，`159253.SZ: 10700`、`515220.SH: 10000`），`dry_run` 零发单，只读缩放预览按 `live_scale_ratio=0.01` 算得 100 份，且 `pending/` 为空；`stock-v4-worker` 与 `qmt-first-trial-pump` 保持运行未受影响

### 6.2 验收标准（dry_run 联调最小集）

1. 一条真实 Hermes 信号（含 10700 份模拟持仓）从 Redis → 桥接器缩放 → pending → native_runner 领单记账，全程 dry_run 不产生真实订单；
2. 缩放正确：`max_position_cny=5000` 时，10700 份 @1.05 → 目标 4700 份（向下取整），且不会无限补买；
3. 动作枚举：超目标持仓产出 `REDUCE_TO`（显式份数），非 `REDUCE_HALF` 半仓；
4. 终态拒单/撤单后，桥接器以新 `client_order_id` 重试，不死锁；
5. 在途锁：一笔未回传终态期间，同标的任何方向不重复下单；双条件（终态+新快照）满足才解锁。

---

## 7. 关键风险

1. **first-trial 污染**：auto 必须走独立 scope/目录/ledger，任何复用 first-trial 的 `approved()`/`live_trial` 都会污染已跑通的首单实盘基线。方案 §0 已明确隔离。
2. **Redis 10700 份是模拟仓位**：缩放比例 `live_scale_ratio` 需人工标定（模拟杠杆 vs 实盘资金），标错会导致实盘仓位过大/过小。建议 dry_run 阶段用 `--observe` 反复核对缩放后份数再定档。
3. **程序化交易报告**：`full_auto` 放量门禁，不阻塞 dry_run/semi_auto 通信联调。
4. **快照 TTL**：`latest_snapshot.json` 若 native_runner 离线 >30s，桥接器停止差分（宁漏单不错单），这是设计行为而非 bug。

---

## 8. 明日开盘前实盘验证操作清单（2026-12-02）

### 8.1 `hermes-auto` 自动链路就绪与开盘验证（独立，不影响 `first-trial`）

已完成部署与常驻的组件：
- 本机配置与模型：`%LOCALAPPDATA%\HermesQmtBridge\hermes-auto\panel.json`（`trigger_boundary: "dry_run"`、`port: 51792`）、`native.sqlite`（已 `enroll`）、`QMT_HERMES_AUTO.py`（外部 JSON 白名单驱动）。
- 本机控制台与回环：`D:\XTQMT\python\etf_trader\启动自动联调控制台.cmd` 已启动，`native_runner serve` 正在监听 `127.0.0.1:51792`。
- 执行机桥接服务：`telestock` 上 `hermes-signal-bridge.service` 已 `enable --now` 并处于 `active (running)`（`dry_run` 零发单）。

明日开盘前/开盘时操作步骤：
1. **导入并激活模型**：在 QMT 策略编辑器导入 `%LOCALAPPDATA%\HermesQmtBridge\hermes-auto\QMT_HERMES_AUTO.py` 并运行（先确认 `127.0.0.1:51792` 控制台已开启；QMT 客户端约 30 秒一次的 `onIllegalIPFind` 巡检仍可能在运行中强停模型，见 §8.4）。
2. **确认双端连通**：
   - `hermes-auto` 控制台显示「接收程序：已连通」「QMT 模型：已就绪」。
   - 执行机核对 `/srv/hermes-qmt-bridge/prod/live/auto/snapshot/latest_snapshot.json` 已由本机上传刷新；执行 `su -s /bin/bash hermes_bridge -c "cd /opt/hermes-signal-bridge && .venv/bin/python -m qmt_bridge.signal_bridge --config config.json --observe --once"` 确认 `snapshot_fresh: true`。
   - **已有持仓隔离保护**：首单持仓 `159805.SZ` 不在 `hermes-auto` 的 `allowed_etfs` 白名单内，桥接器会以 `NOT_IN_WHITELIST` 自动跳过，不会误卖 `first-trial` 持仓。
3. **盘中 `dry_run` 观察（09:30–11:30）**：保持 `trigger_boundary: "dry_run"`，观察真实盘口下的 `latest_snapshot.json`、心跳及 `--observe` 缩放计算是否稳定无报错；需要切换 `semi_auto`/`full_auto` 前须另行人工确认。

### 8.2 `first-trial` T+1 卖出闭环（独立入口，勿混用）

- `HERMESFIRST1201` 与 `%LOCALAPPDATA%\HermesQmtBridge\live-trial`（端口 `51791`）保留原样，专门用于明日 `159805.SZ` 100 份 T+1 解锁卖出验收。

### 8.3 四端代码一致性基线

- 完整仓库位于测试服务器（`106.53.186.201:/opt/workspace/stock-v4-source`）、GitHub（`NAXI947/stock_rebuild` `main`）与执行服务器（`36.134.112.19:/opt/stock-v4-source`），本机 Windows（`D:\XTQMT\python\etf_trader`）仅部署 QMT 桥接子集。
- `qmt_bridge/`、`tests/` 与文档改动均已同步至测试服务器、GitHub `main` 与执行服务器 `/opt/stock-v4-source`，且 `/opt/hermes-signal-bridge/qmt_bridge/` 与主线 SHA-256 一致。

### 8.4 实测阻塞记录：第一创业大 QMT `onIllegalIPFind` 30 秒巡检限制（2026-12-01）

1. **现象**：模型 `HERMESAUTO1201` 运行中被强制停止，QMT 弹出「非法IP：127.0.0.1:51792」。`D:\XTQMT\userdata\log\XtClient_20261201.log` 记录 `TC::CStrategyTradeManager::onIllegalIPFind` 与 `try stop` 同毫秒出现，模型日志随后输出 `KeyboardInterrupt: 策略被手动停止`，堆栈停在 `poll_native` 的 HTTP 读取（`recv_into`）。
2. **命中记录**：`HERMESFIRST1201`（`51791`）当日 7 次（10:15、11:45、13:32 两次、13:36、13:52、14:04）；`HERMESAUTO1201`（`51792`）4 次（18:48:29、19:08:50、19:12:50、19:13:20）。停止前存活 17 秒至约 19.5 分钟。最后两次间隔 30 秒，对应客户端约 30 秒一次的连接巡检。
3. **服务端排除**：`127.0.0.1:51792` 持续监听，`/v1/native/config` 本机实测 12–18 ms；强停前模型已成功轮询（19:12:33 起 18 次、19:12:54 起 26 次），执行机 `snapshot/latest_snapshot.json` 持续刷新并带 4 只 ETF 实时盘口。强停来自 QMT 客户端，与桥接代码无关。
4. **对状态机的影响**（`native.py`）：重启后 `boot` 变化或断连超 5 秒，记 `MODEL_RESTART` 并把开关切为 `PAUSED`，需在控制台恢复；`SUBMIT` 下发后、柜台回报前被停且超过 5 秒，记 `UNKNOWN_BROKER_SUBMISSION` 并切 `STOPPED`；撤单窗口内被停会错过自动撤单。
5. **已排除**：① 把策略迁入 QMT 内置 Python——执行服务器策略依赖大体量数据与 AI 研判，不可行；② 关闭、规避或按巡检时间窗口绕过客户端检查——属于绕过客户端安全控制，不采用。
6. **可行路径**：① 向第一创业确认能否开通 `127.0.0.1` 回环白名单、受控目录读写，或提供券商认可的外部信号接入方式；② 改用支持 MiniQMT（`xtquant`）的券商账户，仅替换 Windows 侧下单适配器。
7. **可完全复用的部分**：`hermes-signal-bridge`（目标/实际持仓差分、在途锁、配额与交易时段守卫）、`prod/live/auto` SFTP 队列、`native.py` 账本与风控、回执对账、执行机 `systemd` 服务。
8. **当前运行边界**：仅适合有人值守的短时小额实盘验证，强停后手动重启并在控制台恢复；全天无人值守自动交易待上述路径落地。
