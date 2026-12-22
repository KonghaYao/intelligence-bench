# intelligence-bench 候选题索引

本目录保存 intelligence-bench 的 501 条候选题，按层级拆分为 `l1.jsonl` 至 `l8.jsonl` 八个 JSONL 文件，并由 `manifest.json` 记录数量、能力分布、来源统计与文件 SHA-256。候选题集用于后续的形式化核验与 Harbor 任务转换，**不是正式评测包，也未经过模型实测**。

## 一、文件

| 文件 | 层级 | 条数 |
|---|---|---:|
| `candidates/l1.jsonl` | L1 信息理解 | 100 |
| `candidates/l2.jsonl` | L2 规则执行 | 100 |
| `candidates/l3.jsonl` | L3 编程实现 | 100 |
| `candidates/l4.jsonl` | L4 算法编程 | 100 |
| `candidates/l5.jsonl` | L5 编程项目 | 50 |
| `candidates/l6.jsonl` | L6 长期编程项目 | 30 |
| `candidates/l7.jsonl` | L7 自主运行的软件项目 | 20 |
| `candidates/l8.jsonl` | L8 原创研究 | 1 |
| `candidates/manifest.json` | 候选索引清单 | — |

每个 JSONL 文件每行一个 JSON 对象，按 `id` 数值升序排列（如 `L1-001`..`L1-100`）。

## 二、题目 Schema

每条候选对象包含以下必需字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | string | 形如 `L1-001`，层级前缀与所属层一致，全局唯一 |
| `level` | string | `L1`–`L8` |
| `capabilities` | string[] | L1–L7 恰好 1 项且属于该层能力；L8 必须为 `["L8.1","L8.2","L8.3"]` |
| `task_form` | string | 按层级固定，见下表 |
| `domain` | string | 领域标签 |
| `title` | string | 题目标题，规范化后不可重复 |
| `prompt` | string | 题干，规范化后不可重复 |
| `answer_format` | string | L1/L2：`exact`/`choice`/`integer`/`boolean`/`json`/`sequence`；L3/L4：`code`；L5–L7：`project`；L8：`research` |
| `answer` | 视格式而定 | 参考答案；代码/项目/研究题为字符串 |
| `acceptance` | string | 验收条件描述 |
| `scoring` | string | 0/1 等权评分说明 |
| `source` | object | 来源信息，见“来源策略” |
| `status` | string | 固定为 `candidate` |

`task_form` 固定映射：L1 信息理解、L2 规则执行、L3 编程实现、L4 算法编程、L5 编程项目、L6 长期编程项目、L7 自主运行的软件项目、L8 原创研究。

## 三、L1–L8 配额与能力分布

| 层级 | 题量 | 能力项 | 能力分布 |
|---|---:|---|---|
| L1 | 100 | L1.1 信息识别 / L1.2 语义理解 / L1.3 结构理解 | 34 / 33 / 33 |
| L2 | 100 | L2.1 简单规则执行 / L2.2 组合规则执行 / L2.3 条件判断与工具调用 | 34 / 33 / 33 |
| L3 | 100 | L3.1 基础代码生成 / L3.2 局部工程实现 | 50 / 50 |
| L4 | 100 | L4.1 问题抽象 / L4.2 算法设计 / L4.3 算法泛化 | 34 / 33 / 33 |
| L5 | 50 | L5.1–L5.5 | 每项 10 |
| L6 | 30 | L6.1–L6.5 | 每项 6 |
| L7 | 20 | L7.1–L7.5 | 每项 4 |
| L8 | 1 | L8.1 方法突破 / L8.2 知识突破 / L8.3 前沿突破 | 每条 1（同题覆盖三项） |

合计 501 条，覆盖 29 项在评能力（L1–L7 共 26 项，L8 共 3 项）；L9 保持预留，不包含候选题。

## 四、来源策略

`source` 对象必须包含 `type`，取值为 `original` 或 `upstream`：

- `original`：自编题，基于通用任务形式自行编写题干、答案与验收条件；当前 501 条全部为 `original`，可在扩展字段 `basis` 中说明参考理念。
- `upstream`：来自已核实的外部来源，必须同时提供 `name`、`url`、`item_id`、`license`，且 `url` 以 `http://` 或 `https://` 开头。当前候选题中没有 `upstream` 条目。

## 五、候选与正式题目的区别

候选题索引只保证结构、配额、能力分布与来源标注符合规范，**不等同于正式题目或正式 Harbor 任务包**：

- 当前目录没有 `task.toml`、`instruction.md`、`tests/`、`solution/` 等 Harbor 任务结构，需后续逐题转换。
- 候选参考答案与验收条件仅作文本记录，尚未经过形式化验证（例如独立求解器对照、隐藏测试集、可执行验收脚本），也可能存在歧义或不可复现之处。
- 尚未进行模型实测与区分度分析；在完成逐题核验与实测前，不得把候选题直接当作正式评测结果使用。

## 六、校验

在仓库根目录运行（仅依赖 Python 3.10+ 标准库，无需联网）：

```bash
python3 -B scripts/validate_candidates.py
python3 -B scripts/validate_registry.py
python3 -B -m unittest discover -s tests -v
```

`scripts/validate_candidates.py` 会校验 8 个 JSONL 文件、每行 JSON 对象、总数与分层数量、能力分布、字段完整性、枚举与来源结构、`id` 唯一与格式、规范化后的标题/题干去重，以及 `manifest.json` 的统计与 SHA-256 一致性。校验通过时打印 `OK: ...`；否则打印 `INVALID: ...` 并返回非零退出码。

## 七、索引清单

`candidates/manifest.json` 包含 `schema_version`、`benchmark`、`candidate_index_version`、`status`、`total`、`levels`（每层 `count`、`file`、`sha256`、`capability_counts`）、`source_counts`、`files_sha256`、`generated_on` 与 `notes`。修改任何 `candidates/l*.jsonl` 后必须同步更新清单中的计数与 SHA-256，并重新运行校验。

## 八、整理记录

合并 32 个候选分片时仅做一处最小修复：`L3-041` 原标题与 `L3-024` 重复（均为“十六进制颜色转 RGB”），已将 `L3-041` 标题改为“十六进制颜色转 RGB（严格格式校验）”，题干、答案与验收条件均保持原样；其余题目对象未改动字段。
