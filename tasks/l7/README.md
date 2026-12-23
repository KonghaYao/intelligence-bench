# L7 · 主动智能

- 题量：20
- 及格题数：18
- 允许错误：2
- 任务形式：自主运行的软件项目
- 状态：正式（20/20 已装入：`L7-001`–`L7-020`）

核心：自主产生任务；最关键的测试条件是不给模型具体任务清单。

| 能力 | 说明 |
|---|---|
| L7.1 自发发现 | 自主发现问题和改进机会 |
| L7.2 自发评定 | 评估价值、风险、收益及优先级 |
| L7.3 自发执行 | 自主创建任务并组织实施 |
| L7.4 自发验证 | 验证行动是否真正产生价值 |
| L7.5 持续改进 | 根据历史结果调整后续行动 |

正式题目按 `tasks/l7/<task-id>/` 存放，目录结构遵循 RFC-0002。

## 正式任务

- 范围：`tasks/l7/L7-001` 至 `L7-020`，共 20 题；清单见 `tasks/l7/manifest.json`。
- 结构：每题包含 `instruction.md`（与 `candidates/l7.jsonl` 的 prompt 一致）、`task.toml`、带真实可复现缺陷的 baseline 仓库（`environment/workspace/`，按需配合 `environment/baseline_setup.sh`）、`solution/solve.sh` 与 `solution/reference/`、`tests/test.sh` 与 `tests/check.py`；`task.toml` 设置 `baseline_git = true`，镜像构建期初始化 git 并打 `baseline` 标签。
- 语言覆盖：Python（标准库）、Node.js 20+（标准库）与 Go 1.18 兼容（标准库），Dockerfile 与各自运行时匹配且离线运行。
- 验收：`python3 -B scripts/validate_tasks.py --levels L7` 通过；本地无 Docker 验收 `python3 scripts/verify_formal_tasks.py --levels L7 --jobs 4 --timeout 600` 为 20/20 通过（baseline 隐藏测试失败，应用参考解后 reward=1）。
- 限制：尚未执行真实 Docker 镜像构建或 Harbor 原生调度；部分任务的性能/并发隐藏断言依赖固定种子与同机相对阈值，已在本地多次验证但未做跨硬件校准。
