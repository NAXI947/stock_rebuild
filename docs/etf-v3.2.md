# ETF 候选池与板块代表性

OCTOP 准备新轮次时冻结一份策略，包括映射版本、产业归属版本、板块成员、指数权重、参数和资料截止时间。当前运行模式为 `ETF_REPRESENTATIVENESS_MODE=V3_ENFORCE`。工作台、QQ 和模拟入场共用该轮保存的配对和选择结果。ETF 选择、账户分配与模拟交易的衔接见 [Hermes 研判到买卖链路](hermes-研判到买卖链路.md)。

## 新开仓条件

| 核对项 | 处理方式 |
| --- | --- |
| 候选池激活 | 自动研判要求映射的 `candidate_pool` 为 `{"version":"candidate-pool-d4-v1","entry_exposure_floor":"0.15"}`，冻结策略版本为 `etf-representativeness-v4`。缺少激活记录时保留观察项，原因是 `CANDIDATE_POOL_NOT_ACTIVATED`。 |
| 板块与指数关联 | 对冻结成员和已知指数权重求交集并加总权重。完整输入给出实际暴露，部分权重给出已知下限。已知暴露至少 15% 才能进入新开仓候选。 |
| 大板块 | 成员数达到 300 时，还须有生效的产业归属或显式板块—指数关系。仅有成员重合的配对标为 `BROAD_SECTOR_UNATTRIBUTED`。 |
| 成交额 | 取研判日之前最近 5 个已收盘交易日。查询范围内至少有一条该日 14:00 起的观测才计该日，各产品取自己已保存的最后一条累计成交额。至少 3 日有效且均值达到 500 万元。缺日数标为 `TURNOVER_UNAVAILABLE`，不足金额标为 `LOW_TURNOVER_REJECTED`。报告保留均值与日数；AUM 和 ADV 是另外的资料。 |
| 产品及成交 | 仅纳入按目录与交易所规则表准入的境内被动行业或主题 ETF（[ETF 资料维护](etf-reference-maintenance.md)）。发布和待买成交还会核对现行产品资料，成交另依账户、有效报价、盘口和交易规则判断。已持仓退出按周期规则处理。 |

权重完整以 Tushare `index_weight` 的权重和为准（100%±0.5%）。部分权重只有在已核验板块成员、掌握权重总量且有登记样本数时才给出可能暴露上界。未知权重和产品资料缺项保留在对应配对。

## 维护与验证

- 候选池激活工具先核验 158012.SZ、159176.SZ、159325.SZ、159582.SZ 四只产品及至少六只合格产品，再追加映射。同一策略已启用时返回 `CURRENT`。测试服务器 11 月 24 日验收了七只产品。
- 当前归属查已发布映射，登记流程见 [产业归属登记](etf-taxonomy-registration.md)，准入与维护见 [资料维护](etf-reference-maintenance.md)。
- 冻结和配对计算见 [etf_representativeness.py](../modules/strategy_hermes/stage2/etf_representativeness.py)，成交额取样见 [etf_statistics.py](../modules/strategy_hermes/stage2/etf_statistics.py)，强制激活入口见 [native_rounds.py](../modules/strategy_hermes/stage2/native_rounds.py)。

以下回放使用隔离测试库和保存的真实轮次档案。激活命令会写入所选环境，使用其私有配置文件。

```sh
python -B -m tools.activate_etf_candidate_pool --env-file "$PRIVATE_ENV"
python -B -m unittest discover -s tests -p test_candidate_pool.py -v
python -B -m unittest discover -s tests -p test_etf_representativeness.py -v
PYTHONPATH=tests python -B -m unittest tools.etf_v32_acceptance -q
python -B -m tools.replay_etf_v32 --test-env "$TEST_ENV" --archive "$FROZEN_ROUNDS"
```

## 轻研判证据复用

启用 [v1.2](research-validation-v1.2.md) 的 v2 轻轮时，复用正式映射、历史统计叠加、配对暴露、准入和静态支撑事实。相同 ETF 的报价只传一份，分别保存板块配对与短引用。观察级产品不作为有效关注标的，缺少对齐报价时禁用跟随推断。模型可选产品不含账户买入能力判定。
