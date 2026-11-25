# Hermes ETF v2_2 测试端运行

本次实现运行在 `APP_ENV=test`、`FROZEN` 和独立的 `stock-v4:test:v22:` 账户空间。
历史 v2_1 报告和账本供对照。测试账户的订单、成交、持仓、现金、复核和告警从
`FrozenAccount.read()` 或下述回放命令的 JSON 输出读取。用户已将实际佣金推迟至 QMT 接入，
本期为零佣金毛额。默认验收用总资金 50,000 元，建立账户时显式传入。

## 测试端入口

- `modules/strategy_hermes/account_v22.py` 处理已发布五轮报告、跨板块优先级、账户额度、买单预占与买卖撮合。
- `ratchet_v22.py` 计算按档位冻结的止损、保本、减半、移动止盈和隔夜复核。
  三档 ATR 参数表可由账户配置 `ratchet_parameters` 指定。配置与日历随账户保存，重复打开会核对。
- `risk_v22.py` 管理盘前调整、冻结在途周期导入、行情故障和 14:30 轮失败告警。
  公司行动按有来源的权益登记日、除息日、到账日或拆分生效日输入，现金在到账日计入。
- `stage2/v22_worker.py` 在原测试 worker 内启动一个监控线程。通过 `HERMES_V22_TEST_CONFIG`
  指定测试配置 JSON，字段包括 `namespace`、`capital`、`calendar`、`sessions`、
  `failure_threshold`，可选 `corporate_actions` 和 `ratchet_parameters`。
  `sessions` 按交易日给出 `atr_by_code` 与前收盘档位（`regime`、`regime_as_of`），
  或给出 `index_bars` 供既有双指数算法按上一交易日计算。启动使用已有 stage2 serve 的日历、映射、快照来源和 OCTOP transport。
- `stage2/v22_monitor.py` 每 5 秒读取测试行情，按待成交代码批量取得盘口，每批至多 100 只。

  全市场快照保留在内存，账户仅保存相关 ETF 的观测、订单和成交。重试间隔按 5、10、20、30 秒变化。
  冻结测试使用缓存或文件中的已保存盘口。价格、卖一深度、两侧报价与盘口源时间由输入提供。
- `stage2/v22_inputs.py` 使用已发布报告、显式 ETF 选择及同轮冻结事实生成账户事件。
  原生发布事务锁住账户行并写入事件回执；监控与发布共用该账户锁。相同事件可重试，冲突内容会回滚。
- `stage2/v22_replay.py` 是独立的测试回放入口。传入的 JSON 包含 `input_kind="FROZEN"`、
  `capital`、`calendar` 和按时间排序的 `events`。事件含唯一 `id`、到达时点 `at`、
  源时点 `data_at`。单元和数据库测试内有发布、盘口、分红、复核与故障事件示例。

## LIVE 模式的共享 ETF 行情

交易时段由同一命名空间内的一个 v2.2 worker 每 5 秒批量读取 TickFlow `CN_ETF`。Hermes 五轮和待价补价读取该 worker 已提交的当日报价。首批数据到达前按行情缺失处理。盘口和其他数据集沿用各自的采集规则。

行情快照和变更通知在 PostgreSQL 中同事务提交。worker 启动一个独立子进程，领取并重试行情和报告 Redis Outbox，通过 Redis Streams 发布变更。短时超时保留待发事件，Redis 恢复后从已提交快照补发。官方采集模式下，Hermes 直接读取已提交快照。页面收到通知后重新读取本地快照，刷新和 WebSocket 重连均使用本地状态。板块和 ETF 保留各自的观测时间，板块轮次照常更新。

运行入口为 `python -m modules.strategy_hermes.runtime worker` 和 `python -m modules.strategy_hermes.runtime api`。可在 PostgreSQL、Redis 已配置的隔离环境用 `python -m unittest discover -s tests -p test_market_stream.py` 检查实际 HTTP 读取、WebSocket 重连、事务回滚和投递重试。

## 复跑

下列命令在测试服务器仓库根目录执行。专项脚本使用临时的 PostgreSQL 和 Redis，退出后释放容器。

```sh
R=/opt/workspace/stock-v4-runtime
"$R/stage2-venv/bin/python" -B -m tools.replay_exit_v22 "$R/phase0-cycles.json" "$R/phase1-closeout-input.jsonl.gz"
bash "$R/phase23-test.sh"
bash "$R/phase0-qa.sh"
```

自定义冻结场景运行 `python -B -m modules.strategy_hermes.stage2.v22_replay --env-file "$PRIVATE_TEST_ENV" --namespace stock-v4:test:v22:sample "$BUNDLE"`。
归档价格回放仅计算已保存报价能够触发的信号。挂单深度、可交易状态或对手报价缺失时按规则等待或记录跳过原因。
执行端行情额度、采集适配、盘口深度单位、真实 QQ 路由、运行日历与上线迁移留到后续实盘验收。


## 2026-11-25 测试端收尾与实盘交接

同一笔买单收到源时间不变的薄盘口时，按实际的 5 秒重查节拍计数。首次检查和三次重查均未达标时，
记录 `SKIP_THIN_BOOK`、释放预占，并递补下一顺位。订单回执保留处理时点，行情保留原始观测时点。

测试 worker 按生效时点和同一时点的业务顺序补记停机期间的权益登记、除息、拆分、派息。
监控先恢复和报告先发布两种入口共用持久回执；报告内补记与发布在同一事务提交。
若补录一条历史行动时账本已处理过其生效时点之后的事件，应从缺失步骤前的冻结账本恢复并按序回放，
核对份额、成本和应收股息后继续。运行入口仍使用上文测试配置和专项命令。

执行端下一步为接入真实行情、OCTOP 模型、正式模拟账本、工作台和 QQ。
阶段一用同一旧输入两次、仅精简、精简加字段进行历史对照并观察连续 3 个交易日；
阶段二核对从五轮报告到成交和通知的全链路，迁移当时仍在途的周期；
阶段三连续运行模拟盘 1–2 周，逐类核对止损、保本、移动止盈、滞涨、退潮、跨日第二次减弱。
逐类标明真实触发和回放补证。QMT 接入后再开发券商费率、最低收费和净额对账。
