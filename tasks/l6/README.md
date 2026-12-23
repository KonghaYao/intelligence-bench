# L6 · 规划智能

- 题量：30
- 及格题数：27
- 允许错误：3
- 任务形式：长期编程项目
- 状态：正式（30/30 已装入：`L6-001`–`L6-030`）

核心：宏观架构视野、长期规划能力、自主维护能力和持久运行能力。

| 能力 | 说明 |
|---|---|
| L6.1 宏观架构设计 | 设计整个系统的模块、边界和依赖 |
| L6.2 长期规划 | 制定跨版本演进计划 |
| L6.3 持久运行 | 跨会话、跨周期、中断恢复 |
| L6.4 自主维护 | 故障发现、修复、验证、恢复 |
| L6.5 架构演进 | 根据实际运行情况持续调整系统架构 |

正式题目按 `tasks/l6/<task-id>/` 存放，目录结构遵循 RFC-0002。

## 正式任务

- 范围：`tasks/l6/L6-001` 至 `L6-030`，共 30 题；清单见 `tasks/l6/manifest.json`。
- 结构：每题包含 `instruction.md`（与 `candidates/l6.jsonl` 的 prompt 一致）、`task.toml`、`environment/`（Dockerfile 及题面要求的 v1 状态/fixture）、`solution/solve.sh` 与 `solution/reference/`、`tests/test.sh` 与 `tests/check.py`。
- 验收：`python3 -B scripts/validate_tasks.py --levels L6` 通过；本地无 Docker 验收 `python3 scripts/verify_formal_tasks.py --levels L6 --jobs 4 --timeout 600` 为 30/30 通过（隐藏测试在 baseline 失败，应用参考解后 reward=1）。
- 限制：尚未执行真实 Docker 镜像构建或 Harbor 原生调度；fixture 覆盖题面声明的 v1 初始状态，迁移/恢复/异常分支由隐藏测试构造。
