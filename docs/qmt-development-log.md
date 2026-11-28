# QMT 桥接开发记录

## 1 基线与隔离

2026-11-28。测试机确认十条约束位于 /opt/workspace/stock-v4-etf-v32/AGENTS.md。以其 a2018c33 建立 /opt/workspace/hermes-qmt-v2 工作树和 feature/hermes-qmt-v2 分支，复制用户当前的约束。执行机运行中的 worker 镜像标记同一 revision。开发文档已复制进调测工作树 docs/hermes_qmt_sftp.md。生产 worker 仍沿用原模拟配置。

## 2 Windows 只读探针

新增 qmt_bridge/probe.py。本机使用 CPython 3.12.14、厂商 SDK，命令为 python -B -m qmt_bridge.probe --root D:\XTQMT --session D:\XTQMT\userdata_mini。分别以 userdata_mini 和 userdata 调用，connect 均返回 -1，未取得账户、持仓、成交查询结果。已观察到 XtItClient 实盘端，未观察到 XtMiniQmt 进程。已向用户反馈，备用验证使用隔离 dry_run。

## 3 协议、账户事务与策略入口

完成 qmt_bridge_v2 指令、撤销、订单回执、费用校正及心跳的解析校验。PostgreSQL 在事务内写父单、预占及待投递记录。SQLite 保存接管、子单和不可变回执。测试仓库在 account_v22 的买卖准入后、原模拟记账前分派；默认模拟仍使用原路径。首轮 3 组 v2.2 回归 15 项通过。

## 4 真实历史样本与本地演练

只读核实执行机实际数据库名 stock_v4_prod，stock_v4_stage2 为 schema。取 11 月 27 日已发布报告关联的 159805.SZ 订单和盘口，按历史时钟驱动 dry-run。测试机隔离 PostgreSQL 实测 9,600 份、单次扣款，估算 5 元校正为 4.80 元后现金 40,011.20 元。第一轮桥接及 v2.2 测试合计 25 项通过。首次本地跑测发现买入解锁变量名错误，已修复并复跑。

## 5 双端隔离 SFTP 与调测跨机验收

按用户授权，两台分别新建 sftp_qmt_test 和独立 host key 校验记录、公钥、scope 及 chroot。均启用仅公钥、internal-sftp、禁止转发及 TTY；原 sshd 配置在各机 /etc/ssh/sshd_config.before-qmt-dry-20261128。服务端队列由 UID 10001 管理。Windows 依赖锁定在 requirements-windows.lock，私钥和连接参数仅留本机私有目录。

从执行机的已存报告和当时 native context 生成 11 月 25 日的 v2.2 报告事件，保留当时的实际盘口。第一轮跨机调测以报告 octop-ffe1b1cc98f430d87ad2e7edc5eb 调用策略入口，Windows 从 stage-paper 领取并回写 3 版回执，服务端确认 159253.SZ 成交 9,000 份、现金 40,104.00 元、持仓版本 1，仅一笔策略成交。数据来源是真实历史，成交由 dry-run 产生。

## 6 撤成竞态与恢复

演练柜台单独使用 SQLite 保存已受理子单。覆盖调用边界宕机、受理后掉响应、过期留存 UNKNOWN、减半归属、开仓部分成交/撤余量及强退撤途中新成交。Windows 本地当前 14 项离线用例通过，1 项 PostgreSQL 集成用例交给服务器执行。


## 7 最终版本的复测、恢复和访问控制

Windows 的 16 项离线用例通过，PostgreSQL 用例在服务器执行。调测机桥接套件 17 项通过。新增故障点覆盖服务端事务回滚、同序回执重放、1 份可卖差异熔断、人工对账解除、坏回执隔离、双实例和账本遗失。两机 Windows SFTP 凭据分别实测 pending、control、receipts_archive 均拒绝写入，另一账户目录和宿主机 /etc/passwd 均不可访问。传输使用固定主机公钥及不可变 rename，归档确认后才登记已交付；SFTP fsync 扩展未作耐断电认证。读写 PostgreSQL 的进程仅在 Linux 上运行。

### 代码入口及复跑命令

| 阶段 | 入口及命令 |
|---|---|
| Windows 初始化、轮询 | 从 D:\XTQMT\python\etf_trader 运行 `.\.venv\Scripts\python.exe -B -m qmt_bridge.runner --config <本机配置> --initialize`，仅用于首次注册空的隔离账户。续跑使用同一命令移除 `--initialize`。 |
| 本机回归 | `.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p test_qmt_bridge.py -v`。 |
| 只读 QMT | `.\.venv\Scripts\python.exe -B -m qmt_bridge.probe --root D:\XTQMT --session D:\XTQMT\userdata_mini`。再次实测 connect=-1。 |
| Linux 策略、投递、入账 | `stage2/v22_worker.py` → `qmt_bridge/integration.py` → `server.py`。专用测试 worker 的 namespace 为 `stock-v4:test:qmt:<account_alias>`。轮询命令 `python -B -m qmt_bridge.service --config <服务端配置>`，数据库连接由 QMT_TEST_DSN 提供，search_path 与 worker 一致。通过对账后可用 `--release-by <复核人>` 显式解除，结果保存至 qmt_release_log。 |
| 跨机演练 | Linux 在独立数据库运行 `python -B -m qmt_bridge.rehearse dispatch --alias <alias> --root /queue`。Windows 在初始化后先运行 `python -B -m qmt_bridge.rehearse desktop --config <本机配置>` 发送期初心跳，再于 dispatch 后执行同命令消费。Linux 运行 `python -B -m qmt_bridge.rehearse verify --alias <alias> --root /queue`。再执行 desktop 和 verify 核对归档和防重。 |
| PostgreSQL 回归 | 从仓库根目录，在隔离实例设 QMT_TEST_DSN 后运行 `python -B -m unittest discover -s tests -p test_qmt_bridge.py -v`。宿主队列仅挂载相应作用域。 |

当前执行器为独立演练账本。使用固定历史时钟、真实报告和买卖一档，涨跌停边界、手续费和演练成交量为测试参数。只读 SDK 尚缺有效 MiniQMT 会话。券商实时报撤、真实回调、交割和盘前盘后持续运行、QQ 实际投递及实盘灰度均待对应环境验收。


## 8 执行机首次联调与冻结 worker 入口复核

提交 f2d021420ac8064a64eaf2fd1e81310abddda3c7 的发布包在调测机、Windows、执行机三方 SHA-256 一致。执行机首次部署目录 /opt/stock-v4-qmt-accept-20261128，使用原有镜像 06b7bb21e99f 的解释器，只读挂载发布包，以 UID 10001 运行，PostgreSQL 仅容器内回环可达。Windows 用此前为空的 exec-paper 账本首报。11 月 25 日真实历史报告的父单 de5194a8faee615228687d66734756a4 取得三版不可变回执，成交 9,000 份，每份 1.099 元，费用 5.00 元，结余 40,104.00 元。归档后二次运行结果逐字节一致。数据库汇总一父单、一成交，份额版本 1，剩余资金和份额预占均为零。三份对账样本通过。导出的 PostgreSQL 备份已在独立数据库恢复核对，执行机桥接测试 17/17 通过。

随后核对到正常冻结 worker 原仅构造 FrozenAccount。已修改 stage2/v22_worker.py 的 FrozenWorker 选择及 qmt_bridge/integration.py 的环境校验，演练入口改用项目自身的 FrozenWorker 与 PostgresLedger，移除替代账本连接。正常测试 worker 配置同时指定 HERMES_V22_TEST_CONFIG、HERMES_EXECUTION_BACKEND=qmt_sftp 及 HERMES_QMT_CONFIG。测试配置 namespace 与账户别名一致。发布包包含 Windows 的 qmt_bridge/requirements-windows.lock。

调测机另建空库 qmt_bridge_frozen，以首次实际 SFTP 归档的期初心跳恢复服务端。从项目冻结 worker 重放报告和盘口，生成的指令与第一次归档逐字节一致；Windows 命令 `python -B -m qmt_bridge.rehearse redeliver --config <本机配置>` 从原 SQLite outbox 回传三版原始回执。随后服务端 verify 对账、replay 再处理相同报告，各保持一笔策略成交。冻结 worker 和 v2.2 专项 24+28 项、桥接 17 项全部通过。历史回放 CLI 仅接受库名以 qmt_bridge_ 开头的专用库，表位于 stock_v4_stage2 schema。
