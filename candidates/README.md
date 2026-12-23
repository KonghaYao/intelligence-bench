# intelligence-bench 候选题索引

本目录保存 intelligence-bench 的 501 条候选题，按层级拆分为 `l1.jsonl` 至 `l8.jsonl` 八个 JSONL 文件，并由 `manifest.json` 记录数量、能力分布、来源统计与文件 SHA-256。候选题集用于形式化核验与 Harbor 任务转换的源记录：其中 **L5–L8 共 101 题已转换为 `tasks/l5`–`tasks/l8` 下的正式 Harbor 任务包**（见 `tasks/README.md` 与 `registry.json` 的 `formal_tasks`），本目录 JSONL 保持候选源内容不变；L1–L4 仍停留在候选阶段。候选目录本身不是正式评测包，候选阶段仅做过本地难度校准试跑，未形成正式评测结果。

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

- `original`：自编题，基于通用任务形式自行编写题干、答案与验收条件；当前 L1、L2、L5–L8 共 301 条为 `original`，可在扩展字段 `basis` 中说明参考理念。
- `upstream`：来自已核实的外部来源，必须同时提供 `name`、`url`、`item_id`、`license`，且 `url` 以 `http://` 或 `https://` 开头。当前 L3、L4 共 200 条为 `upstream`：
  - L3：50 条 L3.1 来自 HumanEval+（`evalplus/humanevalplus`，item_id 形如 `HumanEval/0`，选取官方测试可解析且参考解较长的 50 题）；50 条 L3.2 来自 BigCodeBench v0.1.4 的纯标准库题子集（`bigcode/bigcodebench`，item_id 形如 `BigCodeBench/1`，从候选中选取两参考模型校准均通过、且参考解较长的 50 题，使难度与 L3.1 对齐）。
  - L4：100 条来自 TACO test split（`BAAI/TACO`，item_id 形如 `TACO/test/0000`），均为参考解已通过官方测试的题目，并已排除依赖图片、参考解超时及存在构造/多解歧义的题目；难度覆盖 MEDIUM 28、MEDIUM_HARD 24、HARD 24、VERY_HARD 24，来源覆盖 Codeforces 60、CodeChef 34、HackerRank 6，能力分布为 L4.1=34、L4.2=33、L4.3=33。选题按两参考模型校准结果平衡三个能力子集的难度。
  - 上游记录的 `source` 还附带 `version`（数据集 commit/版本）；TACO 题目另附 `problem_url`、`problem_source`、`difficulty`。上述上游数据集许可证均为 Apache-2.0。题干保留上游原始英文表述并加中文作答说明；L3/L4 参考实现已分别用上游官方测试集复核通过（HumanEval+ 官方测试辅助函数依赖 numpy，其余测试仅需 Python 标准库）。

## 五、候选与正式题目的区别

候选题索引只保证结构、配额、能力分布与来源标注符合规范，**不等同于正式题目或正式 Harbor 任务包**：

- **L5–L8（101 题）**：已另行转换为 `tasks/l5`–`tasks/l8` 下的正式 Harbor 任务包，每包含 `instruction.md`、`task.toml`、可复现环境与 fixture/baseline、参考实现（L8-001 为原创研究题，无参考突破解）及隐藏验收测试；已通过 `scripts/validate_tasks.py` 静态校验与 `scripts/verify_formal_tasks.py` 本地无 Docker 参考验收。正式任务状态以 `registry.json` 的 `formal_tasks` 与 `tasks/l*/manifest.json` 为准；尚未执行真实 Docker/Harbor 原生运行或正式模型评测，L8-001 最终成绩仍需两名独立专家评审。
- **L1–L4（400 题）**：仍为候选阶段，本目录没有对应的 `task.toml`、`instruction.md`、`tests/`、`solution/` Harbor 任务结构，需后续逐题转换；L3/L4 参考实现已分别对照 HumanEval+、BigCodeBench 与 TACO 官方测试集复核通过，但隐藏测试与验收脚本尚未转换为仓库内可执行的 Harbor 测试，仍可能存在表述歧义或环境差异。
- 当前 L3/L4 选题仅使用本地候选试跑做过难度校准，尚未进行正式模型评测与完整区分度分析；在完成逐题核验与正式实测前，不得把候选题直接当作正式评测结果使用。

## 六、校验

在仓库根目录运行（仅依赖 Python 3.10+ 标准库，无需联网）：

```bash
python3 -B scripts/validate_candidates.py
python3 -B scripts/validate_registry.py
python3 -B scripts/validate_tasks.py
python3 -B -m unittest discover -s tests -v
```

`scripts/validate_candidates.py` 会校验 8 个 JSONL 文件、每行 JSON 对象、总数与分层数量、能力分布、字段完整性、枚举与来源结构、`id` 唯一与格式、规范化后的标题/题干去重，以及 `manifest.json` 的统计与 SHA-256 一致性。校验通过时打印 `OK: ...`；否则打印 `INVALID: ...` 并返回非零退出码。

## 七、索引清单

`candidates/manifest.json` 包含 `schema_version`、`benchmark`、`candidate_index_version`、`status`、`total`、`levels`（每层 `count`、`file`、`sha256`、`capability_counts`）、`source_counts`、`files_sha256`、`generated_on` 与 `notes`。修改任何 `candidates/l*.jsonl` 后必须同步更新清单中的计数与 SHA-256，并重新运行校验。

## 八、整理记录

- 合并 32 个候选分片时仅做一处最小修复：`L3-041` 原标题与 `L3-024` 重复（均为“十六进制颜色转 RGB”），已将 `L3-041` 标题改为“十六进制颜色转 RGB（严格格式校验）”；该条旧 L3 自编题已在 2026-12-22 的上游替换中整体移除。
- 2026-12-22：完成 100 条 L2 候选题的逐条独立复算与审计，修复 `L2-027`、`L2-065`、`L2-079`、`L2-088`、`L2-096`、`L2-005`、`L2-015`（详见 `manifest.json` 的 `notes`）。
- 2026-12-22：将 L3、L4 共 200 条候选题全部替换为上游 benchmark 题目。L3 由 HumanEval+ 较难子集 50 条（L3.1）与 BigCodeBench v0.1.4 纯标准库子集 50 条（L3.2）组成；L4 由 TACO test split 中已通过参考解验证的题目 100 条组成（L4.1/L4.2/L4.3 = 34/33/33）。200 条参考答案均以对应上游官方测试集复核通过；HumanEval+ 官方测试辅助函数使用 numpy，其余测试仅需标准库。
- 2026-12-22：针对试跑暴露的子集难度不均衡重新校准 L3/L4 选题。L3 保留 L3.1 50 题不变，L3.2 改为两参考模型均通过的 BigCodeBench 50 题（同难度下优先较长参考解），使 L3.1/L3.2 通过率差由 38–46 个百分点降至 0–2 个百分点。L4 从 TACO 合格池重选 100 题，保持能力配额 34/33/33 与来源 60/34/6，难度覆盖 MEDIUM/MEDIUM_HARD/HARD/VERY_HARD，并按两参考模型校准结果将三个能力子集通过率控制在 Qwen 41.2%/42.4%/42.4%、DeepSeek 61.8%/60.6%/60.6%（能力间极差约 1 个百分点）；200 条参考答案重新以官方测试复核通过 200/200。
