# 最小调用示例

以下为合成示例，不代表平台正式案例或隐藏答案。

```bash
# 1. 盘点 /input 中的表、字典和工单
python3 scripts/clean_kit.py detect --input /input

# 2. 生成计划草稿
python3 scripts/clean_kit.py init-plan \
  --input /input \
  --output /app/work/cleaning_plan.json \
  --case-id example-case

# 3. Agent 阅读 task.md、数据字典和 resources/cleaning_rules.md，
#    确认主键、缺失码、单位、QC 范围和重复冲突策略后执行
python3 scripts/clean_kit.py run \
  --input /input \
  --output /app/output \
  --work /app/work \
  --plan /app/work/cleaning_plan.json
```

本地合成样例可将 `examples/` 中的 `tiny_dirty_aggregate.csv`、`tiny_dictionary.csv`、`tiny_workorder.md` 和 `tiny_cleaning_plan.json` 复制到临时输入目录，并把 `tiny_workorder.md` 命名为 `task.md` 后运行。

示例结果摘要见 `example_result_excerpt.json`：12 行输入、11 行输出、1 条规范化重复移除，并分别记录缺失哨兵、未检出、低于检出限、越界、坏日期、单位换算和主键冲突。
