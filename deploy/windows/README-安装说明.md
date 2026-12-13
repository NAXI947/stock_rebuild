# Hermes 交易链路控制台 · 新电脑安装

## 需要准备
- 本安装包（解压到任意目录）
- SFTP 私钥文件：旧电脑 `%LOCALAPPDATA%\HermesQmtBridge\hermes-auto\sftp_ed25519`（用 U 盘拷贝，不要放网盘或聊天工具）
- 已安装并能登录的一创迅投 QMT
- （可选）旧电脑导出的状态包 `HermesQmtState-*.zip`

## 步骤
1. **旧电脑**：控制台点「断开」，等在途委托为 0，点「退出控制台」。如需保留本地账本，运行 `export_state.ps1`。同一时间只能有一台电脑连接。
2. **新电脑**：双击 `install.cmd`，按提示输入 QMT 安装目录和私钥路径（导入状态包：`install.cmd -ImportState <状态包.zip>`）。安装完成会弹出「环境自检」。
3. 登录 QMT →「模型交易」中新建两个模型，分别粘贴安装目录 `qmt_models\` 下的：
   - `QMT_POSITION_READONLY_MODEL.py`（只读持仓，必须先运行）
   - `SHM_READER_MODEL.py`（下单模型；首次可把文件中 `DRY_RUN = False` 改为 `True` 做空跑）
   两个模型都绑定实盘资金账号，以「实盘」模式运行（每次重新粘贴后需重新切到实盘）。
4. 双击桌面「Hermes 交易链路控制台」：通道①自动开始持仓同步；点「环境自检」确认全部通过；通道② 点「连接」。

## 已有电脑升级 HSHM-2.0.4

获批后先停新单、核实柜台已无在途并备份本地账本。更新控制台后，还需把包内 `qmt_models/SHM_READER_MODEL.py` 导入已有的 `SHM_READER_MODEL_ACTION`。仅运行一份下单模型。启动日志应含 `HSHM INIT` 和 `ver=HSHM-2.0.4`，核对非空账户尾号与持仓模型、relay 配置一致。先完成隔离空跑及撤单回传检查，再按授权切换。发现 `CANCEL_ATTEMPTS_EXHAUSTED` 时核对柜台原委托和实际成交并人工接管。

## 日常
- 开盘前登录 QMT 并运行两个模型 → 打开控制台 → 「连接」。
- 盘中「暂停新开」只卖不买；「断开」由服务器撤掉在途委托。
- 15:01 后自动上传收盘快照；退出前先「断开」。

## 文件位置
- 程序：`%LOCALAPPDATA%\Programs\HermesQmtBridge`
- 配置、本地账本、日志：`%LOCALAPPDATA%\HermesQmtBridge`（`pos-sync\`、`relay\`、`hermes-auto\`）
- 卸载：`uninstall.ps1`（保留配置和账本）
