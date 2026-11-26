# 数据覆盖日历

工作台“数据更新与补采”页面按月份展示本地入库情况。可切换日线、周线、盘后评估视图，点击某日查看各数据集的行数、可评分数、原始来源时间及更新时间。提交更新任务见 [数据更新与补采](data-updates.md)。

| 视图 | 判定口径 |
| --- | --- |
| 日线与指标 | 日线、复权因子、每日指标、筹码四项都有入库记录则为有数据，部分有记录则为部分缺项。 |
| 周线 | 以已存交易日历确定当周最后一个实际交易日；其余已开市日期单列为非周结日。 |
| 盘后评估 | `row_count` 统计 LEFT/RIGHT 归档，`ready_count` 统计可评分条数。当归档少于当日日线条数 × 2，显示应有和实际归档量。 |

已实际入库的记录直接展示。开市日北京时间 15:35 后开始计算应有数据。未来待更新、休市、日历未知和非周结日分别显示。日期详情始终展示四项日频数据、周线、盘后评估，并附当天已有的基础、月度和年度记录。合法空结果标为 `EMPTY`，尚未到期为 `NOT_DUE`，已到期且无记录为 `MISSING`。

## 查询与存储

鉴权接口为 `GET /api/v2/workspace/data-coverage?month=YYYY-MM&view=daily`。月份支持 `0002-01` 至 `9998-12`，默认北京时间当前月。`view` 支持 `daily`、`weekly`、`assessment`。返回值包含 `month`、`view`、`latest_business_date`、`summary`、`days`，非法参数返回 `400 INVALID_COVERAGE_QUERY`。

`data_coverage` 按命名空间、数据集和业务日期保存计数。迁移时初始化历史事实，随后由 PostgreSQL 触发器在业务事务内增量维护。接口读取覆盖表和交易日历；刷新不会触发采集。见 [查询和状态实现](../modules/strategy_hermes/data_coverage.py)、[迁移与触发器](../modules/strategy_hermes/stage2/migrations/0013.sql)、[日历交互](../web/data-updates.js)。

## 验证

前端可直接执行。后端集成测试需要独立测试库，先按 [CI 工作流](../.github/workflows/verify-build.yml) 的顺序在空库执行迁移升级测试，再运行覆盖测试。

```sh
node --test tests/test_data_coverage_ui.mjs
STAGE2_TEST_ENV_FILE="$TEST_ENV" python -B -m unittest discover -s tests -p 'test_data_coverage*.py' -v
```
