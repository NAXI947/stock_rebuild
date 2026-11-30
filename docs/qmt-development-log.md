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

## 11 本机 Python 库及模板复核

2026-11-28。用本项目 CPython 3.12.14 成功从 D:\XTQMT\bin.x64\Lib\site-packages\xtquant 导入 XtQuantTrader，包版本 250807.1.2。D:\XTQMT\python\PY简单示例.py 使用客户端内置的 init(ContextInfo) 与 handlebar(ContextInfo)。另在 D:\XTQMT\mpython\pythonbalance.py 找到外部连接示例，第 74、78 行依次构造 XtQuantTrader 并调用 connect()；该文件含报单逻辑，仅阅读源码。使用第 7 节只读探针复测 userdata_mini 与 userdata，均返回 connect=-1。当时观察到 XtItClient 进程，XtMiniQmt.exe 存在于 bin.x64，未观察到对应运行进程。

## 12 切换至迅投交易 QMT 后复测

2026-11-28 19:42（北京时间）。已核对一创证券迅投 QMT 实盘交易端的当前窗口版本、XtItClient.exe 和 XtMiniQmt.exe 的产品版本，以及 resource/version，均为 2.1.29.0。切换后 XtItClient 的本次启动时间为 19:39:50。运行第 7 节的只读连接探针，D:\XTQMT\userdata_mini 和 D:\XTQMT\userdata 均返回 connect=-1，资产、持仓、委托、成交查询均未进入。进程检查未见 XtMiniQmt。迅投官方连接排查入口：https://dict.thinktrader.net/nativeApi/question_function.html 。

## 13 交易端说明书与 Python 入口

核对 D:\XTQMT\python\doc 中的同名 PDF。PDF 第 6–8 页（正文第 3–5 页）介绍界面登录选项，第 6 页截图中为「独立交易」复选框。PDF 第 336–337 页（正文第 333–334 页）说明独立交易面板的 Python 策略管理，截图列出 pythonbalance。随附 mpython/pythonbalance.py 的正常参数分支从命令行取得 userdata 路径和会话号，再构造 XtQuantTrader 并 connect；此次仅查阅。另查安装目录 config/help/python 下的 Python API 手册，PDF 第 89–90 页给出客户端模型的 get_trade_detail_data，支持 ACCOUNT、POSITION、ORDER、DEAL。现有 Hermes 只读探针为外部 Python 进程，最近一次 connect=-1。两种入口分别记录。

## 14 开启独立交易后的只读复测

2026-11-28 19:53 起（北京时间）。用户开启「独立交易」后，已确认 D:\XTQMT\bin.x64\XtMiniQmt.exe（2.1.29.0）于 19:52:12 启动，并在 userdata_mini 产生当日日志。两次从本项目 Python 运行 qmt_bridge.probe，分别生成独立 session ID，连接 D:\XTQMT\userdata_mini 均返回 -1，未进入资产、持仓、委托和成交查询。目录内未发现 up_queue_xtquant。根据迅投官方 xtquant 常见问题，此时应由券商核查该账户的 xtquant 函数交易接口权限。未执行报单、撤单或变更权限。

## 15 回到行情＋交易模式后的 Python 测试

2026-11-28 20:07（北京时间）。本机运行一创证券 QMT 2.1.29.0 的 XtItClient。外部只读探针连接 D:\XTQMT\userdata 返回 connect=-1，未进入账户查询。运行本地桥接套件：python -B -m unittest discover -s tests -p test_qmt_bridge.py -v。16 个 dry-run 用例通过，涉及部分成交后撤余量、重放、T+1 和风控；1 个用例依赖隔离 PostgreSQL，本轮跳过。客户端内置 Python 回测和「模型交易 → 模拟」为迅投文档列出的另外两个入口，本次未在界面运行模型，未发送柜台委托。

## 16 QMT 客户端内置 Python 回测成交验收

2026-11-28 20:26（北京时间），一创证券迅投 QMT 2.1.29.0，行情＋交易模式。先从客户端「我的」对自带指数增强示例点击「回测」，能够启动，日志显示部分成分股历史行情缺失。随后新建独立 Python 模型 HERMESBT1128，在 2026-11-23 至 11-27 的日线窗口，对 510300.SH 安排两次模拟操作。首轮因该 ETF 日线缺失，客户端跳过撮合；加入内置 download_history_data 对该标的补数，按相同参数复跑。

实际入口：本工作目录 qmt_backtest_smoke.py；QMT 模型 HERMESBT1128。复跑路径为「我的 → 策略列表 → HERMESBT1128 → 回测」。模拟账户 test，初始资金 50,000 元。init 在非回测模式终止，handlebar 在非回测模式直接返回。已用非回测上下文单独核验两个入口。

| 回测日期 | 客户端 Python 调用 | 模拟成交 | 当日模拟持仓 |
|---|---|---|---|
| 2026-11-24 | order_shares，买入 100 份 | 4.033 元 × 100 份 | 100 份 |
| 2026-11-26 | order_shares，卖出 100 份 | 3.959 元 × 100 份 | 0 份 |

已比对客户端「操作明细」（2 条）、模型查询成交结果及 userdata/log/XtClient_FormulaOutput_20261128.log 中 20:26 这轮 HERMES_BT 的记录。11-27 期末模拟持仓为零。本次仅验证客户端内置 Python 和历史撮合，券商真实委托、撤单及外部 xtquant 桥接权限均未在本轮验证。未向实盘账户发单。

## 17 执行机 SFTP 只读耗时与交易时限核对

2026-11-28 20:32（北京时间，周六）。本机通过 `qmt_bridge.transport.SftpFiles` 使用执行机隔离验收配置。建连一次耗时 2.620 秒。复用同一连接，连续做 20 轮只读测试。每轮依次列出控制队列、待执行队列，再读取同一份已有归档回执（1,015 字节）。用本机单调时钟计时，P95 取从小到大第 19 个样本。

| 每轮计时范围 | 中位数 | P95 | 最大值 |
|---|---:|---:|---:|
| 列出两个队列 | 0.411 秒 | 0.437 秒 | 0.443 秒 |
| 列出两个队列并读完归档文件 | 0.620 秒 | 0.747 秒 | 0.842 秒 |

复测命令（在本目录的 PowerShell 中运行，仅访问隔离队列）：

```powershell
@'
import json, os, statistics, time
from pathlib import Path
from qmt_bridge.transport import SftpFiles
cfg = json.loads((Path(os.environ["LOCALAPPDATA"]) / "HermesQmtBridge" / "acceptance-20261128" / "exec" / "config.json").read_text(encoding="utf-8-sig"))
assert (cfg["environment"], cfg["bridge_mode"]) == ("test", "dry_run")
t = time.perf_counter()
s = SftpFiles(**cfg["sftp"])
try:
    print("connect_seconds", time.perf_counter() - t)
    sample = s.list("receipts_archive")[-1]
    scans, reads = [], []
    for _ in range(20):
        t = time.perf_counter()
        s.list("control")
        s.list("pending")
        scans.append(time.perf_counter() - t)
        s.read("receipts_archive", sample)
        reads.append(time.perf_counter() - t)
    for label, values in (("scan_seconds", scans), ("scan_read_seconds", reads)):
        print(label, statistics.median(values), sorted(values)[18], max(values))
finally:
    s.close()
'@ | .\.venv\Scripts\python.exe -B -
```

文档第 4 节要求每 1–2 秒轮询。当前 Windows runner 在每轮操作完成后固定休眠 2 秒，下一轮开始还要计入本轮 I/O；上述条件下，仅两次列目录加休眠的中位耗时已约 2.41 秒。当前 dry-run 每轮只在读取队列前取一次业务时间，处理积压时可能跨过指令有效期。盘中模型接入需在提交点重新取时、复核行情及买卖边界。内置回测模型只处理历史行情，尚无 SFTP 到客户端盘中策略的交接。待用只读与 dry-run 记录服务器创建指令、Windows 收取、QMT 模型接收和模拟提交各时间点，并验证临近截止与超时的指令被拦截。柜台受理耗时待具备相应验收条件后单独测量。

## 18 开发文档 2.1 与计时修复

2026-11-28，在调测工作树 /opt/workspace/hermes-qmt-v2 的 feature/hermes-qmt-v2 分支开发。主文档合并客户端版本、两种 Python 入口、独立交易连接结果、历史回测和执行机 SFTP 基准。runner 以单调时钟从每轮起点扣除处理时间，常驻循环按队列限批续扫。提交边界测试覆盖已落盘后刚好到期、午休、卖单截止和行情变旧，均未调用纸面撮合器。另测控制分页优先与空队列轮询。

## 19 内置模型交接及权限实测

新增 qmt_bridge/embedded_model.py、SQLite 模型绑定及接收证据，限 test/dry_run 的新独立账本。可复核的本机入口为 QMT「我的 → 策略列表 → HERMESDRY1128 → 编辑 → 运行」。源码无报撤接口，权限拒绝时停止注册定时器。普通 Python 回归单测覆盖有效确认后的纸面撮合、重复确认、错误作用域和模型心跳老化。

客户端内 20:43 试读源码文件被拒。20:45 直接写入原生模型并运行，在读取本地绑定文件时被拒。客户端重新启动后 20:55 在执行机作用域复测，日志再次出现「[quote]start simulation mode」和「HERMES_QMT_DRY binding denied PermissionError Foribdden FileIO」（原文拼写）。在 XtClient_FormulaOutput_20261128.log 中核验；外部探针对 userdata 再测仍为 connect=-1。本机未取得券商模拟会话。QMT 模型实际收取、实时账户查询和报单至受理的时延均待相应权限。

## 20 调测机与执行机隔离联调

代码提交 65c81b27d1e3b485e836504b536974614a49fba7。调测打包、Windows 中转及执行机的 SHA-256 均为 e017f3b634312c246f8a87ad132149c2f79d9a61322d5f7c0490156075ed572f。执行机验收目录 /opt/stock-v4-qmt-accept-20261128-r3。两台的既有 SFTP 测试账号在各自作用域下使用隔离子目录 model-validation-1128。每台使用独立 PostgreSQL、Redis 和新 Windows 演练账本，保留先前验收队列及账户。

从同一历史报告 octop-ffe1b1cc98f430d87ad2e7edc5eb 和 11 月 25 日同期盘口出发。各自恢复已归档的期初心跳 hb_1，Windows 新账本仅续接此历史序号。冻结 worker 实际重新创建授权并经 SFTP 发布。Windows 在历史 14:06:42.397602 接管；在 14:07:12.397602 逐笔复核到期并送回终态。两机均核得一笔父单、两版回执（ACKED、EXPIRED）、0 子委托、0 成交、50,000.00 元现金、0 预占。两份 Windows 账本均确认 2 条服务端归档，模型确认和撮合返回时刻为空。

| 测试端 | 父单 | Windows 实际接管墙钟（北京时间） |
|---|---|---|
| 调测机 | 9b35f62f04fe70c4a9321a81bc2bf4dc | 20:48:31.180 |
| 执行机 | de5194a8faee615228687d66734756a4 | 20:53:31.890 |

Windows 桥接回归 24 项通过，依赖 PostgreSQL 的 1 项在两台 Linux 上执行。两台均运行相同的 77 项桥接与 v2.2 专项，全部通过。独立 PostgreSQL 和 Redis 的集成配置文件权限 0600。当前轮次未重跑全项目 1,122 项；上一轮结果见 §10。命令与数据入口见开发主文档 §9.2。两台 Linux 本轮回归命令如下，先设置隔离的 QMT_TEST_DSN 和 STAGE2_TEST_ENV_FILE，再将仓库根、tests 加入 PYTHONPATH。

```sh
python -B -m unittest -q test_qmt_bridge test_engine_v22 test_v22_account_projections test_v22_execution_notices test_v22_fallback_table test_v22_fee_versions test_v22_freeze_rules test_v22_optimizations test_v22_prod_wiring
```

## 21 常驻程序轮询实测

在执行机隔离队列已归档、QMT 模型未就绪的情况下运行正常 Windows 接收循环，按每次开始列 control 目录的单调时钟求间隔。持续写正常心跳。记录 22 个起点，首次扫描到第二次为 1.359 秒；其后 20 个间隔中位数与 P95 均为 1.250 秒、最大 1.266 秒，超过 2 秒为 0。含首次建连的整轮用时 2.969 秒，已产生超时日志。工作日有单、有积压、行情波动、连接恢复时的分位数另验。复测需用专用隔离队列；退出后由 runner 关闭 SFTP 会话并释放执行权。


```powershell
@'
import json,os,statistics,time
from pathlib import Path
from unittest.mock import patch
from qmt_bridge.runner import run
from qmt_bridge.transport import SftpFiles
root = Path(os.environ["LOCALAPPDATA"])/"HermesQmtBridge"/"model-validation-1128"/"exec"
cfg = json.loads((root/"config.json").read_text("utf8"))
assert cfg["require_qmt_model"] and cfg["sftp"]["root"]=="/model-validation-1128"
samples=[]
old = SftpFiles.list
class SamplingComplete(Exception): pass
def timed(files,queue):
    if queue=="control":
        samples.append(time.monotonic())
        if len(samples)==22: raise SamplingComplete
    return old(files,queue)
try:
    with patch.object(SftpFiles,"list",timed): run(cfg)
except SamplingComplete: pass
elapsed=[round(b-a,3) for a,b in zip(samples,samples[1:])]
steady=elapsed[1:]
result=dict(warmup_interval=elapsed[0],count=len(steady),median=statistics.median(steady),p95=sorted(steady)[18],
            maximum=max(steady),over_2s=sum(x>2 for x in steady),seconds=steady)
(root/"poll-sample.json").write_text(json.dumps(result),"utf8")
print(json.dumps(result))
'@ | .\.venv\Scripts\python.exe -B -
```

## 22 备份恢复与交付

两端使用 pg_dump 导出本轮专库，再由 pg_restore --exit-on-error 恢复到独立的 qmt_bridge_model_restore，逐端核对余额 50,000.00 元、预占 0.00 元及 0 份、最新回执和终态均为版本 2。执行机备份 model-acceptance.pgcustom 的 SHA-256 为 4710fe9cc35123b74083df6829d1233c2eacce13bbcc95018b21256d75ded429。真实 SFTP 时序与本轮验收摘要已追加至 QMT执行机验收.json。生产 worker 的后端变量取默认 sim，健康状态为 healthy。

## 23 本地控制台与调测验收

Windows 原生面板已接入 SQLite 持久开关、纸面撮合的最终提交点、在途监管和 SFTP 心跳。操作语义、运行命令及状态字段见开发文档 2.2 第 10 节。调测机 83 项桥接与 v2.2 专项全部通过。Windows 窗口按钮依次完成开启、暂停、恢复、停止、重新开启及关窗自动暂停；已验证关窗后后台接收进程仍运行。Windows 桥接测试 30 项通过，PostgreSQL 用例由服务器执行。

调测机隔离目录 panel-validation-1128 使用原受限 SFTP 账号及冻结 worker。从 11 月 25 日已发布报告重放的父单 9b35f62f04fe70c4a9321a81bc2bf4dc 在本地处于 STOPPED 时接管，终态 REJECTED，原因 LINK_STOPPED。服务端核对 2 条已归档回执、0 子单、0 成交、余额 50,000.00 元、剩余资金预占 0。

## 24 执行机、Windows 操作及安装验收

代码 04aa378a4996990742134479784622bd0422c403，发布包 SHA-256 为 0699e830f2b1225639f44d40f634770a89464737ba14a7f3b1ac96e86ed274ad，三端传输校验一致。执行机目录 /opt/stock-v4-qmt-accept-20261128-r4。对已发布 11 月 25 日报告重新发令，父单 de5194a8faee615228687d66734756a4 在停止状态下通过 SFTP 收到 ACKED、REJECTED 两条回执。原因 LINK_STOPPED；两份归档在 Windows 确认。服务端与 Windows 均为 0 子委托；0 成交、余额 50,000.00 元、预占 0。调测机和执行机各 83 项专项通过，使用上轮同一组 unittest 模块并加入本次桥接控制用例。该轮未重跑全项目 1,122 项。两机备份各自还原核对余额、资金/份额预占与终态版本，执行机备份摘要见 QMT执行机验收.json。

Windows 真实窗口分别连到调测机和执行机的 panel-validation-1128 子队列，依次实际触发开启、暂停、恢复、停止。两端保存的心跳序号与模式相同：2 STOPPED、4 ACTIVE、5 PAUSED、6 ACTIVE、7 STOPPED。本地已核对最终停止、在途 0。备用的 Windows UI 测试另验关闭活动窗口自动暂停及后台进程仍在运行。默认配置路径已绑定到执行机的隔离演练账户，Windows 开始菜单已安装「Hermes 交易链路控制台」。在真实窗口核对三个按钮、接收状态、账户标识和最近操作。未连接券商报撤通道。

## 25 控制台放置、换机与后续远程暂停需求

2026-11-28，已将本机快捷方式的复制方法、项目迁移时的路径调整和换机部署条件补入开发文档 §10.1。核对了启动脚本，将已安装的快捷方式复制到临时目录后，读回的目标、启动参数和起始位置与原件一致，解释器及面板入口均可定位。本次只校验路径，未启动交易链路。§10.2 登记跨电脑远程暂停需求及双机验收条件。换机迁移待实机验证，远程暂停待开发。

## 26 QMT 主线交付与默认模拟回归

调测机在全新隔离 PostgreSQL 和 Redis 上单跑迁移 1 项，通过。全量发现 1,137 项，运行通过 1,135 项，跳过已单跑的迁移和 Windows 专属窗体各 1 项。随后 ETF 专项 42 项全部通过。Windows 独立窗体连续 5 次通过，本机桥接与窗体合跑 32 项，其中 PostgreSQL 用例在调测机执行。前端 30 项通过。 修复 Windows 窗体验收脚本的收尾。虚拟环境解释器可能经启动器派生后台子进程，测试改为等待本次启动的进程树退出后再清理临时 SQLite 文件。日常关窗继续后台收尾的行为沿用第 24 节。

对照样本为 `tests/fixtures/qmt_report_quote_20261125.json`。两个版本分别在隔离命名空间通过 FrozenWorker 的默认账户执行报告、盘口与重复盘口，在持久化读回后比较完整账本。命令入口为 CI 中的迁移用例、`python -B -m unittest discover -s tests -q`、`PYTHONPATH=tests python -B -m unittest tools.etf_v32_acceptance -q` 和 Windows 的 `test_qmt_panel_ui.py`。测试日志与逐字节相同的两份模拟账本保存在调测机 `/opt/workspace/qmt-main-release-20261128`。完整日志 SHA-256 为 `f16292b16832d855b4562d4509628e13dd947d5ed9b42a52164c993dd49c8c63`。

四个独立交易方案分支的验收前提交为 ATR `55ebd3c`、成本 `904412b`、规则 `65fef46`、候选 `6abdfc6`。本次纳入 QMT 分支新增提交；阶段方案仍保留原分支。发布后的实际回执与双机同步结果见[版本记录](https://github.com/NAXI947/stock_rebuild/releases/tag/qmt-dry-run-20261128)。

## 2026-11-29 本地面板与 QQ

功能版本 a69aea4 在 feature/qmt-panel-exit-only 交付。开启、暂停新开、停止分离，Windows 关窗收至托盘，确认退出会暂停买卖。两台服务器各跑过 53 个 QMT 专项，本机安装后 36 项通过。exec-paper 的两份真实状态心跳及 QQ 通道接受时间见[开发文档第 14 节](../doc/hermes_qmt_sftp.md)。上轮 QMT 客户端文件读取失败的证据继续保留。券商联调等待 MiniQMT 开通。

## 2026-11-29 面板主线交付

main 接收面板实现 `a69aea4` 及验收记录 `adb70af`。Windows 模块、两台服务器的 QMT 验收、四个交易方案分支和执行机 QQ 状态均纳入核对。生产模拟容器继续原版本运行，MiniQMT 券商联调单列至下一阶段。[主线同步范围与复测命令](../doc/hermes_qmt_sftp.md#15-面板合入-main-与运行范围2026-11-29)

## 2026-11-29 MiniQMT 首次联调准备

已按一创 QMT 随附手册第 6、8 页核对「独立交易」入口，按主线只读探针及冻结纸面回放入口整理[登录与联调操作单](../doc/hermes_qmt_sftp.md#16-miniqmt-开通后的首次联调操作单2026-11-30已归档)。本次仅编写步骤。只读连接结果、单笔 SFTP 父单与回执、客户端当日委托和成交前后对照均待操作者确认权限开通后填写。

## 2026-11-30 一创内置 Python 收发入口核查

已按本机两份随附 PDF、Python 接口封装、迅投知识库及一创产品说明核对收信与回传。此前列出的候选是内置模型用 `ContextInfo.load_stk_vol_list` 读取 Windows 交付的证券篮子，用客户端策略输出日志逐笔对照实读值。委托/成交主推及终端数据导出归入后续券商阶段。原 MiniQMT 操作单转为备查。本次仅更新资料。测试命令未运行，无新指令、委托或成交。[核查依据与当前账户接入决策](../doc/hermes_qmt_sftp.md#17-一创-qmt-内置-python-的收信与回传2026-11-30)

## 2026-11-30 一创账户文件权限确认

操作者已确认内置策略禁止读取本地目录及文件，MiniQMT 不再提供。取消篮子 dry-run，原始测试结果保留。当时记录的非文件接口待办已在下项账户决策中关闭。已核对 Windows 源码轮询周期及历史 SFTP 复测，只更新文档，本轮未发指令或委托。[开发文档第 17 节](../doc/hermes_qmt_sftp.md#17-一创-qmt-内置-python-的收信与回传2026-11-30)

## 2026-11-30 一创账户阶段性判断（已更正）

此前将外部下单通道不可用理解为全部自动执行路线关闭。操作者随后明确，券商建议使用 QMT 内置 Python 自动下单，人工下单不在项目范围。原阶段记录保存在提交 `18789b2`。

## 2026-11-30 内置 Python 自动执行与信号来源

核对迅投的行情回调、交易函数文档及本地 `qmt_bridge/embedded_model.py`。券商建议的执行端为内置策略。执行服务器信号的受支持读取方式尚待确认，首次客户端验收只核对新 dry-run 的信号 ID 和实读字段。后续实机结果见下项。[读信条件和单笔验收](../doc/hermes_qmt_sftp.md#172-内置-python-读信号与自动执行)

## 2026-11-30 内置策略只读运行与收信依赖

一创 QMT 2.1.29.0 在模拟运行模式两次读出 510300.SH 的上午行情。内置 Python 可加载 requests 2.24.0，导入 Paramiko 时提示未安装。执行机现行入口为 SFTP，未找到供模型使用的 HTTPS 信号地址。Windows 至执行机 IP 的 TLS 握手超时。已停模型，本轮未派发 Hermes 指令、未报撤单。[过程、模型及原始日志](../doc/hermes_qmt_sftp.md#173-本机-qmt-模拟运行实测2026-11-30)

## 2026-11-30 执行机 HTTPS 与 QMT 单条取信

执行机在隔离只读站点生成一条 SELL、600 的 dry-run 指令。同机鉴权与只读自检通过。QMT 实际请求超时，Windows 与调测机的外网对照也超时，客户端无三字段回执。Windows SQLite 专项通过，另两种本地网络服务未做端到端测试。模型已停，临时站点和凭据已回收，实盘报撤单为零。[开发文档第 17.4 节](../doc/hermes_qmt_sftp.md#174-执行机临时-https-与-qmt-取信实测2026-11-30)

## 2026-11-30 公网 443 入站定位与本机回环限制调整

两端均从 34234 得到 200；调测机向 443 发出的 SYN 未到达执行机网卡。Windows 回环 HTTP 独立进程鉴权与关闭检查通过。主约束和开发文档已按本机回环范围修订。QMT 新指令待两端公网 HTTPS 就绪后再验。[核查数据及控制台操作](../doc/hermes_qmt_sftp.md#175-公网-443-定位与本机回环监听2026-11-30)

## 2026-11-30 QMT 模拟策略读取 Windows 本机健康页

13:42 公网 443 两端复测仍超时。13:46:06，QMT 模型 HERMESLOOP1130 从 Windows 的本机 HTTP 服务鉴权读取健康页，双方记录的编号一致（3f66fa1514c0a773），HTTP 200，本机单次用时 15 毫秒。服务关闭后再次运行记录 ConnectionError，随后停止模型并清除临时凭据。本轮未派发新指令，实盘报撤单为零。[逐步记录及后续验收条件](../doc/hermes_qmt_sftp.md#176-qmt-读取本机-http-健康页2026-11-30)

## 2026-11-30 执行机至 QMT 的本机 HTTP 方案送审

比对两台服务器的 main、Windows 桥接源码和既有验收记录，整理原 SFTP＋模型读文件方案、建议的 SFTP＋本机 HTTP 收件方案，以及由实际跨机延迟触发的 HTTPS 长轮询备选。移动云截图可见 IPv4、IPv6 的 TCP 443 项，本机路线可独立验收。本轮交付本地设计稿，待操作者审核后开发，未发新指令。[开发文档第 18 节](../doc/hermes_qmt_sftp.md#18-执行机至-qmt-的信号交付方案2026-11-30已批准收件演练)

## 2026-11-30 第 18 节单条 dry-run 收件通过

执行机发布 → QMT 实读约 2.170 秒；发布 → 执行机收到回执 3.708 秒。三端核对 159253.SZ、BUY / 23、9,000 份、父单 ID 和原文摘要一致。Windows 重启、原 SFTP 文件重现后，模型只读一次。两份订单状态回执及一份模型证明已归档，预占、子委托、成交归零。[步骤与耗时](hermes_qmt_sftp.md#184-收件演练开发与执行记录) · [三端核验数据](qmt-observation-92e09b2f.json)

三端最终版本各通过 7 项仅收件专项；两台专用数据库已校验备份并回收。[归档及版本](hermes_qmt_sftp.md#184-收件演练开发与执行记录)

## 2026-11-30 第一步 · 保护性卖出与面板 dry-run

调测机先验移动止盈，执行机发出一条止损，真实 Windows 面板在暂停新开时拦住新买、放行已有持仓的保护卖出。执行机止损经 SFTP、Windows SQLite、回环 HTTP 到 QMT，三端逐字段核对 1,200 份、SELL / 24 和原文摘要。已领后点击停止，提交前返回 LINK_STOPPED。仓位维持 1,200 份，子委托、成交和预占为零。首次止盈被心跳误拦的样本和旧快照告警保留；修正后，止盈复验通过，两组终态水位对账差异为空。[开发文档第 18.5 节](hermes_qmt_sftp.md#185-保护卖出及面板提交前检查2026-11-30) · [三端验收证据](qmt-protection-c6032549.json)

## 2026-11-30 第二步 · 旧快照与 40 笔连续收件

调测机倒序重放两份备份，再用执行机和真实 QMT 做 20 买、20 卖。逐笔领取和回传各一次，三端字段一致，已消费的 81 份快照差异为零。发布到 QMT 解析 P95 为 3.387 秒，到执行机收到模型证明 P95 为 6.770 秒。样本来自收盘后的已连接会话。

[步骤、耗时与剩余验证](hermes_qmt_sftp.md#186-连续快照消费与多笔买卖-dry-run2026-11-30) · [逐笔核对](qmt-batch-x2z1f1o.json)

## 2026-11-30 收盘后内置交易函数验证

一创 QMT 模型研究编辑器实调买卖 `passorder` 并得到返回 0。登录账户的资金、持仓、当日委托和成交已只读核对，测试后两条备注无对应委托和成交。不存在的委托号可撤检查返回 False。调试结束已停用模型。实盘报撤及终态回传待验。[开发文档第 18.7 节](hermes_qmt_sftp.md#187-收盘后-qmt-内置委托函数与账户只读实测2026-11-30)

## 2026-11-30 常驻 QMT 模型自动处理两笔指令

同一次模型研究会话、一次面板放行，执行机发出的买单与保护卖单分别触发一次 QMT 内置委托函数。执行机已归档两份调试终态回执，真实柜台报撤待验。参数、代码、命令和逐笔结果见[开发文档第 18.8 节](hermes_qmt_sftp.md#188-常驻模型自动处理买卖2026-11-30)及[核对记录](qmt-native-resident-jbsjkqk.json)。

## 2026-11-30 首次实盘单笔验收入口

新增独立、默认未登记的首笔验收账本和执行机入口，Windows 在模型交易会话中先做鉴权只读采集。人工审核的同一份单笔条款绑定到两端，沿用原 SFTP、面板门禁、成交核对与本地持久化。本次只开通独立传输权限。12 月 1 日操作清单、运行命令和实测范围见[第 18.9 节](hermes_qmt_sftp.md#189-首笔实盘验证准备2026-11-30)。
