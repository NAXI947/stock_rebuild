# Stock V4 手动发布

## 隔离 QMT 演练

使用两台机器各自的 `test/dry_run/<account_alias>`、受限 SFTP 账号及独立数据库，凭据由宿主机提供。代码包从调测分支导出并核对 SHA-256。命令见[运行记录](../docs/qmt-development-log.md)。停止演练时先禁止新授权，维持 Windows 和文件消费，待活动父单与预占清零、核对回执并导出账本后停止演练进程。生产 worker 继续使用现有配置。

推送 `main` 后，GitHub Actions 先运行验收，再构建、冒烟测试并发布 backend 和 Web 镜像。收到执行服务器的发布通知后，在 `main` 手动运行清单审批工作流，选择成功构建的 `build_run_id` 并确认 `approval_confirmed`。下载 `stock-v4-approved-<审批 run ID>-<attempt>` 中的 `release.env`。切换容器须由操作者在约定窗口单独执行。[验收与构建](../.github/workflows/verify-build.yml) · [清单审批](../.github/workflows/deploy.yml)

## 准备执行环境

生产根目录为 `/opt/1panel/apps/local/stock-system`。三个应用容器共用现有 `1panel-network`，依赖 1Panel 的 PostgreSQL、Redis。启用原生研判还需 OCTOP。保留运行中的私有配置，并从本次构建提交安装 [发布脚本](release.sh)、[基础 Compose](docker-compose.prod.yml) 和启用自动化时的 [覆盖文件](docker-compose.automation.yml)。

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

### QMT 行情＋交易端 dry-run

在独立账本注册 require_qmt_model 后，通过 Windows 接收程序和 QMT 模型 HERMESDRY1128 核验本地交接。部署、绑定配置、失败回执与有序回退见[QMT 主文档 §8–9](../docs/hermes_qmt_sftp.md)。既有生产 worker 使用 sim。

Windows 桌面启动器「启动交易链路控制台.cmd」从本机已绑定配置启动面板与接收程序。新注册账户可用 require_operator_panel=true 强制人工开启；原生模型绑定独立设置。首次接入、启动状态及停止后收尾见[主文档第 10 节](../docs/hermes_qmt_sftp.md)。

**主线发布与复核**

生产安装使用经审核的镜像摘要及当前活动包的自动化设置。发布前后核对 `stock-v4-worker` 的执行后端（未设置时取 `sim`）、模拟现金、委托、成交和持仓。检查 worker、backend、web 的版本和健康状态。三端同步与 2026-11-28 发布结果见[版本记录](https://github.com/NAXI947/stock_rebuild/releases/tag/qmt-dry-run-20261128)。

### QMT 面板演练观察进程

运行入口为 `python -B -m qmt_bridge.link_alerts --queue /queue --account exec-paper --state /state/alerts.db --calendar /calendar/trading-calendar.json --socket /relay/bridge.sock`。仅挂载演练的 heartbeat 与 heartbeat_archive、交易日历及经选择的 QQ relay，用独立持久目录写告警 SQLite，单实例运行。省略 --socket 时仅记录待发通知。本次 exec-paper 使用操作者指定的现有 QQ，所有通知标注演练。回退前停止观察进程，保留状态库。在 Windows 先暂停并核清在途，备份账本、纸面账本和运行配置再升级。旧代码不识别 EXIT_ONLY；如需回退，须退出面板并停止其演练接收程序，按已核对的回执恢复兼容版本和账本。见[面板开发与验收](../docs/hermes_qmt_sftp.md)。
