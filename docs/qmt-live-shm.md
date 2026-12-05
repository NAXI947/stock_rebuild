# 共享内存实盘链路（运行手册）

> 适用版本：`live_follow` / `pending_relay` / SHM 协议 v2 / `HSHM-2.0.0` / `HPOS-2.0.0`，2026-12-05 起。设计与决策见 `etf_trader/docs/全自动交易模块开发文档-v1.1-20261205.md`。

## 1. 分工

| 位置 | 程序 | 职责 |
|---|---|---|
| 执行服务器 | v2.2 模拟账户（`stock-v4-worker`） | 完整策略：准入、大盘档位、预算、止盈止损、减仓、清仓。只用于策略计算与胜率，不受实盘影响 |
| 执行服务器 | `hermes-live-follow`（`qmt_bridge/live_follow.py`） | 跟随上线后新开的周期，按实盘资金换算份额，发指令 `pending/`、发撤单 `control/`，收回执记实盘份额 |
| 本机 Windows | 控制台通道② + `pending_relay` | 拉取指令和撤单，只做收紧型本地检查，写共享内存；从 QMT 日志读委托与成交，回传回执与心跳 |
| 大 QMT | `SHM_READER_MODEL`（HSHM-2.0.0） | 读共享内存，`passorder` 下单、`cancel` 撤单，不联网、不读写文件 |
| 大 QMT | `QMT_POSITION_READONLY_MODEL`（HPOS-2.0.0） | 每 5 秒打印资金、持仓、委托、成交（含 remark） |
| 本机 Windows | 控制台通道①（`tools/qmt_pos_sftp_sync.py`） | 实时快照 `snapshot/latest_snapshot.json`；15:00:30 后一次收盘快照 `snapshot/close/<日期>.json` |

## 2. 规则

- **份额**：`k = 实盘策略本金 / 50,000`，实盘策略本金 = 上一交易日收盘快照的总资产 − 非本链路持仓市值（D-E 甲，100%）。`实盘目标 = floor(模拟剩余份额 × k / 100) × 100`，k 在周期首次实盘买入时冻结。
- **只跟新开仓**：`live_start_at` 之前开仓的周期、以及非当日开仓的周期不补买。
- **只卖自有份额**：卖出量 ≤ 本链路买入成交的剩余份额，且 ≤ 可卖量。账户其他持仓不参与。
- **撤单（服务器发出）**：买单报出 10 秒未全成；普通卖单 8 秒；模拟账户撤销待买；控制台断开；14:57:00 清扫。买单终结后本周期不补买；清仓卖单撤后可重报，最多 6 次，价格不低于首次参考价的 98%；减仓卖单当日只报一次。
- **新开仓的前提**：心跳 ≤15 秒且链路 `ACTIVE`、QMT 在线、快照 ≤30 秒且资产 > 0、账户尾号一致、开盘核对通过（与收盘快照比较总资产偏差 ≤5%、持仓份额一致）。`EXIT_ONLY` 只出卖单。
- **保险丝**（不改变策略结果）：服务器单笔 ≤ 本金 × 25.5%、当日买入合计 ≤ 本金 × 90%、≤10 笔；本机单笔 ≤ min(总资产 × 26%, 30,000)；QMT 单笔 ≤ min(本机值, `HARD_MAX_ORDER_CNY`)。实盘资金增长后需同步调高 QMT 模型的 `HARD_MAX_ORDER_CNY`。

## 3. 每日操作

1. 08:50 登录一创 QMT，「模型交易」运行两个模型（实盘模式，日志出现 `HSHM INIT`、`HERMES_POS_INIT`）。
2. 打开「Hermes 交易链路控制台」：通道①自动开启；通道②启动时默认「已断开」。
3. 09:25 后核对通道②：QMT 下单模型在线、持仓帧正常、总资产与券商一致。点「连接」。
4. 盘中可点「暂停新开」（只卖不买）或「断开」（服务器撤掉在途委托）。
5. 15:01 后控制台自动上传收盘快照。退出控制台前先「断开」，等在途为 0。

## 4. 部署

服务器（文件随 GitHub `main` 发布）：

```
cd /opt/stock-v4-source && git pull --ff-only
install -o root -g hermes_bridge -m 0640 qmt_bridge/{__init__,protocol,transport,signal_bridge,live_follow}.py /opt/hermes-signal-bridge/qmt_bridge/
install -d -o hermes_bridge -g sftp_qmt_auto -m 2770 /srv/hermes-qmt-bridge/prod/live/auto/snapshot/close
cp deploy/hermes-live-follow.service /etc/systemd/system/ && systemctl daemon-reload
# /opt/hermes-signal-bridge/live_follow.json 由 qmt_bridge/live_follow.example.json 填写，trigger_boundary 先为 dry_run
systemctl disable --now hermes-signal-bridge && systemctl enable --now hermes-live-follow
```

本机：从仓库目录运行控制台；`%LOCALAPPDATA%\HermesQmtBridge\relay\config.json` 由 `qmt_bridge/pending_relay.example.json` 填写；QMT 两个模型从仓库文件粘贴。

## 4A. 打包与换电脑

- **打包**（开发机）：`powershell -ExecutionPolicy Bypass -File deploy\windows\build_package.ps1 -Python <装有 PyInstaller 的 venv>\Scripts\python.exe`，输出 `HermesQmtBridge-<版本>-<提交>.zip`：`app\HermesQmtConsole.exe`（内含 Python、tkinter、paramiko、pywin32，新电脑无需装 Python）、`qmt_models\` 两个 QMT 模型、`install.cmd`、`export_state.ps1`、`uninstall.ps1`、安装说明、`SHA256SUMS`。包内不含私钥、账号密码和本地账本。
- **旧电脑**：控制台「断开」→ 在途为 0 →「退出控制台」；需要保留本地账本时运行 `export_state.ps1`。私钥 `%LOCALAPPDATA%\HermesQmtBridge\hermes-auto\sftp_ed25519` 用 U 盘单独拷贝。
- **新电脑**：安装 QMT 并登录 → 解压安装包 → 双击 `install.cmd`（输入 QMT 目录、私钥路径；可加 `-ImportState <状态包>`）→ 自动创建桌面「Hermes 交易链路控制台」按钮并弹出环境自检 → QMT 粘贴运行两个模型 → 打开控制台 →「连接」。
- **同一时间只允许一台电脑连接**：心跳带电脑名，服务器在 60 秒内看到两台电脑的心跳即停止新开仓（`LINK:MULTIPLE_PCS`）；新电脑的心跳序号接在服务器上已有的最大序号之后。

## 5. 回退

控制台「断开」→ 服务器 `trigger_boundary=dry_run` 并重启 `hermes-live-follow` → QMT 停止下单模型。持仓同步继续运行直到在途委托全部终结。旧 `hermes-signal-bridge` 保持 dry_run，可随时恢复。

## 6. 测试

- 本机（Windows，含共享内存与 QMT 模型）：`python -B -m unittest tests.test_live_follow tests.test_pending_relay tests.test_shm_reader_model tests.test_shm_roundtrip`
- 调测服务器：`python -B -m unittest discover -s tests`（QMT 模型用例在 Linux 跳过）
