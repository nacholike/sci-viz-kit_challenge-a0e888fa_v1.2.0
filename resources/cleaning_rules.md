# 清洗规则与计划字段

`cleaning_plan.json` 是 Agent 阅读显式工单和数据字典后确认的执行计划。未提供的字段使用保守默认值；计划中不得写入账号、Token 或个人路径。

## 顶层字段

```json
{
  "case_id": "平台案例 ID",
  "rename_columns": true,
  "normalize_text": true,
  "numeric_sentinels": {"-999": "missing", "-9999": "missing"},
  "missing_tokens": ["", "NA", "N/A", "null", "缺失"],
  "not_detected_tokens": ["ND", "未检出", "未检测到"],
  "below_lod_tokens": ["<LOD", "低于检出限"],
  "invalid_numeric_action": "flag_only",
  "invalid_category_action": "flag_only",
  "dayfirst": null,
  "unit_conversions": [],
  "dedupe": {},
  "outliers": {},
  "tables": {}
}
```

## 缺失语义

- `missing`：录入缺失、空值、配置的缺失哨兵；清洗值为空，状态为 `missing` 或 `missing_sentinel`。
- `not_detected`：仪器/实验未检出；状态为 `not_detected`，不写成 0。
- `below_lod`：字典 LOD/LOQ、工单检出限词或上下文中明确指向检出/定量限的删失值；不自动填 LOD/2。
- `below_threshold`：`<0.01`、`≤0.01`、`低于 0.01` 等只有比较阈值、但没有 LOD/LOQ 证据的界限值；默认保留原文并标记 `needs_review`，由 Agent 按工单确认该阈值是否就是检出限。只有显式设置 `threshold_bound_action=nullify_and_flag` 时才清空主值。
- 真实 `0` 保持为 0，不进入缺失状态。
- 本版本没有插补动作；任何均值、中位数、回归或 LOD/2 填充都需要工单明确要求并由 Agent 另行实现，不能默认开启。

## 数值、单位和日期

- 数值解析会移除千分位逗号和数值内部空白；原始字符串保存在变更日志。
- `unit_conversions` 可写显式规则：

```json
{
  "column": "conc_mgL",
  "from": "g/L",
  "to": "mg/L",
  "factor": 1000,
  "rule_id": "UNIT-WORKORDER-01"
}
```

- 对常见质量浓度单位（如 mg/L、μg/mL、g/L、ng/mL），工具也可按质量/体积量纲换算；目标单位优先级为字段 `target_unit`、表级 `target_units`、全局 `units.default_targets`、数据字典 `unit`。
- `IU/mL` 与 `mg/L` 等量纲或换算因子不可确认的单位不做裸数字剥离：主表保留原始文本，状态为 `unknown_unit`，动作 `unit_conversion_skipped`，并进入复核项。
- 默认数字哨兵仅包含常见负值编码（如 `-999`、`-9999`、`-99999`）；`9999`、`99999` 等正数可能是真实聚合值，只有字典或工单显式配置后才按缺失哨兵处理。
- 日期输出 ISO 格式；`dayfirst` 为 `true`/`false` 时按工单指定。`null` 且 `03/04/2026` 这类日/月位置均可能成立时，不静默选择美式顺序，主表保留原文并标记 `ambiguous_date`。

## QC 范围和分类

数据字典中的最小值、最大值、允许分类和检出限会自动解析。字段级覆盖可写在：

```json
{
  "tables": {
    "source.csv": {
      "primary_key": ["sample_id", "timepoint"],
      "fields": {
        "conc_mgL": {
          "min": 0,
          "max": 100,
          "target_unit": "mg/L",
          "allowed": [],
          "missing_codes": ["-999"]
        }
      }
    }
  }
}
```

`invalid_numeric_action` 支持：

- `flag_only`（默认）：主清洗表保留原始数值，同时在状态/变更日志中标记越界；
- `nullify_and_flag`：仅当显式工单要求置空时，将不可信数值从主数值列置空，原始值和原因保留；
- `cap`：仅当计划明确配置且工单要求盖帽时，按 min/max 盖帽并记录。

非法分类的 `invalid_category_action` 默认同样为 `flag_only`；只有显式配置 `nullify_and_flag` 时才置空。无法解析为数值的文本没有可信数值可保留，仍会在主数值列置空，并在原始值、状态和变更日志中完整保留。

统计离群默认关闭。开启后也只产生 `statistical_outlier_flag`，不删除、不盖帽、不插补。

## 重复记录

```json
{
  "dedupe": {
    "enabled": true,
    "keys": ["sample_id", "timepoint"],
    "exact_rows": true,
    "policy": "keep_first",
    "same_key_conflict": "keep_all_flag"
  }
}
```

- 匹配键会做 NFKC、空白、大小写和常见标点规范化，但变更日志保留原值。
- 同一主键组内会先按规范化整行签名折叠完全重复子组；即使组内还存在不同指标的冲突行，完全重复副本仍会按 `policy` 删除。
- 折叠重复后若仍有多个不同指标版本，默认 `keep_all_flag`；只有工单明确规定 `keep_first`/`keep_last` 等更新口径时才自动移除冲突代表行。
- 输出血缘 `lineage` 记录每个输出行对应的源数据行；被删除行也有记录。

## 报告一致性

`quality_report.json` 的动作和状态计数来自 `changes/all_changes.csv` 与 `status/all_field_status.csv`。内置校验包括：

- 输入行数 = 输出行数 + 去重移除数；
- 移除数与血缘删除记录一致；
- 不存在未声明的插补动作；
- 每张表都有变更日志。

若校验失败、存在读取错误或没有识别到数据表，`result.json.status` 为 `partial`，并在 `unresolved`/`processing_warnings` 中说明。只要 `result.json` 和报告已成功写出，CLI 正常返回 0；只有程序崩溃、输出无法写入等运行级错误才使用非零退出码。
