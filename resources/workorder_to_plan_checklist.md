# 显式清洗工单到执行计划核对表

运行时先读 `task.md`、`case.json`、数据字典和所有 workorder/rules 文件。工单自然语言不会被伪装成“自动理解”；Agent 必须把明确规则翻译到 `cleaning_plan.json`，或在 `/app/work` 中写可复跑的预处理脚本。

## 1. 先判断表结构

本题更可能是**已发表聚合表转录件**，不是样本级原始实验记录。先识别：

- 单行还是多级表头；
- 是否有标题行、脚注、修订说明、空行、合并单元格；
- 是否宽表，需要把年份/指标/地区等列 melt 成长表；
- 一个工作簿是否有多个 sheet 或多张表；
- 是否存在“指标 + 地区 + 年份 + 单位 + 来源表/批次”等复合维度。

若 `clean_kit.py` 不能直接处理多级表头或宽表变形，允许在 `/app/work/preprocess_<table>.py` 中做**结构转换**，但必须：

1. 不覆盖 `/input` 原始文件；
2. 保留原始 sheet/行号映射或预处理日志；
3. 将转换后的矩形 CSV 放到 `/app/work`；
4. 再对转换表运行 `clean_kit.py`；
5. 在最终说明和 `result.json` 中记录预处理脚本、输入哈希和输出文件。

结构转换不是预制答案，而是对工单要求的可复现执行；不得在脚本中写入平台案例的最终统计结论。

## 2. 工单短语到计划字段

| 工单常见表述 | 执行位置/动作 |
|---|---|
| “按样品编号/地区+年份+指标去重” | `dedupe.keys` 或对应 `tables.<file>.primary_key` |
| “完全重复保留第一条/最后一条/信息最全的一条” | `dedupe.policy = keep_first/keep_last/keep_most_complete` |
| “同编号但数值不同需人工确认” | `same_key_conflict = keep_all_flag`（默认） |
| “以新记录覆盖旧记录”“保留最后一次上报” | 仅在工单明确时设置 `same_key_conflict = keep_last` 或 `keep_first` |
| `-999/-9999/NA/空值为缺失` | `missing_tokens`、字段 `missing_codes`、`numeric_sentinels` |
| “未检出/ND” | `not_detected_tokens`；工具也识别常见括号和后缀变体 |
| “低于检出限/LOD/定量限” | `below_lod_tokens`；状态记为 `below_lod`，不填 LOD/2 |
| 只有 `<0.01`、`≤0.01` 而未说明是 LOD | 状态为 `below_threshold` 并复核，不直接声称其为检出限 |
| “0 是真实测量值” | 不加入缺失词表；工具保留数值 0 |
| “超出范围标记但保留” | `invalid_numeric_action = flag_only`（默认） |
| “无效值置空” | 显式设置 `nullify_and_flag` |
| “超出上下限盖帽” | 显式设置 `cap`，并确认 min/max 完整 |
| “非法分类置空/保留标记” | `invalid_category_action` |
| “单位统一为 mg/L”等 | 字段 `target_unit` 或 `unit_conversions`；`IU/mL` 等不可换算单位会保留原值并要求复核 |
| “日期按日/月/年解析” | `dayfirst: true/false`；未配置且日期有歧义时保留原文并标记 `ambiguous_date` |
| “统计离群删除/盖帽” | 必须有明确工单依据；否则只开启 `outliers.statistical` 标记，不删不改 |

## 3. 复合聚合键模板

若字典没有明确主键，但工单或表头显示每行由多个维度确定，可按实际字段组合配置，例如：

```json
{
  "tables": {
    "aggregate.csv": {
      "primary_key": ["indicator", "region", "year", "unit", "source_table"]
    }
  }
}
```

不要把自增行号、数值列或单个年份误当主键。无法确定主键时，保留全部记录并在 `unresolved` 中说明，不自动按业务主键删除冲突行。

## 4. 最终交付前核对

- 工单要求的每个输出文件名、sheet、字段名和格式是否已落到 `/app/output`；
- 报告数字是否来自 `all_changes.csv`、`all_field_status.csv`、`all_duplicates.csv` 和 `all_lineage.csv`；
- 被置空、盖帽、删除、单位换算和日期改写的记录是否都有规则依据；
- 未检出、低于 LOD、录入缺失、缺失哨兵和真实 0 是否分离；
- `result.json.case_id` 是否来自 `case.json` 或工单；
- `reproduce.sh` 是否携带 `rules/cleaning_plan.resolved.json`；
- 无法执行或规则冲突的部分是否明确标为 unresolved，而不是静默猜测。
