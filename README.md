# research-data-cleaning-kit

面向科研聚合表/转录表的可审计清洗 Skill。它保留原始值、规则、行号、哈希、血缘和复跑脚本，不做缺失插补，不静默处理主键冲突。

## 快速开始

```bash
python3 scripts/clean_kit.py detect --input /input
python3 scripts/clean_kit.py init-plan --input /input --output /app/work/cleaning_plan.json
# 阅读 task.md 与数据字典，按工单修改 cleaning_plan.json
python3 scripts/clean_kit.py run --input /input --output /app/output --work /app/work \
  --plan /app/work/cleaning_plan.json
python3 scripts/clean_kit.py verify --output /app/output
```

本地自测：

```bash
bash scripts/self_check.sh
```

合成示例位于 `examples/`，示例输出摘要见 `examples/example_result_excerpt.json`。完整字段和 Agent 操作流程见 `SKILL.md`。

## 输出要点

- `cleaned/`：标准列名清洗表；
- `cleaned_original_schema/`：原始列名清洗值；
- `changes/all_changes.csv`：逐格变更与 QC 事件；
- `status/all_field_status.csv`：缺失、检出限、越界、坏日期等状态；
- `duplicates/`、`lineage/`：重复组与源行血缘；
- `quality_report.md/json`：与事件日志一致的质量报告；
- `rules/plan_coverage.json`：工单短语到计划字段的覆盖/待确认项；
- `output_manifest.json`：输出文件 SHA256 清单；`verification.json`：独立复核结果；
- `result.json`：平台结构化结果入口；
- `raw_snapshot/`、`code/`、`reproduce.sh`、`run_meta.json`：复现证据。

## 边界

不提供均值/中位数/LOD/2 插补；统计离群默认只标记；未知单位、不明主键和冲突记录进入人工复核。不覆盖统计检验、绘图、数据库运维或论文写作。
