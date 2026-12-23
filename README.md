# intelligence-bench

以 Coding 为统一智能表现载体的分层智能评测集。

> **当前状态：501 条候选题目已生成；其中 L5–L8 共 101 道已转换为正式 Harbor 任务包（`registry.json` 状态 `formal_l5_l8_ready`，`formal_packages_ready`）。**
> 本仓库包含 L1–L9 智能层级定义、L1–L8 数据集配额、注册表、校验脚本、`candidates/` 下的 501 条候选题索引（`l1.jsonl`–`l8.jsonl`、`manifest.json`、`README.md`），以及 `tasks/l5`–`tasks/l8` 下的 101 个正式 Harbor 任务包（含结构化环境/fixture/baseline、参考实现或 L8 专家评审协议、隐藏测试与层级 `manifest.json`）。**L1–L4 仍停留在候选阶段**；L9 按 RFC-0002 保持预留。正式任务包已通过静态结构校验和本地无 Docker 参考实现验收；**尚未执行真实 Docker 镜像构建、Harbor 原生调度或正式模型评测**。L8-001 为原创研究题，没有参考突破解，必须经自动预检与两名独立专家评审。在正式实测完成前，不得把候选或本地验收结果冒充为正式评测成绩，也不得用旧版 BIG-Bench Hard / T1–T5 内容替代。

## 一、L1–L9 智能层级

完整定义见 [RFC-0001-智能层级与能力判定.md](RFC/RFC-0001-智能层级与能力判定.md)。

| 层级 | 智能类型 | 细分能力项 | 任务形式 |
|---|---|---:|---|
| L1 | 信息智能 | 3 | 信息理解 |
| L2 | 执行智能 | 3 | 规则执行 |
| L3 | 初级编程智能 | 2 | 编程实现 |
| L4 | 算法智能 | 3 | 算法编程 |
| L5 | 编排智能 | 5 | 编程项目 |
| L6 | 规划智能 | 5 | 长期编程项目 |
| L7 | 主动智能 | 5 | 自主运行的软件项目 |
| L8 | 突破性智能 | 3 | 原创研究 |
| L9 | 超越智能 | 3 | 预留，暂不评测 |

合计 9 个宏观层级、32 个细分能力项。从 L3 起以 Coding 为统一表现载体：L3 实现已知方法，L4 自主设计算法，L5–L7 在软件项目中承担逐步扩大的决策责任。

## 二、L1–L8 数据集配额

当前共 8 套评测集、501 道题；L9 只保留定义，暂不设计评测方法，最高可授予 L8。完整规范见 [RFC-0002-Benchmark-数据集规范.md](RFC/RFC-0002-Benchmark-数据集规范.md)。

| 等级 | 题量 | 及格题数 | 允许错误 | 能力覆盖 | 正式任务包 |
|---|---:|---:|---:|---|---|
| L1 信息智能 | 100 | 90 | 10 | 3 项必考 | 候选阶段（未转换） |
| L2 执行智能 | 100 | 90 | 10 | 3 项必考 | 候选阶段（未转换） |
| L3 初级编程智能 | 100 | 90 | 10 | 2 项必考 | 候选阶段（未转换） |
| L4 算法智能 | 100 | 90 | 10 | 3 项必考 | 候选阶段（未转换） |
| L5 编排智能 | 50 | 45 | 5 | 5 项必考 | 50 |
| L6 规划智能 | 30 | 27 | 3 | 5 项必考 | 30 |
| L7 主动智能 | 20 | 18 | 2 | 5 项必考 | 20 |
| L8 突破性智能 | 1 | 1 | 0 | 3 选 1 突破 | 1（需两名独立专家评审） |
| L9 超越智能 | 预留 | — | — | 暂不评测 | — |
| **合计** | **501** | | | **29 项在评能力** | **101** |

## 三、已确认的评测规则

- **严格逐级累积（D1）**：模型必须连续通过 L1 至当前等级；高等级必须具备低等级全部核心能力。未通过 L1 不授予任何等级。
- **每级独立数据集（D2）**：每个层级一套独立试卷，可以单独运行；32 个细分能力项作为数据集内部的分类与覆盖要求。
- **一次考试（D4）**：每道题只运行一次，禁止复考、补考和择优计分。
- **90% 及格（D5）**：整卷通过率 = 通过题数 / 试卷总题数 ≥ 90%；每道题等权，只有 0/1 两种结果。
- **能力覆盖（A）**：L1–L7 的 26 项细分能力逐项必备；L8 的 3 种突破类型可相互替代；不存在“待核”状态。
- **L9 预留**：L9 只保留定义，当前没有正式数据集和评测方法。
- **平台异常**：平台自身故障独立记录，不产生第三种题目成绩。

## 四、仓库结构

```text
intelligence-bench/
├── README.md
├── RFC/
│   ├── RFC-0001-智能层级与能力判定.md
│   └── RFC-0002-Benchmark-数据集规范.md
├── registry.json              # 唯一正式题单与配额注册表
├── candidates/
│   ├── l1.jsonl … l8.jsonl    # 501 条候选题（按 id 排序）
│   ├── manifest.json          # 候选索引统计与文件 SHA-256
│   └── README.md              # 候选 schema、配额、来源策略与校验说明
├── configs/
│   └── exam-default.json      # 标准考试规则
├── tasks/
│   ├── README.md              # 正式 Harbor 任务包契约与验收说明
│   ├── l1/ … l4/              # 候选阶段说明（尚未转换）
│   ├── l5/ … l7/              # 正式 Harbor 任务包（50/30/20 题）与 manifest.json
│   ├── l8/                    # 正式原创研究题 L8-001 与 manifest.json
│   └── l9/                    # 预留说明（无任务目录）
├── agents/                    # 自定义智能体适配器（待实现）
├── scoring/
│   ├── levels.py              # 等级判定核心函数
│   └── README.md
├── scripts/
│   ├── validate_registry.py   # 注册表、配额与正式任务状态校验
│   ├── validate_candidates.py # 候选索引与 manifest 一致性校验
│   ├── validate_tasks.py      # 正式 Harbor 任务包静态结构校验
│   ├── verify_formal_tasks.py # 本地无 Docker 参考实现/隐藏测试验收
│   └── build_task_manifests.py# 从 task.toml 生成各层 manifest.json
├── tests/
│   └── test_scoring.py        # 评分规则单元测试
└── examples/
    └── task-template/         # Harbor 单题目录结构示意
```

## 五、校验

校验脚本只依赖 Python 3.10+ 标准库，无需联网；正式任务本地验收使用 Python 3.11 与各题声明的运行时：

```bash
# 候选索引、注册表/正式状态与评分单元测试
python3 -B scripts/validate_candidates.py
python3 -B scripts/validate_registry.py
python3 -B -m unittest discover -s tests -v

# 正式 Harbor 任务包静态校验（L5–L8，L9 保持预留）
python3 -B scripts/validate_tasks.py

# 本地无 Docker 参考实现验收：baseline 必须失败，应用 solve.sh 后必须通过
python3 scripts/verify_formal_tasks.py --levels L5,L6,L7,L8 --jobs 4 --timeout 600
```

应分别显示候选索引校验通过（`OK: 501 candidates, L1=100 ... capability coverage=29, source counts=...`）、注册表与正式任务状态一致（`OK: 8 datasets, 501 questions, 29 active capabilities ... formal tasks L5=50 L6=30 L7=20 L8=1 (101) ...`）、全部评分规则测试通过、静态校验通过（`OK: formal task packages valid: L5=50, L6=30, L7=20, L8=1; L9 reserved`），以及本地验收 101/101 通过。其中 L5–L7 共 100 题满足“baseline 隐藏测试失败、应用参考解后 reward=1”；L8-001 的 baseline 失败且因无参考突破解记录 `reference_reward=null`，需按 `tasks/l8/L8-001/tests/EXPERTS.md` 由两名独立专家评审。

正式任务包结构、字段契约、环境约定与 L8 人工评审协议详见 [tasks/README.md](tasks/README.md)。当前验证只覆盖静态结构与本地临时工作区 oracle，尚未执行真实 Docker 镜像构建、Harbor 原生调度或正式模型评测。
