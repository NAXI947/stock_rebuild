# Stock V4 手动发布

## 构建与审批

推送 `main` 后，GitHub Actions 先运行验收，再构建、冒烟测试并发布 backend 和 Web 镜像。收到执行服务器的发布通知后，在 `main` 手动运行清单审批工作流，选择成功构建的 `build_run_id` 并确认 `approval_confirmed`。下载 `stock-v4-approved-<审批 run ID>-<attempt>` 中的 `release.env`。切换容器须由操作者在约定窗口单独执行。[验收与构建](../.github/workflows/verify-build.yml) · [清单审批](../.github/workflows/deploy.yml)

[规则追踪与配置](../docs/strategy-policy.md) 使用同版本的 API、Web 静态资源和月报脚本。部署后核对 `/rule-configuration.js` 可加载，登录后从 ETF 与个股追踪行分别打开参数并返回。该功能沿用迁移 `0035`，回退时同步还原这三处代码。

## 准备执行环境

生产根目录为 `/opt/1panel/apps/local/stock-system`。三个应用容器共用现有 `1panel-network`，依赖 1Panel 的 PostgreSQL、Redis。启用原生研判还需 OCTOP。保留运行中的私有配置。[发布脚本](release.sh)、[基础 Compose](docker-compose.prod.yml) 和启用自动化时的 [覆盖文件](docker-compose.automation.yml) 必须取自本次构建提交：可以先安装到部署根目录的 `deploy/`，也可以从导出的 `deploy/` 目录运行脚本并设置 `STOCK_DEPLOY_ROOT=/opt/1panel/apps/local/stock-system`。部署根目录里遗留的旧版脚本可能缺少新设置的校验。

| 路径 | 设置 |
| --- | --- |
| `.env` | 普通文件，0600。生产数据库 `postgresql:5432/stock_v4_prod`，Redis `redis:6379/0`，键前缀和运行空间使用 `stock-v4:prod:`。当前版本显式配置 `MODEL_EVALUATION_RULE=v2.2` 和 `REGIME_MODE=DUAL`。 |
| `data/workspace.token`、`data/octop-native.token` | 分别为工作台和原生 MCP 的独立令牌，各为一行 32–128 位字母、数字、下划线或短横线，10001:10001、0600。API 启动时读取两者，基础部署也需要。 |
| `data/trading-calendar.json` | 已核验且覆盖目标日期的交易日历，root:10001、0640。 |
| `runtime/tmp` | 本目录、`api`、`worker`、`web` 子目录和各自的 `system`、`cache` 均为 10001:10001、0700。 |

发布账号须可使用 Docker 并可拉取清单中的 GHCR 镜像。私有包可用带 `read:packages` 的令牌通过 `docker login ghcr.io --username <账号> --password-stdin` 登录。

## 检查与应用

基础 Compose 的 Hermes、官方采集和 QQ 开关默认关闭。使用基础配置时，先在执行脚本的 shell 中导出 `STOCK_HERMES_TRIGGER_MODE=octop`、`ETF_REPRESENTATIVENESS_MODE=V3_ENFORCE`。已启用自动化的部署应在每次 `check` 和 `apply` 中传入对应的设置文件。恢复或回退过程中如要读取基础版本的记录，同样需要这两个环境变量。[自动化设置](AUTOMATION.md)

以下示例用于启用自动化的部署。将两个变量指向已批准文件的绝对路径，先确认维护时段、在途人工操作已结束，以及上一版应用能读取升级后的数据库。

```bash
cd /opt/1panel/apps/local/stock-system
bash deploy/release.sh check "$RELEASE_ENV" --automation "$AUTOMATION_ENV"
bash deploy/release.sh apply "$RELEASE_ENV" --automation "$AUTOMATION_ENV"
```

1. `check` 验证清单中的 commit、两个镜像摘要、部署目录及权限、工作台令牌、日历文件权限、网络和 Compose 配置。日历覆盖和 MCP 令牌还需在启动前核对。
2. `apply` 拉取缺失镜像，记录待发布版本，写入暂停标志。已有版本的后台任务和手动回测队列须连续空闲 1 秒，最长等待 140 秒。后台任务在检查点保存进度，手动回测收尾后退出。超时会保留暂停状态与原 worker。
3. 脚本停止原 worker 并核对退出状态，当前 Compose 的 worker 停机宽限为 480 秒。随后访问原 backend 的 `/health`。当前 API 并发处理请求，健康探测只核验服务和数据库可响应，在途写入须另外核对。
4. 单独运行一次向前迁移，启动三容器并等待健康检查，执行带 PostgreSQL 版本核验和 Redis ping 的冻结回放。成功后切换活动记录并恢复领取。发布脚本不备份数据库。发布记录保存在 `.stock-v4-releases/`，包含镜像清单、Compose 和该次自动化设置。

## 访问、回退与中断恢复

部署设计的执行服务器入口为 `http://36.134.112.19:34234/`。Web 映射至宿主 `127.0.0.1:34235`，systemd 将 TCP 34234 转发至该端口。首次安装代理时，在部署根目录运行以下命令。应用启动后再检查健康端点。

```bash
install -m 644 deploy/stock-v4-workspace-proxy.{socket,service} /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now stock-v4-workspace-proxy.socket
curl --fail http://127.0.0.1:34234/health
```

公网端口访问范围由宿主防火墙控制。HTTP 入口明文传输工作台令牌，HTTPS 站点可由 1Panel OpenResty 反代到 `http://stock-v4-web:8080`。

- `bash deploy/release.sh rollback` 选择上一条成功记录的镜像、Compose 和自动化设置，继续使用已迁移的数据库。保留当前及上一版镜像和私有挂载文件。
- `bash deploy/release.sh recover` 用于中断或自动恢复失败。先检查暂停原因和容器退出状态，再在维护窗口恢复最后成功的应用版本。首次发布失败时，脚本清理该次创建的应用容器。

## 发布前后复核

生产安装使用经审核的镜像摘要及当前活动发布记录里的 `automation.env`。发布前后核对 worker、backend、web 的版本和健康状态，以及模拟现金、委托、成交和持仓。worker 只支持 `HERMES_EXECUTION_BACKEND=sim`（未设置即为 `sim`）。

实盘链路（`hermes-live-follow`、`hermes-qmt-position-sync`）以 systemd 服务独立运行，不随容器发布更新，部署与回退见 [QMT 实盘链路](../docs/qmt-live-shm.md)。

## 调测服务器回归

调测服务器上有一套与 [GitHub 验收](../.github/workflows/verify-build.yml)等价的回归环境：隔离的 PostgreSQL、Redis 容器和后端镜像，脚本在 [deploy/test-rig](test-rig)。

| 项目 | 位置 |
| --- | --- |
| 源码 | `/opt/workspace/stock-v4-source`，跟随 `main`，以只读方式挂载进测试容器 |
| 回归脚本 | `/opt/workspace/ci-rig/ci.sh`、`t.sh`，由仓库 `deploy/test-rig/` 安装 |
| 测试环境文件 | `/opt/workspace/ci-rig/test.env`（不入库），含 `APP_ENV`、`REGIME_MODE`、`MODEL_EVALUATION_RULE`、`DATABASE_URL`、`REDIS_URL`、`REDIS_KEY_PREFIX`、`AUTO_RUN_NAMESPACE` |
| 数据库与缓存 | 容器 `octop221-pg`（容器内端口 54320）和 `octop221-redis`（63794），只供回归使用 |
| 后端镜像 | `octop221-backend:prod-efc0e3e`，按 `efc0e3e` 的 `requirements-stage2.lock` 构建；锁文件变化后需要重建 |
| 结果 | `/opt/workspace/ci-rig/logs/<提交>-suite.log` |
| 本机 Python 环境 | `/opt/workspace/stock-v4-runtime/stage2-venv`，用于不连数据库的单项用例 |
| 历史目录 | `/opt/stock-v4-test-archive-20261214/`，其中 `MANIFEST.txt` 列出已停用的旧测试容器和恢复方法 |

```bash
cd /opt/workspace/stock-v4-source && git pull --ff-only
install -m 0755 deploy/test-rig/ci.sh deploy/test-rig/t.sh /opt/workspace/ci-rig/
/opt/workspace/ci-rig/ci.sh                                # 迁移升级、全量用例、ETF 验收、前端检查
SRC=/path/to/checkout /opt/workspace/ci-rig/ci.sh 标签      # 测试另一份检出，日志名用给定标签
cd /opt/workspace/ci-rig && ./t.sh -m unittest tests.test_live_follow -q    # 单项用例
```

每次运行 `ci.sh` 都会重建测试库并清空测试 Redis，脚本用文件锁保证同一时间只有一轮。运行期间不要更新被测试的检出。

## 个股双账户发布

使用与应用相同版本的 Compose 和 release.sh，先按本手册执行迁移并确认 0033，再按 [自动化配置](AUTOMATION.md) 同步后端与 worker。双账户默认关闭。observe 阶段核对真实报告首见时效、在途复用与请求回执，paper 阶段检查两户资金和订单。回退前先在同一实验下使用 drain 确认无在途与持仓，再关闭开关并按版本流程回退。保留新增表和回执。

## 策略中心与规则追踪（调测）

迁移 0034 增加 strategy_policies、strategy_shadows、strategy_journal 与 strategy_simulations。先备份并按现行模式迁移，再一起更新 API、worker、Web，月报脚本与后端模块须配套。迁移本身不预约政策。验收需核对后端 smoke --offline、nginx -t、资源 MIME、未知路径、08:55 截点、工作进程取消与租约恢复。调测时对两类规则页分别发起四路同条件冷查询，核验四份响应内容一致、一次读库计算及控制接口可用。保留原有线程数和 Nginx 限制。容量边界见[策略中心](../docs/strategy-policy.md)。上线前另评估决策日志增长、历史留存与高峰数据库开销。

## 策略与模块配置 0035

生产 API 和 Worker 使用相同命名空间。ENABLE_RULE_DIMENSIONS、ENABLE_STRATEGY_POLICY、ENABLE_POLICY_SIMULATIONS 默认开启，保留显式 false 作为应急限制。停用试算前先取消或等候现有任务终结。详见[策略中心](../docs/strategy-policy.md)。

1. 发布前确认无在途实盘父单和正在运行的写任务，备份业务库、活动版本、部署配置与 SQLite 在线备份。用 pg_restore 检查清单，用 integrity_check 核验 SQLite。
2. 使用本次构建的 deploy 目录、已审批摘要和活动 automation.env 依次运行 check 和 apply。核对 0035、四个模块的初值、账户版本、现金、在途、QQ 和 Redis 通道、工作台 API 及服务健康。同步月报任务所用的 tools/monthly_book.py 和后端模块。
3. 回退前核对在途任务、有效和预约策略、模拟任务、订单与持仓的校验器。旧镜像依赖环境变量，须逐项比对模块设置，禁止用旧 paper 覆盖 drain。旧版无法处理的状态先由兼容版本收尾。关闭 QQ 后回退还需核对 module_bootstrap.qq_enabled 与旧配置一致。保留数据库、回执与历史，按固定摘要回退。
