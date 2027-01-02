# 五轮研判的部署与运行核对

五轮时钟由 OCTOP 原生专家持有。股票系统的唯一 worker 消费轮次、保存报告与模拟结果，并监督 Redis Outbox 投递。基础部署的开关和镜像发布步骤见[手动发布](README.md)。模型、任务配置和失败轮次恢复见 [OCTOP 原生自动化](../docs/octop-native-automation.md)。

## 宿主文件

下列路径相对于 `/opt/1panel/apps/local/stock-system`。自动化 Compose 只读挂载行情目录、桥接套接字和 QQ 模板目录。

| 路径 | 用途 |
| --- | --- |
| `data/trading-calendar.json`、`data/etf-mapping.json` | 覆盖目标日期的交易日历、已核验的 ETF 初始映射。运行时结合数据库读取已发布资料。 |
| `data/octop-native.token` | 原生 MCP 独立凭据，与 OCTOP 连接器配对。文件 10001:10001，0600。 |
| `automation/feed/` | 正式采集使用 `tickflow.json` 和 `kaipanla/041_*.json`，每个启用的开盘啦接口对应一份捕获文件。Findesk IOPV 启用后读取 `findesk.json`，盘后 Tushare 任务默认读取 `tushare-eod.json`。私有源文件供 UID 10001 读取。 |
| `automation/octop-host.env` | root 所有、0600。`STOCK_V4_OCTOP_CONTAINER` 对应现场 1Panel 容器，QQ 启用时填写核验过的 `STOCK_V4_QQ_ROUTE_SHA256`。 |
| `runtime/octop-rpc/` | 套接字目录，root:10001、0750。worker 通过 `bridge.sock` 使用受控 MX、QQ 操作。 |
| `deploy/qq-templates/` | 新消息使用中央模板目录。排版、版本和历史待发消息兼容见 [QQ 消息模板](../docs/qq-message-templates.md)。 |

桥接程序、技能文件和 systemd 单元取自同一发布提交。将 [桥接程序](../modules/strategy_hermes/stage2/octop_bridge.py) 安装为 `deploy/octop_bridge.py`，[研判技能](../skills/a-share-hotspot-scout/SKILL.md) 安装为 `deploy/a-share-hotspot-scout.md`，历史简报模板安装为 `deploy/qq-brief.md`，三者均为 root:root、0644。将 [入口脚本](octop-stdio.sh) 安装为同路径的 root 所有可执行文件。用 `sha256sum` 对照源文件核验安装副本。

```bash
cd /opt/1panel/apps/local/stock-system
install -d -m 750 -o root -g 10001 automation automation/feed automation/feed/kaipanla runtime/octop-rpc
install -m 644 deploy/stock-v4-octop.socket deploy/stock-v4-octop@.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now stock-v4-octop.socket
systemctl is-active stock-v4-octop.socket
```

## 原生补丁与资料补采

OCTOP 由独立的 1Panel Compose 管理。升级原生补丁时，用同一提交的 `tools/prepare_octop_native_patch.py` 和固定原厂镜像生成清单。在调测和执行容器内分别核对清单中五个目标文件的 SHA-256，包含 `manager.py` 和 `stock_qq_daily.py`。更新 Compose 的持久只读挂载后，重建 OCTOP 容器并核对健康状态与定时任务。

ETF 权重维护的原始任务出现失败回执时，可在执行机运行 `docker exec stock-v4-worker python -m modules.strategy_hermes.etf_maintenance <原任务ID>`。输出包含补采任务 ID 和从原回执核出的指数。补采复用原资料日期，按实际获取时刻发布。再次提交同一原任务会返回已有补采任务。

## 自动化设置文件

`release.sh check` 和 `apply` 的 `--automation` 参数接收独立的小型 `KEY=value` 文件。必填项如下，正式运行配置 `MODEL_EVALUATION_RULE` 和 `REGIME_MODE` 放在应用 `.env` 中。

```text
STOCK_AUTOMATION_HERMES=true
STOCK_HERMES_TRIGGER_MODE=octop
ETF_REPRESENTATIVENESS_MODE=V3_ENFORCE
```

| 可选设置 | 行为 |
| --- | --- |
| `STOCK_AUTOMATION_COLLECT` | `true` 启用本 worker 的官方采集。同一数据集使用一个采集入口；五轮复用 v2.2 已提交的 ETF 行情。 |
| `STOCK_AUTOMATION_SNAPSHOT_KEY` | 共享行情键，默认 `stock-v4:prod:source:market`。使用现有行情发布端时，指向经核验的同一生产命名空间。 |
| `STOCK_AUTOMATION_FINDESK`、`STOCK_AUTOMATION_STOCK_RESEARCH` | 分别启用 IOPV、个股行情研究，两项均依赖官方采集。 |
| `STOCK_AUTOMATION_QQ` | 核对私聊路由和回执后启用。发送失败按已持久化的正文和投递状态处理。 |
| `STOCK_LEFT_RIGHT_EOD_CODES` | 可选盘后研究范围，1–50 个唯一的带交易所后缀代码，逗号分隔。 |
| `STOCK_DIRECTION_RETENTION` | 原生轮次方向保留：`on`（默认，按强弱保留至多 30 个板块，未入选的活动方向移出轮动链）、`off`（带入全部活动方向，用于回退）。规则见[现行策略 2.1](../docs/strategy-and-architecture.md#21-冻结输入与发现顺序)。 |
| `STOCK_NEWS_DISCOVERY` | 新闻发现板块：`shadow`（默认，只在报告中记录新闻热度前列、价格发现未选中的板块）、`on`（把至多 4 个这样的板块加入研判）、`off`（不读新闻）。见[新闻窗口](../docs/news-pipeline.md)。 |
| `STK_PEN_ENABLED`、`STK_PEN_SAMPLING`、`STK_PEN_FIXED`、`STK_PEN_EXIT_REPLAY` | 个股穿透验证研究模块（`v1.4`）四阶段开关，默认全部 `false`（同步注入 `stock-backend` 与 `stock-worker`）。仅研究用途，不影响实盘交易与模拟账户；状态源放行门仅要求日级 Tushare `stock_st` 与 `suspend_d` 完整（盘中临停覆盖门禁已忽略，显式事件仍生效）。 |
| `STK_DUAL_MODE` | 默认 `off`。启用依赖实时采集、`STK_PEN_ENABLED=true`、`STK_PEN_SAMPLING=true` 及交易日历。先用 `observe` 记录重排与取数，完成时效和请求核对后使用 `paper`。退出时先用 `drain` 撤剩余买单并继续管理持仓，清仓且无在途后切回 `off`。 |
| `STK_DUAL_EXPERIMENT` | 默认 `baseline`，1–40 个英文、数字、下划线、点或短横线。后端和 worker 使用相同设置，每个新版本使用新实验名。账本和退出参数跨重启保留。 |
| `STOCK_LIGHT_ROUNDS` | `on` 开启 `D5` 轮间轻观察（后端 MCP 挂载 `stock_hermes_light_*` 三工具、worker `inter_round_watch` 注入正式轮只读参考）；默认 `off`。须配合 `tools/configure_octop_light.py --apply --enable-cron` 在 OCTOP 注册 `10:05/11:05/13:35/14:50` 定时任务。 |
| `STOCK_OPPORTUNITY_SCAN` | `on` 在 `IntradayBreadth` 每次提交 `018`/`041` 分钟批次后运行 `run_minute_opportunity_scan` 写入 `opportunity_scans`；默认 `off`。 |
| `STOCK_FAST_DEPTH` | `on` 启用 `QuoteMonitor` 早盘预热/超价等待期 `1–2s` 快速五档（遇 429 或连超时自动退回 `>=5s`）；默认 `off`。 |
| `STOCK_ASYNC_REPORT_ENRICHMENT` | `on` 启用 `D4` 异步报告补全（`report_enrichments`）；默认 `off`。 |

通过 [发布流程](README.md) 带上设置文件后，核对工作台「运行状态」中的 worker 开关、行情源时间和投递状态。在 OCTOP 中核对专用专家、模型及五个任务。数据库的报告回执、Redis 投递和 QQ 投递分别记录。

## 运行核对

```bash
docker logs --since 1h stock-v4-worker
journalctl -u 'stock-v4-octop@*' --since '1 hour ago' --no-pager
```

从已验收的源码目录，将[只读审计脚本](../tools/production_live_audit.py)经标准输入交给运行中的 worker。默认查询北京时间当天，可在命令末尾加 `--day YYYY-MM-DD` 指定交易日。

```bash
docker exec -i stock-v4-worker python -B - < tools/production_live_audit.py
```

在 `rounds` 核对计划时间、观测时间、实际发布时间、请求次数和通知回执。`day_totals.actual_trades` 统计人工记账，两个 `simulation_*` 计数取自旧模拟订单和成交表。核对 v2.2 交易时，打开工作台 → 回测工作台 → 自动周期，查看对应订单、成交与等待原因。该视图直接读取当前运行空间的 `v22_accounts`。[工作台账本读取](../modules/strategy_hermes/workspace_archive.py)

## 0035 后的配置来源

首次启动采用本次发布的 Worker 配置初始化 stock_penetration、stock_dual、news_discovery、qq_push。已有账户优先加载持久化修订，新账户从部署配置引导。API 不写 v0，数据库故障时保持上次状态并停止领取受控任务。完成初始化后以上业务开关通过系统管理变更，保留部署设置供旧版本回退核对。基础设施凭据与本机控制台权限保持原范围。

每次发布核对四条 APPLIED 记录、module_lane_state 心跳、QQ 通知目标、双账户实验和盘口复用。关闭后的任务须等待最新回执。盘前成功后检查 round_news_policy 与当日报告的新闻版本一致。

## 研判验证开关

[研判验证 v1.2](../docs/research-validation-v1.2.md) 列出四项配置、双容器回读、提示词更新和回退顺序。先运行 0040 迁移和兼容代码，初始值为 v1、off、off、off。影子统计会写研究表并登记采集需求，应在放行盘后采集前核对账户权限与预算。
