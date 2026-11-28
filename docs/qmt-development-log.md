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
