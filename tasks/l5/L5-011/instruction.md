在一个空的 Python 3.11 项目目录中，实现一个批处理 DAG 调度器，把数据清洗流程建模为有依赖的任务图并安全执行。仅使用标准库，不联网。

交付物：根目录 `workflow.py`，提供命令行接口：
1) `python3 workflow.py validate <spec.json>`：校验工作流定义并向 stdout 输出 JSON。合法时退出码 0，输出 `{"valid": true, "waves": [[...], ...], "order": [...]}`；非法时退出码 2，输出 `{"valid": false, "errors": [...]}`。
2) `python3 workflow.py plan <spec.json>`：输出执行计划 JSON `{"waves": [[...]], "max_parallel": N}`，非法时退出码 2。
3) `python3 workflow.py run <spec.json> [--report <path>]`：执行工作流并写出报告 JSON（默认 `run-report.json`）。

工作流定义 JSON：
- `max_parallel`：正整数，默认 2，限制同一时刻同时运行的任务数；
- `tasks`：数组，每项含 `id`（唯一字符串）、`cmd`（工作目录下通过 `/bin/sh` 执行的命令）、`depends_on`（字符串数组，可省略）、`checks`（字符串数组，可省略）。

调度与验证语义：
- 按依赖拓扑分层形成 wave：无依赖任务在 wave 0，其余任务 wave = 1 + 所有依赖所在 wave 的最大值；同一 wave 内按 id 升序。
- 同一 wave 内可在 `max_parallel` 限制内并行执行；下一 wave 必须等上一 wave 全部任务结束后才开始；只有依赖全部成功的任务才执行，否则标记 `skipped`。
- 任务 `cmd` 退出码非 0 视为失败；`cmd` 成功后须按顺序执行 `checks` 中的命令，任一非 0 也视为该任务失败。失败任务的依赖者标记 `skipped`，无依赖关系的独立分支继续执行。
- 重复 id、未知依赖或依赖环必须被拒绝：`validate`/`plan`/`run` 退出码 2，且 `run` 在子进程启动前返回，不执行任何任务。
- `run` 退出码：全部未跳过任务成功为 0；存在失败或跳过任务为 1；定义非法为 2。

报告格式：`{"status": "success"|"failed", "waves": [[...]], "tasks": {"<id>": {"status": "success"|"failed"|"skipped", "exit_code": int|null, "started_at": float|null, "finished_at": float|null}}, "summary": {"succeeded": int, "failed": int, "skipped": int}}`。时间戳为 Unix 秒浮点数，未执行任务为 null；除时间戳外报告内容需确定，任务与 wave 顺序按 id 排序。
