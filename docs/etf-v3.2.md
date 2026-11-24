# ETF V3.2 调测说明

2026-11-24 阶段零更新。自动交易周期仅执行 `hermes_signal_cycle_v2_1`；配置须显式指定
`MODEL_EVALUATION_RULE=v2.1`、`REGIME_MODE=DUAL`、`ETF_REPRESENTATIVENESS_MODE=V3_ENFORCE`、`HERMES_TRIGGER_MODE=octop`。
旧版周期快照用于历史查询，五轮研判统一由 OCTOP 触发。下文涉及旧模式或迁移工具的描述为历史记录。


开发基线为 `1ea1d76fea907d56b4a3cd7b2267b83bd33dc230`，实现已并入 `main`（`ETFv1.0` 为 `7ad5d89`，`ETFv1.1` 为 `4dba6bd`，验收整改提交为 `2d027f9`）；该基线提交不在 `main` 的历史中，原实现分支 `feat/etf-v3-2` 未保留在远端。实施参数版本为 `etf-representativeness-v1`。策略阈值在研判准备时冻结。默认模式为 `V2`，调测可分别设定 `V3_SHADOW` 和 `V3_ENFORCE`。

| 环节 | 代码入口 |
|---|---|
| 准备和选择 | `stage2/octop_analyst.py`、`stage2/penetration.py`、`stage2/research_facts.py` |
| 代表性与聚合 | `stage2/etf_representativeness.py`、`stage2/etf_support_facts.py` |
| 建周期和发布 | `stage2/worker.py`、`stage2/postgres.py`、`ledger.py` |
| 资料推进 | `stage2/mapping_maintenance.py`、`stage2/reference_policy.py`、`product_materials.py`、`product_verification.py` |
| 核验和归属发布 | `tools/replay_etf_v32.py`、`tools/publish_etf_taxonomy.py`、`tools/etf_taxonomy_container_script.py` |

以上未带目录前缀的业务文件位于 `modules/strategy_hermes/`。

国证创业板指和国证生物医药的指数身份保留各自代码。权重通过现有 Tushare `index_weight` 请求入口，基于选中日期、标识、成分唯一性、样本数量及总权重容差核验。官方编制说明提供 100 与 30 的样本数量依据。资料不足时保留已知部分或现有验证版本。`absolute_weight_proof` 只在本批数据支持时写入：成份集合已按官方集合或样本数量核验完整；或官方集合、样本数量显示本批缺少成份，且已知权重合计低于 1 减容差。证明内保存依据类型、行数、官方数量和权重合计。无官方参照、子集合计已达 1、或含官方集合之外的成份时不写入，配对按上界未证明处理。 [创业板指编制说明](https://www.cnindex.com.cn/docs/gz_399006.pdf) · [国证生物医药编制说明](https://www.cnindex.com.cn/docs/gz_399441.pdf)

维护仍在 10:00 和 14:15 既有槽位运行，每个逻辑任务沿用 120 次请求和 12 分钟预算。指数权重来源对同一请求窗口在两个不同交易日都成功返回空结果时，记为 `CONFIRMED_SOURCE_MISSING` 并保存首次空结果日期，当日缺项复核不再请求，次日仍在尝试上限内复查；单次空结果仍是 `NOT_PUBLISHED` 并保留当日复核机会。材料线索有版本与目标记录，经营范围和交易规则通过原产品六字段核验发布。未知权重和成员缺口继续显示并分项补齐。

## 调测命令

```bash
# 在隔离 PostgreSQL/Redis 环境设置仓库 CI 所用的测试环境变量。
python -B -m unittest discover -s tests -q
# T01–T32 及补充边界验收；与上一条共用隔离队列，须在其后顺序执行。
PYTHONPATH=tests python -B -m unittest tools.etf_v32_acceptance -q
python -B -m modules.strategy_hermes.runtime smoke --offline
node --check web/app.js
node --test tests/test_data_coverage_ui.mjs tests/test_left_right_ui.mjs
python -B -m tools.replay_etf_v32 --test-env /absolute/test.env --archive /absolute/frozen-rounds.jsonl.gz
```

报告已保存的配对分组为空的板块，在 QQ 简报和工作台统一显示「当前资料范围未找到」；两处读取同一份已保存结果，不各自重算。

回放输入为相同的已发布研判任务快照与真实模型提交，包含当时使用的映射和行情。当前回放输出 V3 执行模式的方向、推荐、周期和通知队列。回放命名空间单独生成，通知只写入隔离队列。

产业归属由经核验的 `version` 和 `rows` 组成。每行包括 `sector_id`、`index_code`、`family_id`、`canonical_branch_id`、`available_at` 和 `evidence_refs`。导入按原映射发布事务执行。

```bash
python -B -m tools.publish_etf_taxonomy --environment-file /absolute/test.env \
  --mapping-file /absolute/etf-mapping.json --taxonomy-file /absolute/reviewed-taxonomy.json
```

## 大板块入场约束（etf-representativeness-v2）

2026-11-20 用户授权，按「先避免亏损、宁可少做」收紧新开仓。成员数不少于 300 的板块，成员重合度分不开对口与不对口的指数：
生产 11-20 10:35 的报告里，算力板块（1,026 只成员）对中证全指家用电器的暴露是 70.6%，对中证计算机主题是 78.2%。
这类板块的配对只有在已发布的产业归属（带依据、已到生效时间）或显式关联存在时才允许新开仓，否则状态为
`BROAD_SECTOR_UNATTRIBUTED`，仍作为观察项显示。参数 `broad_sector_min_members=300` 随策略一起冻结；
此前冻结的策略没有该参数，回放结果不变。只影响新开仓，减仓、清仓和已有周期沿用各自冻结的规则。提示词文本未变，仍为
`etf-representativeness-v1`。

登记的审核口径和发布步骤见 [大板块产业归属登记](etf-taxonomy-registration.md)。已登记产业归属的指数，取权重时与显式关联同级，不排在普通轮换里等待，也不等板块当天转强；否则大板块转强时没有权重，就没有可新开仓的产品。产品核验的名额同样先给已登记指数的产品，每个指数先核验规模最大的一只；其余按成员重合关联的产品保留两个名额，按对 300 只以下活跃板块的暴露从高到低排，与大板块的重合不计入。

## 新开仓成交额门槛（etf-representativeness-v3）

2026-11-22 用户授权。此前规模和 ADV20 只是给 AI 的参考，程序不拦，且 ADV20 逐只采集、每日上限 24 只，生产 11-20 的
四份报告里全部候选都缺 ADV20。自 `etf-representativeness-v3` 起，`V3_ENFORCE` 下通过代表性判断的配对还要过成交额门槛：

* 数据：五轮和轮后补价已经保存的全市场 ETF 行情（`supplier_etf_quote_observations.amount_cny`，当日累计成交额）。
  每个已收盘交易日取该 ETF 最后一条；当日只要有 14:00 之后的采集就算有效交易日。不新增采集，不补历史。
  只读研判时点前已收到的行情（按批次接收时间），回放与当轮看到的一致。
* 口径：研判时点之前最近 5 个已收盘交易日，不含当日。至少 3 个交易日有数据，取这些交易日的均值。
  采集止于当日最后一轮，数值低于全天成交额，不等同 ADV20，也不写入 `adv20`。
* 结果：均值不低于 500 万元可新开仓；低于为 `LOW_TURNOVER_REJECTED`，有效交易日不足 3 个为 `TURNOVER_UNAVAILABLE`。
  两者都进入观察项，AI 不能选，选了也会在发布时被剔除。配对保存 `observed_turnover`（均值、交易日数、门槛）。
* 规模（AUM）不设门槛，仍只作参考。
* 参数 `min_observed_turnover_cny=5000000`、`observed_turnover_sessions=5`、`observed_turnover_min_sessions=3`
  随策略冻结；此前冻结的策略没有这些参数，回放结果不变。只影响新开仓，减仓、清仓和已有周期沿用各自冻结的规则。
  `V2` 和 `V3_SHADOW` 的交易不受影响。提示词文本未变，仍为 `etf-representativeness-v1`。

新上市或刚纳入行情采集的 ETF 要积累 3 个交易日后才可能开仓。

## 生产启用边界

生产正式发布使用经审核的固定镜像。在发布脚本 `--automation` 指定的设置文件中配置 `ETF_REPRESENTATIVENESS_MODE`，该模式会随镜像摘要和 Compose 文件一起保存。先观察 `V3_SHADOW` 的生产差异和数据覆盖，再选择维护窗口为新准备轮次发布 `V3_ENFORCE`。回退恢复上一发布版本所记录的模式，旧设置文件缺少该字段时按 `V2` 处理。已冻结轮次与在途周期沿其保存的版本继续处理。产业归属由有来源的已核验记录逐步发布。
