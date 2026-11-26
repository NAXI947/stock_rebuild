# 候选池 D1–D4 测试服务器验收

> 历史归档 · 本文保留当时的实现和验收数据。当前规则见 [ETF 候选池与板块代表性](../etf-v3.2.md)。

2026-11-24，测试目录 /opt/workspace/stock-v4-etf-v32，运行空间 stock-v4:test:d1d4-20261124。

## 代码与配置

- product_materials.py 共享已保存的同交易所规则，保留原 URL、SHA256 和取得时间。材料发现忽略提示性公告，寻找全文。
- product_verification.py 将材料中的完整指数名称与目录绑定的代码关联，逐条验证原文引用，维护任务回核后发布。
- etf_representativeness.py 按冻结策略的 entry_exposure_floor 过滤新候选。缺权重或暴露低于 15% 时转观察。
- tools/activate_etf_candidate_pool.py 检查 D1 四只产品和至少六只已核验产品后，追加启用映射。
- 旧报告的冻结参数维持其原始口径。自动退出规则继续使用 hermes_signal_cycle_v2_1。

## 真实数据结果

D1 指定的 158012、159176、159325、159582 全部完成官方原文回核并发布，均有 5 个已收盘交易日的已保存成交额。
11 月 19 日停留的 19 个目标逐项复核，银行与证券行业 4 只发布，其余 15 只是宽基或增强策略，继续显示范围限制。

D2 复用原维护函数和持久请求预算，补入 8 个指数的 2026-10-30 权重。
H30590.CSI 64 条，980022.SZ 50 条，000936.CSI 51 条，931079.CSI 50 条，
399389.SZ 70 条，931160.CSI 50 条，931271.CSI 50 条，931406.CSI 50 条。
每份资料保留来源批次与真实取得时间，完整性仍按来源证据核定。

D3 保留已有归属行，追加三个板块的最高暴露配对，并完成其产品原文核验。

| 板块 | 指数 | 可选产品 | 已知暴露 |
|---|---|---|---|
| 机器人概念 | 980022.SZ | 159530.SZ | 100.0000% |
| AI应用 | 399971.SZ | 159805.SZ | 93.4600% |
| 光通信 | 931160.CSI | 515880.SH | 82.1930% |

D4 激活映射 candidate-pool-50cf34f1d805065bd6ab22b0798c2803，策略 etf-representativeness-v4。
经过产品、产业归属、15% 暴露、已存成交额核对的可选产品共 7 只，
包括 D1 四只和 D3 三只。这里统计的是研判候选资格，成交继续核对当时报价与冻结交易规则。

真实材料、维护回执、逐项复核及候选验收保存在测试服务器
/opt/workspace/stock-v4-runtime/d1-review19.json、
/opt/workspace/stock-v4-runtime/d2-result.json、
/opt/workspace/stock-v4-runtime/d1d4-acceptance.json。
测试源数据通过执行服务器只读取得，补充材料与权重只写入测试环境。

## 运行与测试

从仓库根目录运行，PRIVATE_ENV 为私有环境文件的绝对路径。

```bash
python -B -m tools.activate_etf_candidate_pool --env-file "$PRIVATE_ENV"
python -B -m unittest discover -s tests -p test_candidate_pool.py -v
python -B -m unittest discover -s tests -q
PYTHONPATH=tests python -B -m unittest tools.etf_v32_acceptance -q
python -B -m modules.strategy_hermes.runtime smoke --offline
```

测试服务器隔离回归入口为 /opt/workspace/stock-v4-runtime/phase0-qa.sh。
候选池真实数据核对入口为 /opt/workspace/stock-v4-runtime/d1d4_check.py。
