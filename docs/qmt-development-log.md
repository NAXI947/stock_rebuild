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



## 9 冻结 worker 执行机验收

验收代码 d1849cf6a71c3e57aecb428943aad310a04569cc，发布包 SHA-256 为 14881f7995852322c59087af4a43314823e6bdf056e0c598c87a380046ca9c9c。执行机目录 /opt/stock-v4-qmt-accept-20261128-r2，证据目录 /opt/qmt-accept-evidence-20261128。两条隔离链路均已验证。原始报告、历史盘口、父单、三版回执和备份摘要见同目录《QMT执行机验收.json》。

在执行机新建空的 qmt_bridge_frozen 数据库，将实测归档的期初样本 hb_1 输入冻结 worker。工作进程重新从历史报告和行情生成父单，逐字节比对原始归档指令相同。Windows 核对 SFTP pending 与本机 SQLite 原始指令后，从已存 outbox 经真实 SFTP 重传三版原始回执；本轮运行 desktop 发出新的序号 4 心跳。执行机对账、策略原事件 replay 和再对账均通过。计数为 1 个父单、1 笔成交、9,000 份、40,104.00 元、0 元和 0 份预占。四个输入队列已清空，回执保留在 receipts_archive。

执行机导出 frozen-acceptance.pgcustom，恢复到另一隔离数据库 qmt_bridge_restore 后核对上述余额、份额、终态版本和 Windows 确认版本。以实际运行镜像和 UID 10001 再跑桥接套件，17 项通过。生产 worker 健康，HERMES_EXECUTION_BACKEND 使用默认 sim。两个 SFTP endpoint 均实测接受 fsync@openssh.com，标准 rename 对同名文件拒绝覆盖，原字节一致。现行代码以服务端落库归档为投递确认，断电试验另行安排。

### 已覆盖及保留的验收项

| 范围 | 本次记录 |
|---|---|
| T1、T2、T3、T9、T12、T13、T14 | 演练测试覆盖调用边界中断、到期、重复文件、事务回滚、终态先到、费用校正、跨日过期、控制先到、双实例和遗失账本。真实 SFTP 补投、从空服务端恢复、归档恢复另有原始材料。 |
| T4、T7、T8、T16 | 已测过期心跳、刹车、预算、盘口、1 份可卖差异、人工解除留痕及实际 chroot 权限。定时对账窗口用注入时钟检测。QQ 告警实际投递、连续自然交易日的缺窗补核、主机断电恢复待验。 |
| T5、T6、T11、T15 | 已测 8,000 份部分成交、撤单途中再成交后仅报剩余数量、T+1、批准减半、策略回归。真实柜台可交易状态、委托备注回传、报撤回调及交割费用待模拟账户。 |
| 本次验收边界 | 固定历史输入的独立 dry-run。服务端收到的是演练成交。工作日实时行情、当前资金持仓，以及券商模拟和实盘报撤均未验收。 |

常规复核入口为 `python -B -m qmt_bridge.rehearse verify --alias exec-paper --root /queue`。归档恢复场景先准备空的 qmt_bridge_ 前缀测试库及原期初心跳，使用 dispatch，再在 Windows 运行 redeliver 和 desktop，最后在服务端依次运行 verify、replay、verify。还原备份核对使用 `pg_restore --exit-on-error --no-owner -d <独立验证库> frozen-acceptance.pgcustom`。


## 10 全量回归与交付收尾

调测机最终版本全量发现 1,122 项，普通套件通过 1,121 项、跳过 1 项迁移测试。该迁移测试已在同一轮开始时对全新一次性数据库单独通过。实际命令为 `STAGE2_MIGRATION_ENV_FILE=/tmp/full.env python -B -m unittest discover -s tests -p test_migration_upgrade.py -q`，随后运行 `python -B -m unittest discover -s tests -q`。全量耗时 408.558 秒，退出码 0。测试进程与专用 PostgreSQL、Redis 共享隔离网络，仅使用测试配置。早期全量检查中，临时盘小于项目阈值引发 5 项失败；换至有足够空间的专用临时目录，重建一次性数据库，随后全量通过。完整日志在调测机 /opt/workspace/qmt-v2-evidence/verified-ci.log，SHA-256 为 1d4d4fe3e61e6de4d8394e1daefedd5a297733e09a9dd072dccf46e85330d42a。

本机、调测机和执行机 12 个桥接 Python 文件的摘要一致；从本机执行机专用 SQLite 只读核得 1 个父单、1 次子单尝试、3 版已确认回执，独立演练柜台 1 笔委托。执行机待处理父单为零。运行期间没有调用券商报单或撤单。两机临时验收容器均已回收，保留发布包、SFTP 目录、原始回执、日志及可恢复备份。执行机备份 frozen-acceptance.pgcustom 的 SHA-256 为 2650c684d80f94cf5c7383fea19bd9161153824ab41c7580ed1c2807f7d32f04。恢复复查时先创建隔离 PostgreSQL 和空库，再按第 9 节操作。
