# QQ 消息模板

源模板位于 [qq_templates](../modules/strategy_hermes/qq_templates/)。自动化 Compose 从宿主 `${STOCK_DEPLOY_ROOT}/deploy/qq-templates` 只读挂载，后端和 worker 使用 `APP_QQ_TEMPLATE_DIR` 指定目录。OCTOP 的日常答复从其只读模板目录读取。

| 文件 | 用途 |
| --- | --- |
| `research.txt` | 五轮模拟交易、持仓、交易限制、市场与板块提示。v2.2 详细依据保留在工作台。 |
| `maintenance.txt` | ETF 资料维护的状态、资料日期、缺项及任务 ID。 |
| `status.txt` | 失败、跳过、暂停及原生会话异常。 |
| `validation.txt` | 用已核实的联调结果生成人工验收消息。 |
| `daily.txt` | 投研助手在 QQ 日常会话中的答复排版。 |

模拟账户盘中执行回执（`【Hermes 模拟交易】` 的成交、撤单、候补转待买）不使用上述模板，由 [v22_execution_notices.py](../modules/strategy_hermes/stage2/v22_execution_notices.py) 在账户事务内按 `QQ_LIMIT` 分批冻结写入 Outbox。薄盘口撤单写作“盘口卖一总挂单 X 元低于流动性门槛 20,000 元”，释放的预占另列。红灯期间入场的买入成交（持仓 `sys_risk_at_open=true`）在行末加“红灯期间入场，实盘不跟”。研判简报里待买单的盘口复核状态由 [notifications.py](../modules/strategy_hermes/stage2/notifications.py) 的 `_quote_wait_label` 生成。

## 修改与重试

- 每个 `{{字段名}}` 必须恰好出现一次。可修改文字、空行和多字段布局。每个模板最多 8 KiB、64 行，每行最多 300 字符。各类字段由 [qq_templates.py](../modules/strategy_hermes/qq_templates.py) 的 `FIELDS` 定义。
- 已部署的模板热更新后，新消息读取新版本。已开始投递的消息保存正文和模板 SHA-256，重试复用同一正文。正式报告限 1,500 字符，维护消息限 1,400 字符；超长按完整条目取舍。
- 模板校验失败时，正式推送使用镜像内的批准版本并记录 `template_fallback`。旧研究报告可按原字段读取兼容模板，日常模板不可用时沿用原会话答复。字段发生变更时先发布支持新字段的程序，再同步对应模板。
- `ENABLE_QQ_TASK_NOTICES` 控制生产 LIVE 的原生任务状态通知。端点使用 MCP Bearer 鉴权并核对任务身份、时效和字段。白名单保留旧任务 ID，当前活动定时见 [OCTOP 自动化](octop-native-automation.md)。

## 验证

```sh
python -B -m unittest discover -s tests -p 'test_qq_*.py' -v
```

数据库用例需要隔离 PostgreSQL、Redis 和 `STAGE2_TEST_ENV_FILE`。投递与重试逻辑见 [notifications.py](../modules/strategy_hermes/stage2/notifications.py)，挂载配置见 [自动化 Compose](../deploy/docker-compose.automation.yml)。

## 盘中简报

v2.2 按交易审计原因分组列出 ETF，同一标的可有多项限制。转弱检查与开仓限制分别解释。
新记录的 quote_issue 细分报价缺失、超时、暂停和价格基准缺失等情况。历史记录沿用通用原因。
发布时同步 research.txt 到受管模板目录。验证时使用 tests/test_qq_visual_report.py 和 tests/test_qq_templates.py。
