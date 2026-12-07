# 研判技能维护流程

「板块轮动与ETF穿透」专家的研判规则就是 OCTOP 技能列表中的 `a-share-hotspot-scout`。在 OCTOP 修改并保存后，下一次研判调用模型时即按新内容执行，无需发布。本文说明修改前后要做什么，以及哪些改动不能只在 OCTOP 完成。机制见 [OCTOP 原生研判](octop-native-automation.md#配置与验收)。

## 规则从哪里来

| 位置 | 作用 |
| --- | --- |
| OCTOP「编辑专家 → 技能列表 → a-share-hotspot-scout」 | **唯一需要修改的地方。** 保存即写入工作区 `/opt/1panel/apps/octop/octop/data/.octop/stock-native-workspace/.octop/skills/a-share-hotspot-scout/SKILL.md`。 |
| 专家系统提示 | 只有标记 `<<STOCK_NATIVE_RESEARCH_SKILL>>`。[守卫](../deploy/octop_native_guard.py)在每次研判调用模型前读取上面的文件替换标记。界面不提供编辑，也不需要编辑。 |
| `.octop/stock-native-skill.last-good.md` | 上一份通过检查的技能，由守卫自动更新。当前技能不可用时改用它。 |
| 仓库 [`skills/a-share-hotspot-scout/SKILL.md`](../skills/a-share-hotspot-scout/SKILL.md) | 初始安装与历史存档，不直接参与研判。修改后需同步回这里（见“同步”）。 |
| OCTOP 技能包中的同名技能 | 不参与研判。不要用它替换技能列表中的这份。 |

## 哪些改动可以只在 OCTOP 做

| 可以直接改 | 需要同时改后端代码并发布 |
| --- | --- |
| 状态判定规则（新增、维持、加强、减弱、退潮等的条件与措辞） | 新增、删除或改名提交字段 |
| 选择 ETF、给顺位的判断标准 | `phase` 取值、`buy_priority` 格式、`etf_choices` 上限等格式约束 |
| 研究理由的写法、反证要求、示例 | `fact_refs`、`evidence_refs`、`research` 字段的结构与字数限制 |
| 风险提示与流程说明文字 | 依赖新输入字段的规则（研判包里没有的数据） |

后端按固定契约校验提交（[研判到买卖链路](hermes-研判到买卖链路.md)）。右栏的改动只改技能会导致提交被打回或该板块转为待复核，须先让开发同步修改校验并发布，再改技能。

## 修改步骤

1. **选时间。** 交易日 15:00 收盘后或非交易日修改。盘中修改会作用于正在进行或下一次的模型调用。
2. **留底。** 先把技能列表中的当前全文复制保存一份，便于对照和手工恢复。
3. **修改并保存。** 保持以下条件，否则守卫不会采用新内容：
   - UTF-8 文本，2,000～64,000 字节；
   - 包含 `stock_hermes_submit`、`etf_choices`、`evidence_refs`；
   - 不包含 `<<STOCK_NATIVE_RESEARCH_SKILL>>`；
   - 不加 `---` 开头的 YAML 文件头（会让技能被当作普通技能列出）。
4. **立即核查文件。** 在执行服务器运行：

   ```bash
   python3 /opt/stock-v4-source/tools/check_octop_research_skill.py
   ```

   输出 `SKILL.md: sha256=… 检查=通过`，并记下这个 sha256。“与上次可用版本不同”是正常的，下一轮研判通过检查后会自动更新。退出码非 0 表示检查未通过，按提示修正后再保存。

## 下一轮研判后核查

在下一轮（通常为次日 09:35）结束后检查以下各项：

1. **用的是不是新版本。** 再运行一次检查脚本，最近的守卫记录应为 `STOCK_NATIVE_SKILL slot=09:35 sha256=<第 4 步记下的值> … source=workspace`。日志时间为 UTC，北京时间加 8 小时。
2. **轮次是否发布。** QQ 收到本轮研判简报，或在执行服务器查询：

   ```bash
   docker exec -i -w /app stock-v4-worker python - <<'PY'
   import os, psycopg
   url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
   with psycopg.connect(url) as c:
       for row in c.execute("""SELECT slot, state, error_code, failure_stage, report_id
                               FROM stock_v4_stage2.native_round_jobs
                               WHERE trade_date = current_date ORDER BY created_at"""):
           print(row)
   PY
   ```

   每轮应为 `PUBLISHED`。`FAILED` 时看 `error_code` 和 `failure_stage`。
3. **提交是否被打回。** 运行 `grep -E "turn failure kind=tool.*stock_hermes_submit" /opt/1panel/apps/octop/octop/data/.octop/logs/octop.log | tail`。新增的打回记录通常说明技能里的字段写法与后端契约不一致。
4. **结论是否符合预期。** 在工作台或 QQ 简报中核对改动涉及的板块状态、ETF 选择和顺位，例如改了退潮条件，就看对应方向是否按新规则判定。

## 异常与处理

| 现象 | 含义 | 处理 |
| --- | --- | --- |
| 守卫记录为 `source=last_good:<原因>`，并有 `STOCK_NATIVE_SKILL_FALLBACK` | 新技能未通过检查，本轮用了上一份可用版本 | 按原因修正：`SIZE` 大小、`CONTENT` 缺关键词或含标记、`ENCODING` 编码、`MISSING` 文件不存在 |
| 轮次失败，错误含 `STOCK_NATIVE_SKILL_UNAVAILABLE` | 当前技能和上次可用版本都不可用 | 立即在技能列表中恢复留底的全文；必要时用仓库存档恢复 |
| `STOCK_NATIVE_SKILL_NOT_INJECTED` | 系统提示结构异常，规则未能注入 | 通知开发，检查专家系统提示是否仍为标记 |
| 守卫记录的 sha256 与修改后不同 | 保存没有写入技能列表中的这份，或改到了技能包 | 回到技能列表中的 `a-share-hotspot-scout` 重新保存，再运行检查脚本 |
| 提交被打回、板块转待复核增多 | 改动触及提交契约 | 恢复原规则，按“需要同时改后端代码”处理 |

**回退：** 在技能列表中粘贴第 2 步留底的全文并保存，再运行检查脚本确认。最初迁移前的完整系统提示备份在 `.octop/system-prompt.before-marker.md`。

## 同步

每次修改稳定后（至少完成一轮核查）通知开发同步，避免存档与线上不一致：

1. 从工作区复制 `SKILL.md` 正文，替换仓库技能文件中 YAML 文件头之后的部分，文件头保持不变；修改标题中的版本与日期（如 r1.3）。
2. 在[变更记录](strategy-architecture-changelog.md)追加条目：日期、改动的规则、原因、生效轮次与 sha256、核查结果。
3. 规则含义变化影响现行策略说明时，同步更新[现行策略](strategy-and-architecture.md)或[研判到买卖链路](hermes-研判到买卖链路.md)中的对应段落。
4. 提交并推送 GitHub。只改技能文件时无需发布应用。

**注意：** `tools/configure_octop_native.py --apply` 和 `tools/octop_native_local.py` 会把仓库技能写入工作区，覆盖 OCTOP 中的修改。运行这两个工具前必须先完成上面的同步。
