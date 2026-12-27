---
name: research-data-cleaning-kit
description: 科研聚合表/转录表清洗与质量复核 Skill。读取数据字典、显式清洗工单和 CSV/TSV/Excel/JSON 表，处理编码、列名、缺失语义、检出限、数值/日期/单位、物理范围 QC、业务主键重复与主键冲突，输出清洗表、原始 schema 版本、逐格变更日志、字段状态、重复组、血缘、质量报告、可复跑代码和 result.json。适用于“科研数据清洗与处理”类固定案例；不做缺失插补、总体统计推断、假设检验或绘图。
---

# Research Data Cleaning Kit

## 1. 何时使用

当任务要求清洗科研表格、识别缺失/异常/重复/格式/单位问题、生成数据质量报告，或要求保留清洗依据时使用本 Skill。

本 Skill 特别适合题面所述“已发表聚合表转录件 + 存储/编码故障 + 数据字典 + 每指标单位/QC 规则 + 显式清洗工单”的案例。它不是通用 ETL 平台，也不替代统计分析、数据库运维或论文写作。

## 2. 不可违反的口径

1. **先读 `task.md`/工单、数据字典和 `case.json`，再处理数据。** 不能只按列名猜统计含义。
2. **不做均值、中位数、众数、LOD/2、模型插补。** 缺失、未检出、低于检出限、无法解析文本、QC 异常和真实 0 必须分开标记；QC 越界值与非法分类默认保留原值，不与缺失置空混为一谈。
3. **异常值先依据物理范围、字典 QC 规则和工单判定。** 物理越界/非法分类默认保留原值并写 QC 标记；统计离群默认只标记。只有工单明确要求置空、盖帽、删除或按指定 survivor policy 去重时，才改变主值或删行。
4. **重复判定使用工单或字典指定的业务主键。** 大小写、首尾空格、日期格式和单位写法差异可用于规范化匹配；同主键但指标值冲突时默认全部保留并进入人工复核，不静默合并。
5. **单位换算必须有明确来源单位、目标单位和换算因子/量纲依据。** 无法确认单位时保留原值并标记，不编造换算率。
6. **原始输入不覆盖。** 原始文件哈希、变更前后值、源行号、规则 ID、血缘和运行版本写入输出。
7. 若工单规则互相冲突、主键不明、编码损坏或单位未知，输出 `needs_review`/`unresolved`，并在最终说明中讲清限制；不要声称已确定唯一正确答案。

## 3. 运行时目录

平台运行时通常为：

- 输入：`/input/case.json`、`/input/task.md` 及 `/input` 下的数据、字典、工单文件。
- 工作目录：`/app/work`。
- 最终输出：`/app/output`，且 `result.json` 必须位于该目录根部。

如果实际环境变量或路径不同，以平台当次 `task.md`/`case.json` 为准，替换下面命令中的路径。

## 4. 标准操作流程

### 第一步：盘点输入

```bash
python3 scripts/clean_kit.py detect --input /input
```

查看返回的文件、sheet、列名和读取错误。找到：

- 数据表（CSV/TSV/TXT/XLSX/XLS/JSON）；
- 数据字典（文件名常含 dictionary/字典/字段）；
- 显式清洗工单、单位规则、QC 规则；
- `case_id`。

### 第二步：生成并核对清洗计划

可先生成保守计划：

```bash
python3 scripts/clean_kit.py init-plan --input /input --output /app/work/cleaning_plan.json
```

`init-plan` 会从可匹配的数据列和字典预填主键、单位、范围、枚举、缺失码与 LOD；若输出计划已存在，则保留其中人工确认或工单驱动的覆盖值。然后必须阅读 `task.md` 和字典，按工单修改 `/app/work/cleaning_plan.json`。计划字段见 `resources/cleaning_rules.md`，工单短语、复合聚合键和多级表头/宽表预处理见 `resources/workorder_to_plan_checklist.md`。至少确认：

- `dedupe.keys`：真实业务主键，而不是任意行号；
- `dedupe.policy`：完全重复行保留哪一条；
- `dedupe.same_key_conflict`：冲突记录是保留标记还是按明确工单策略处理；
- `numeric_sentinels` 和各字段 `missing_codes`；
- 各指标 `min`/`max`/`allowed`/`target_unit`；
- 日期 `dayfirst`；
- 只有工单明确要求统计离群处理、越界置空、盖帽、删除或冲突覆盖时，才开启对应动作；否则使用 `flag_only`/保留冲突的保守策略。

运行后查看 `rules/plan_coverage.json`：它只做“工单原句—计划字段—覆盖/待确认/需预处理”的审计追踪，不会替代 Agent 按真实工单修改计划。若 `warnings` 中存在 `needs_agent_config`、`output_mapping_required` 或 `preprocess_required`，应先修正计划、配置 `output_copies` 或完成可复跑预处理，再重新运行。

如果时间不足或工单没有提供某项策略，保留保守默认值，并在最终答复中明确“未自动插补/未自动删冲突行”。

### 第三步：执行清洗

```bash
python3 scripts/clean_kit.py run \
  --input /input \
  --output /app/output \
  --work /app/work \
  --plan /app/work/cleaning_plan.json
```

未提供 `--plan` 时，工具会尝试读取输入目录中的 `cleaning_plan.json/yaml`；仍不存在时使用保守规则，并在报告中保留假设提示。

### 第四步：检查输出和未决项

读取：

- `/app/output/result.json`
- `/app/output/quality_report.md`
- `/app/output/quality_report.json`
- `/app/output/changes/all_changes.csv`
- `/app/output/duplicates/all_duplicates.csv`

核对：

- `reconciliation` 全部为 `passed: true`；
- `rows_in = rows_out + duplicate_rows_removed`；
- 每个缺失、明确低于 LOD、普通阈值界限、歧义日期、不可换算单位、置空、越界保留或解析失败的数值都有状态、原因和规则 ID；
- 主键冲突和无法解析项已在最终答复中说明；
- 若工单要求特定输出文件名或字段，将对应 CSV/JSON 复制或改写为工单要求的名称，但不要删除证据文件。

### 第五步：最终答复

用简洁中文说明：处理了几张表、输入/输出行数、主要动作计数、未决人工确认项、输出文件位置和复跑方式。不要把合成示例说成平台正式案例，不要编造基础 Agent 对照分数。

## 5. 输出结构

每次运行生成：

```text
/app/output/
├── result.json                         # 结构化结果、计数、路径、校验、不确定性
├── quality_report.md                   # 人读质量报告
├── quality_report.json                 # 机器读报告
├── cleaned/<table>.csv                 # 使用字典标准列名的清洗表
├── cleaned_original_schema/<table>.csv # 保留原始列名的清洗值版本
├── changes/all_changes.csv             # 逐格/逐行变更与标记
├── status/all_field_status.csv         # 缺失/检出限/无效/离群等状态
├── duplicates/all_duplicates.csv       # 重复组、冲突组和保留/删除动作
├── lineage/all_lineage.csv             # 输出行到源行的血缘
├── rules/cleaning_plan.resolved.json   # 实际生效计划
├── rules/plan_coverage.json            # 工单短语到计划字段的覆盖审计
├── rules/dictionary_snapshot.json      # 解析后的字典
├── raw_snapshot/manifest.json          # 原始文件 SHA256、大小和相对路径
├── raw_snapshot/...                    # 小文件原始副本
├── code/clean_kit.py                   # 当次运行脚本副本
├── reproduce.sh                        # 复跑命令
├── output_manifest.json                # 输出文件用途、大小和 SHA256
├── verification.json                   # verify 子命令生成的独立复核结果
└── run_meta.json                       # 版本、Python、时间、命令、哈希
```

CSV 使用 UTF-8 BOM，便于 Excel 直接打开。`cleaned/` 与 `cleaned_original_schema/` 均不做插补；明确缺失/未检出/低于 LOD、无法解析文本以及工单明确要求置空的值按对应状态处理。普通 `<阈值` 在缺少 LOD 证据时默认保留原文并标记复核；物理越界值和非法分类默认保留在主表中，并在 `status/` 与 `changes/` 中写入 QC 标记；只有显式工单要求置空、盖帽或删除时才改变这些值。

可在输出目录执行独立复核：

```bash
python3 scripts/clean_kit.py verify --output /app/output
```

它会从最终 CSV 重新汇总行数、事件数、状态数、删除血缘、`record_key` 和 manifest 哈希，并写出 `verification.json`。若工单要求额外文件名，可在计划中配置 `output_copies`，把证据文件复制为指定名称；不要删除标准审计目录。

## 6. 自测

在 Skill 根目录执行：

```bash
bash scripts/self_check.sh
```

自测使用临时合成数据，覆盖 GB/UTF-16 编码、`-999` 哨兵、未检出/`ND`/括号说明/`LOD=`/`<数值` 等变体、低于检出限、物理越界保留标记、坏日期、单位换算与字典目标单位回退、正数 `9999` 不误判、复合主键完整记录、空 CSV 固定表头、规范化重复、“完全重复+同键冲突”混合组、同主键冲突、`reproduce.sh --plan` 复跑、报告计数和重复运行幂等性。它不访问网络，也不使用平台隐藏案例。

## 7. 适用边界

- 支持常见表格和字典结构；复杂多表 JOIN、SQLite、parquet、扫描 PDF/OCR 不是本版本核心能力。
- 不提供统计检验、回归建模、绘图或论文排版；这些应使用对应 Skill。
- 无法从损坏字节恢复原始中文时，会明确报告编码损坏，而不是猜测后声称无损。
- 统计 IQR/MAD 只用于标记，不替代领域 QC 规则。
