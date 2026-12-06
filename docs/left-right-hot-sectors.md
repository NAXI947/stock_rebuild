# LEFT/RIGHT 盘后评分与热门板块

在工作台的 LEFT/RIGHT 页面选择日期和模型，查看已保存的评分及缺项。原始榜按所选模型得分降序；“整理后刚转强”“回踩后再转强”使用 `structure_watch_v2` 条件，按 RIGHT 结构分降序，同分按股票代码排序。个股详情展示最近 30 个交易日的双侧评分、收盘价和涨跌幅，缺失或版本切换处保留断线。

热门板块默认展示最近 5 个已保存交易日、每日前 10 名，可扩至 20 日、50 名。最新交易日或当日只展示板块。较早日期读取当日 LR 归档，LEFT ≥75、RIGHT ≥70 各最多 5 只，成员名单采用评分日及之前最近的完整批次，卡片显示实际日期。

## 数据与计算

现行评分版本为 `left_v3.2_tushare_adj` 和 `right_v3.1.2_adj`（历史 `left_v3.1.2_adj` 归档保留读取）。LEFT/RIGHT 全部评分特征与相对强度（申万二级/一级 5 日复权等权收益）均仅读取 Tushare 已入库资料，不再受开盘啦数据缺口阻塞；开盘啦 042 榜单与 046 成员仅用于热门板块页面的展示关联，并标记不完整分页和历史名单缺口。评分是盘后参考，五轮 Hermes 独立运行。

工作台通过 [数据更新与补采](data-updates.md) 的五周期表单生成盘后档案。旧兼容全市场 `collect` 接口另从首个目标日前 280 个自然日预热，覆盖停牌股票所需的实际 K 线和周线。仅重算 `recompute` 读取已保存资料。原始历史档案、日期搜索与详情查询均不触发供应商请求。

## 接口与验证

以下接口均在 `/api/v2/workspace` 下鉴权：

| 入口 | 用途 |
| --- | --- |
| `GET /left-right-info` | 按家族、日期、搜索、结构筛选及参数分页（`structure_mode=ALL` 直连只读查询，不占用形态筛选子进程槽位；`STARTUP`/`PULLBACK` 由独立子进程执行并按数据水印缓存）。 |
| `GET /left-right-history` | 传入 `ts_code`、`trade_date`、`days` 查看个股历史。 |
| `GET /hot-sectors-info?days=5&limit=10` | 查看已保存的板块榜单和历史评分关联。 |
| `GET /left-right-backfill` | 查询最近任务及队列限制。 |
| `POST /left-right-backfill`、`POST /left-right-backfill/cancel` | 提交兼容的手动补采或重算，以及按 `job_id` 取消任务。 |

实现见 [评分计算](../modules/strategy_hermes/stage2/left_right_eod.py)、[分块归档](../modules/strategy_hermes/stage2/left_right_refresh.py)、[结构筛选](../modules/strategy_hermes/structure_screen.py)、[形态读视图与子进程缓存](../modules/strategy_hermes/left_right_views.py)、[热门板块](../modules/strategy_hermes/hot_sectors_info.py) 和 [查询路由](../modules/strategy_hermes/workspace_web.py)。

```sh
python -B -m unittest discover -s tests -p 'test_left_right*.py' -v
python -B -m unittest discover -s tests -p test_hot_sectors_info.py -v
node --test tests/test_left_right_ui.mjs
```
