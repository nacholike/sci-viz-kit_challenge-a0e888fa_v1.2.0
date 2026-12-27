# 本机自测记录

> 以下是作者在开发机上使用**合成数据**完成的可复跑自测，不是平台三个固定案例成绩，也不是基础 Agent 对照实验。

## 环境

- Python 3.12.11
- pandas 2.2.3、numpy 1.26.4、openpyxl 3.1.5、xlrd 2.0.2、chardet 7.8.0、PyYAML 6.0.3
- 执行时间：2026-12-26
- 网络请求：自测过程不需要网络

## 一键自测

```bash
bash scripts/self_check.sh
```

v1.2.0 自测结果：

```text
PASS: clean_kit v1.2.0 checks (typed init plan, CLI e2e, verify, threshold preservation, event keys, coverage/manifest)
```

v1.1 曾记录的一次开发机墙钟时间约 **3.30 秒**；后续版本持续增加断言，未重新做稳定计时基准，因此不沿用为 v1.2.0 性能结论。

## 覆盖断言

合成输入 `examples/tiny_dirty_aggregate.csv` 共 12 行，覆盖：

- GB18030 中文编码读取；
- 列名到数据字典标准名映射；
- `-999` 缺失哨兵；
- “未检出”和“低于检出限”的删失语义；
- 物理范围外数值默认保留并标记，不做插补；显式置空策略另测；
- “低于检出限（带单位说明）”`LOD=0.01`、`未检出 ND` 等转录变体；无 LOD 元数据的 `<0.01` 单独标记为 `below_threshold`，默认保留原文并要求复核，显式配置后才置空；
- 歧义日期在 `dayfirst=null` 时保留原文并标记 `ambiguous_date`，显式 `dayfirst=true/false` 时按配置标准化；
- 数据字典 `unit` 作为默认目标单位；`IU/mL` 与 `mg/L` 等不可换算单位保留原文并进入复核；
- `init-plan` 从字典预填主键、单位、数值范围、枚举、缺失码和 LOD，同时保留已有人工/工单覆盖；生成计划可直接 `run`，并有 CLI 端到端测试；
- `plan_coverage.json`、`output_manifest.json` 和 `verify` 独立复核命令；
- 逐格变更事件在晚出现复合键列场景下也回填 `record_key`；
- 正数 `9999` 不被默认当作缺失哨兵；
- 复合主键中键列出现在异常指标列之后时，状态记录和删除血缘均包含完整 `record_key`；
- UTF-16 BOM 输入识别，以及无事件时 CSV 仍保留固定表头；
- 同一主键组内“规范化完全重复行 + 指标冲突行”混合场景；
- `reproduce.sh` 固定 `rules/cleaning_plan.resolved.json` 复跑；
- 无法解析的日期；
- 内嵌单位与 `g/L -> mg/L` 换算；
- 首尾空格、大小写和日期格式差异造成的规范化重复；
- 同一业务主键但指标冲突时保留两行并标记；
- `rows_in = rows_out + removed` 与血缘计数一致；
- 变更日志条数等于 `cell_events`；
- 原始文件快照和 SHA256；
- 连续两次运行生成的清洗 CSV 哈希一致。

## 未完成的对照

本版本没有在相同平台案例、相同模型预算、相同评分器下运行“基础 Agent vs 加载本 Skill 的 Agent”对照，因此：

- 不声称使用增益已经达到某个分数；
- 不编造耗时减少比例或人工改表行数；
- 平台使用增益分仍需以官方固定案例和对照运行为准。

后续若获得允许公开的运行记录，可把案例数、输入规模、端到端耗时、返工次数和报告一致性检查补充到本文件。
