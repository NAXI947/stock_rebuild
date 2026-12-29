# Stock V4 · A 股板块轮动与 ETF 模拟

OCTOP 驱动 Hermes 五轮研判。系统保存板块判断和 ETF 证据，由 v2.2 模拟账户处理订单、T+1、现金与持仓。工作台可回看发布依据、独立重放手动组合、手动生成复核报告，并核对实盘成交与 QMT 持仓。实盘由独立的 `hermes-live-follow` 按模拟周期换算份额，经 Windows 控制台和 QMT 执行。

## 从哪里开始

| 要做的事 | 入口 |
| --- | --- |
| 查实盘策略（入场、止损、止盈、退出的规则和公式）、调参入口和系统架构 | [实盘策略 v1.2 与系统架构](docs/strategy-and-architecture.md) |
| 看懂一轮研判如何形成买卖意图 | [Hermes 研判到买卖](docs/hermes-研判到买卖链路.md) |
| 核对模拟账户、风控、盘口与成交 | [v2.2 模拟账户](docs/hermes-simulation-v2_2.md) |
| 解释某只 ETF 为什么入选、观察或暂停买入 | [配对代表性与入场条件](docs/etf-v3.2.md) · [板块与 ETF 信息页](docs/sector-etf-info.md) |
| 维护 ETF 资料和映射 | [维护队列与产品准入](docs/etf-reference-maintenance.md) · [大板块产业归属登记](docs/etf-taxonomy-registration.md) |
| 查行情覆盖、补采或盘后信号 | [数据覆盖日历](docs/data-coverage-calendar.md) · [数据更新与补采](docs/data-updates.md) · [LEFT/RIGHT 与热门板块](docs/left-right-hot-sectors.md) · [大盘全景](docs/大盘全景_实现与验收.md) |
| 运行 QMT 实盘链路、Windows 控制台和打包换机 | [QMT 实盘链路](docs/qmt-live-shm.md) · [新电脑安装](deploy/windows/README-安装说明.md) |
| 配置五轮自动化、通知或生产发布 | [OCTOP 配置](docs/octop-native-automation.md) · [QQ 模板](docs/qq-message-templates.md) · [采集与通知配置](deploy/AUTOMATION.md) · [发布与回退](deploy/README.md) |
| 新闻窗口与研判对比 | [新闻窗口](docs/news-pipeline.md) · [研判对比](docs/candidate-validation.md) · [新闻驱动改造计划](docs/plans/news-etf-plan.md) · [实盘策略切换（未来计划）](docs/plans/live-strategy-switch.md) |
| 修改代码或追查历史决策 | [开发约束](CLAUDE.md) · [编码与验收入口](AGENTS.md) · [策略与架构变更记录](docs/strategy-architecture-changelog.md) |

## 运行与验证

在 Linux x86_64 的 Python 3.12 环境，从仓库根目录运行。离线冒烟会重放一份带假设价格的手动组合，并检查静态页面资源。

```bash
python -m pip install --require-hashes -r requirements-stage2.lock
python -B -m modules.strategy_hermes.runtime smoke --offline
```

| 操作 | 实际入口 |
| --- | --- |
| 运行工作台 API 或后台 worker | `python -m modules.strategy_hermes.runtime api` 或 `python -m modules.strategy_hermes.runtime worker`。服务依赖、环境文件、迁移和健康检查见[生产 Compose](deploy/docker-compose.prod.yml)与[发布手册](deploy/README.md)。 |
| 查自动账户 | 工作台 → **回测工作台 → 自动周期**。五轮报告确定方向与 ETF，订单、成交和可卖份额按账本核对。 |
| 重放手动场景 | 工作台 → **回测工作台 → 手动组合**，导入 `stock-v4-manual-v1` 证据包或选择已保存报价，另存修订。CLI 见[手动回测入口](modules/strategy_hermes/manual_backtest.py)，输入格式见[冻结样例](tests/fixtures/stage3_manual_v14.json)。 |
| 录入实际成交 | 工作台 → **实盘记账**，登记已经发生的 ETF 成交，并与 QMT 同步的持仓、成交三方对账。人工账本与自动模拟、手动回测各自保存。 |
| 修改止盈止损门限 | 工作台 → **系统管理 → 止盈止损门限**，编辑三档参数、预览对持仓的影响后提交，下一个盘前 09:00 生效。规则见[实盘策略 6.1](docs/strategy-and-architecture.md)。 |
| 从研究结果调整交易规则 | **ETF/个股交易规则追踪 → 规则与参数**，直接定位系统管理中的同名规则，查看生效指标、预览并预约修改；支持名称/编号搜索。固定研究指标按策略版本调整。见[规则目录](docs/strategy-policy.md#规则目录与精准编辑)。 |
| 生成复核报告 | 工作台 → **轮动与机会 → 复核报告 → 生成报告**，worker 把最新一份已发布报告写入 `runtime/tmp/worker/reports/latest-report.json`。 |
| 运行完整回归 | 按[验收构建](.github/workflows/verify-build.yml)准备隔离的 PostgreSQL、Redis 和冻结证据，运行迁移、Python 与前端测试。调测服务器上的等价环境见[调测服务器回归](deploy/README.md#调测服务器回归)。临时目录和下载核验见[临时工作区验收](docs/临时工作区验收.md)。 |

从命令行保存一份手动回测修订时，先将 `APP_TMP_ROOT` 与 `CASE_DIR` 分别指向仓库外已创建的两个独立私有目录（0700，归运行用户所有）。运行后可用输出中的 `revision` 配合 `show` 复读。

```bash
python -B -m modules.strategy_hermes.manual_backtest --state-dir "$CASE_DIR" run tests/fixtures/stage3_manual_v14.json
```

## 目录

| 目录 | 内容 |
| --- | --- |
| `modules/strategy_hermes` | 研判、模拟账户、工作台 API、worker 与数据库迁移（`stage2/migrations`）。 |
| `qmt_bridge` | 实盘链路：服务端 `live_follow`、Windows `pending_relay` 与控制台、共享内存协议和 QMT 模型。 |
| `web` | 工作台静态页面与 Nginx 配置。 |
| `skills` | OCTOP 专家使用的研判与新闻技能。 |
| `tools` | OCTOP 配置、ETF 资料维护、生产审计和发布校验脚本。 |
| `deploy` | 生产 Compose、发布脚本、systemd 单元和 Windows 打包。 |
| `tests`、`tests_octop` | 回归测试；`tests_octop` 覆盖 OCTOP 原生接入。 |
| `docs` | 现行说明；`docs/plans` 为进行中的改造计划。 |

向 `main` 推送会触发验收、构建与镜像发布。生产更新另行选择已通过的构建，人工核准镜像摘要，再在维护窗口执行发布脚本。[GitHub 验收构建](.github/workflows/verify-build.yml) · [人工核准工作流](.github/workflows/deploy.yml)
