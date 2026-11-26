# 大板块产业归属登记

成员数达到 300 的板块，新开仓要求生效的产业归属或显式板块—指数关联。两者均缺时，配对状态为 `BROAD_SECTOR_UNATTRIBUTED`。已登记的产品仍须通过暴露、成交额和产品规则等条件。见 [ETF 候选池与板块代表性](etf-v3.2.md)。

## 审阅与登记

逐行审核板块与指数。以官方编制方案确认境内行业或主题、板块的产业链覆盖及适用范围，保留实际读过的原文地址和 SHA-256。名称相似、地域或状态标签、单一环节和宽基指数不能单独作为产业归属依据。高股息精选为 2026-11-20 用户单独确认的策略主题。当前行数和具体配对从所选环境的已发布映射读取。

登记文件含 `version` 和 1 至 256 个 `rows`。每行记录下列字段：

| 字段 | 要求 |
| --- | --- |
| `sector_id`、`index_code` | 已保存的板块及目录中的指数代码，配对唯一。 |
| `family_id`、`canonical_branch_id` | 产业与分支标识，用于同源配对聚合。 |
| `available_at`、`evidence_refs` | 带时区的可用时间及非空证据引用，可用时间须在发布时刻或之前。 |

每次提供完整归属清单，沿用行保留原时间与依据。内容改变时使用新版本。回退也使用新的版本号重新发布之前的内容，保留中间映射。

## 检查与发布

在隔离环境先运行 `--dry-run`，核对映射父版本及预期行数。审核完成后，在对应环境执行同一命令并去掉 `--dry-run`。生产镜像中没有 `tools/`，可用 [容器脚本生成工具](../tools/etf_taxonomy_container_script.py) 准备同版脚本，按 [手动发布流程](../deploy/README.md) 选择操作窗口。

```sh
python -B -m tools.publish_etf_taxonomy --environment-file "$PRIVATE_ENV" \
  --mapping-file "$MAPPING_FILE" --taxonomy-file "$REVIEWED_TAXONOMY" --dry-run
```

相同版本与内容返回 `CURRENT`。试运行通过返回 `DRY_OK` 及父版本、拟发布版本和行数；实际发布成功返回 `PUBLISHED`。最新两版可按运行命名空间查询：

```sql
SELECT version, available_at, body->'etf_taxonomy'->>'version' AS taxonomy_version,
       jsonb_array_length(body->'etf_taxonomy'->'rows') AS pair_count
FROM stock_v4_stage2.maintained_mappings
WHERE ns = '<运行命名空间>'
ORDER BY available_at DESC, version DESC LIMIT 2;
```

下一轮准备时冻结相应的 `taxonomy_version`。权重和产品核验沿用 [ETF 资料维护](etf-reference-maintenance.md)，发布校验入口见 [publish_etf_taxonomy.py](../tools/publish_etf_taxonomy.py)。
