# ETF 产品资料核验

境内被动行业或主题 ETF 的首次准入和重新核验均需官方原文。产品代码、跟踪指数、适用范围、交易单位、涨跌幅和 T+1 六个字段逐项保留引用。目录中的指数代码可以用官方原文中的完整指数名称绑定。交易单位、结算和涨跌幅可复用同一交易所的已存规则，须核对该规则对本产品的适用条件。

## 从材料到发布

1. **准备材料。** 10:00 主维护和缺项复核沿用既有队列。手动执行 `materials` 时，`target_codes` 可传最多 8 个有实际关联的产品；省略时由服务端选取。材料生产在有界预算内发现官方原文、保存原始字节和源时间，生成 `target_id`。
2. **审阅证据。** 在 OCTOP 维护专家调用 `stock_etf_verification_context(target_id)`，按其 `review_contract` 核读段落。资料不足提交 `NEEDS_MATERIALS` 和具体缺口。完整时调用 `stock_etf_verification_submit`，提交 `APPROVE`、生效时间、规则值、文档、六组原文引用和理由。每条引用绑定已存文档、位置和原文。服务端记录实际审阅者和时间。
3. **回核申请。** 审阅通过生成 `PENDING` 申请。通过 `stock_etf_maintenance_prepare` 提交 `mode=verify` 和实际 `request_ids`，用 `stock_etf_maintenance_status` 跟踪。原生模型的数组参数采用 JSON 数组字符串，如 `'["512480.SH"]'`。手动静态任务允许在盘外执行，使用同一队列及原任务的请求和时间预算。
4. **确认发布。** worker 核对目录身份、规则适用时间和原文摘要，持久化 `VERIFIED` 结果，经父版本校验后在同一事务追加映射并将申请置为 `PUBLISHED`。以回执的申请 ID 和映射版本作为发布依据。产品复核期间暂停新开仓与待买成交，已有持仓仍按周期规则退出。

## 运维导入

从仓库根目录运行。生产容器可从进程环境读取设置，隔离测试时在子命令前加 `--input-kind FROZEN`。实际材料与私有环境文件保存在仓库外。数据库映射优先，`--mapping` 指定后备文件。

```sh
python -B -m modules.strategy_hermes.product_verification --env-file "$PRIVATE_ENV" import review.json --mapping "$MAPPING_FALLBACK" --operator "$OPERATOR"
python -B -m modules.strategy_hermes.product_verification --env-file "$PRIVATE_ENV" status "$REQUEST_ID"
python -B -m modules.strategy_hermes.product_verification --env-file "$PRIVATE_ENV" rebase "$REQUEST_ID" --mapping "$MAPPING_FALLBACK" --operator "$OPERATOR" --reason "$REVIEW_REASON"
```

| 导入字段 | 内容 |
| --- | --- |
| `schema_version`, `expected_mapping_version` | `stock-v4-product-verification-v1` 和审阅时的映射版本。 |
| `etf_code`, `index_code`, `scope` | 产品、跟踪指数和经证据确认的 `domestic_passive_sector` 范围。 |
| `trade_unit`, `price_limit_ratio`, `settlement_cycle` | 官方交易单位、精确十进制比例字符串和 `T+1`。 |
| `effective_at`, `reviewed_at`, `reviewed_by`, `reason` | 实际生效和审阅时间（带时区）、审阅者及本次理由。可用 `supersedes` 关联被替换的申请。 |
| `documents` | 每份含官方 HTTPS URL、SHA-256、取得时间、生效时间、材料目录内相对文件路径。最多 4 份，每份 8 MiB，合计 32 MiB。 |
| `claims` | 六个核验字段分别映射到引用数组，每项含 `document`、`locator` 和 `excerpt`。 |

允许的来源域为 `sse.com.cn`、`szse.cn`、`csindex.com.cn`、`cnindex.com.cn` 及其子域。系统在内存中解析受支持的 HTML、PDF 或 DOCX，保留来源、内容摘要和段落或页码。共用交易所规则须与本产品官方材料一起判读。

## 待办与恢复

- 原文缺失或预算耗尽，可从 `WAITING_DOCUMENTS` 等状态查缺口。摘要变化须重新审阅。遇 `VERIFICATION_SCOPE_ALREADY_ASSIGNED` 时查询原任务，只为 `unbound_request_ids` 另行准备。
- 父映射有更新时，对比原产品身份、单位、规则和依据；这些内容一致可安全 rebase，生成有关联的新申请。产品依据变化时重新审阅；历史证据、成交和报告保留。
- 手动 `materials` 在相同范围复用已存任务。受控官方 URL 更新只在原任务仍有预算、目标仍待处理时续补，保留累计耗时和来源升级记录。通知回执按来源版本保存。
- 实现见 [材料选择与准备](../modules/strategy_hermes/product_materials.py)、[验证、导入与发布](../modules/strategy_hermes/product_verification.py)、[维护工具契约](../tools/configure_octop_maintenance.py)。采集时段与配额见 [ETF 资料维护](etf-reference-maintenance.md)。

```sh
python -B -m unittest discover -s tests -p test_product_materials.py -v
python -B -m unittest discover -s tests -p test_product_verification.py -v
python -B -m unittest discover -s tests -p test_etf_maintenance.py -v
```
