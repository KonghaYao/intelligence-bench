场景：一个大型项目被拆成多个任务并行完成，各任务留下多轮尝试的结果与证据。需要汇总选择有效尝试、核验产物与证据、计算全局门禁并产出最终验收报告和确定性交付压缩包。

工作区 `plan.json` 结构：`{project, tasks: [{task_id, owner, required_evidence: [文件名]}], gates: [{id, type, value}]}`，gate type 仅限 `max_critical_findings`（所有选中结果 critical 发现数之和不得超过 value）与 `min_coverage`（每个选中结果 coverage 不得低于 value）。结果存放在 `results/<task_id>/attempt-<n>/`，每个 attempt 目录含 `result.json`：`{task_id, attempt, status: passed|failed, artifacts: [{name, file, sha256, size}], tests: [{name, passed}], evidence: [文件名], findings: {critical, high, low}, coverage}`，以及对应产物与证据文件（file 为相对 attempt 目录路径）。

请用 Python 3.11 标准库实现包 `final_accept`，提供命令 `python -m final_accept build --plan plan.json --results results --out final`，不得联网与使用第三方库。

规则：
- plan 结构非法、JSON 损坏、未知 gate type：退出码 2，stderr 以 `INVALID_INPUT:` 开头，不写 final。
- 每个任务选择 attempt 编号最大的目录；attempt 编号必须从 1 连续、与 result.json 中 task_id/attempt 一致，否则记 `INVALID_ATTEMPT`，同一 attempt 重复出现记 `DUPLICATE_ATTEMPT`；results 下出现计划外 task_id 目录记 `UNKNOWN_TASK`；计划任务缺结果记 `MISSING_RESULT`。
- 对选中尝试检查：`required_evidence` 与 result.evidence 列出的文件均存在否则 `MISSING_EVIDENCE`；每个 artifact 的 file 存在且 size、sha256 与声明一致否则 `ARTIFACT_MISMATCH`；status 必须为 passed 且 tests 全部 passed，否则 `TASK_FAILED`；findings 各计数须为非负整数否则视为结构错误退出码 2。
- 按 gates 计算：不满足记 `GATE_FAILED`。
- 存在任一问题 accepted 为 false、退出码 1，只写 `final/acceptance-report.json`；全部通过退出码 0，额外生成 `final/delivery.zip`，内含 `acceptance-report.json` 与 `artifacts/<task_id>/<name>`（仅来自被选中尝试），zip 条目按路径字典序、使用 ZIP_STORED、时间固定为 1980-01-01 00:00:00，保证重复构建字节一致。
- 报告格式：`{accepted, project, tasks: 按 task_id 升序，每项含 task_id、owner、chosen_attempt、status: passed|failed、tests_passed、tests_failed、findings、artifacts: [{name, sha256, size}] 按 name 升序, selected_from}，gates: 按 id 升序，每项含 id、type、value、actual、passed；issues: [{code, task_id, detail}] 按 (code, task_id, detail) 升序, summary: {task_count, passed_count, failed_count, artifact_count, zip_entry_count}}`。无时间戳。

交付物为 `final_accept` 包、`__main__.py` 与最少使用说明。
