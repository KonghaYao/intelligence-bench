# L5 · 编排智能

- 题量：50
- 及格题数：45
- 允许错误：5
- 任务形式：编程项目
- 状态：正式（50/50 已装入：`L5-001`–`L5-050`）

核心：自主设计工作流，将解决问题的过程组织起来。

| 能力 | 说明 |
|---|---|
| L5.1 任务分解 | 将完整需求分解为可执行任务 |
| L5.2 工作流设计 | 设计依赖、并行、串行及验证流程 |
| L5.3 任务派发 | 选择执行者、工具和资源 |
| L5.4 协调纠错 | 处理执行失败、冲突与重新派发 |
| L5.5 综合交付 | 汇总成果、系统集成、最终验收 |

正式题目按 `tasks/l5/<task-id>/` 存放，目录结构遵循 RFC-0002。

## 正式任务

- 范围：`tasks/l5/L5-001` 至 `L5-050`，共 50 题；清单见 `tasks/l5/manifest.json`。
- 结构：每题包含 `instruction.md`（与 `candidates/l5.jsonl` 的 prompt 一致）、`task.toml`、`environment/`（Dockerfile 及必要的 workspace/fixture）、`solution/solve.sh` 与 `solution/reference/`、`tests/test.sh` 与 `tests/check.py`。
- 验收：`python3 -B scripts/validate_tasks.py --levels L5` 通过；本地无 Docker 验收 `python3 scripts/verify_formal_tasks.py --levels L5 --jobs 4 --timeout 600` 为 50/50 通过（每道题的隐藏测试在 baseline 失败，应用参考解后 reward=1）。
- 限制：尚未执行真实 Docker 镜像构建或 Harbor 原生调度；workspace fixture 只提供题面声明的输入/示例，负向与对抗场景由隐藏测试动态构造。
