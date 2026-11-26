# 板块与 ETF 信息页

工作台“板块与 ETF”展示已采集的板块和 ETF 行情，可按名称或代码搜索，并查看来源、观测时间及最近已保存报告中的明确关联。刷新、翻页和行情推送只读取本地快照、目录与报告。研究候选及其入场条件见 [ETF 候选池与板块代表性](etf-v3.2.md)。

鉴权接口为 `GET /api/v2/workspace/sector-etf-info`，支持参数 `kind=sectors|etfs`、`q`、`sort`、`page`、`page_size`。默认按涨跌幅降序、每页 20 项，最多 100 项。板块可按强度排序，ETF 可按成交额排序。ETF 简称优先读取已存目录，缺项可读 `APP_ETF_INFO_MAPPING_FILE` 后备映射，仍缺时显示代码和“名称待补”。简称由 [ETF 资料维护](etf-reference-maintenance.md) 补齐。

页面入口为 [web/app.js](../web/app.js) 的 `renderSectorEtf`，查询实现为 [sector_etf_info.py](../modules/strategy_hermes/sector_etf_info.py) 的 `read_info`。

```sh
python -B -m unittest discover -s tests -p test_sector_etf_info.py -v
```
