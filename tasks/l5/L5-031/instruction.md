请从零实现一个 Python 3.11 标准库项目 `migrate_orchestrator`，用于协调分片数据迁移中的失败重试、超时接管、幂等提交与冲突隔离，不得依赖第三方库或真实网络。

交付入口：`python -m migrate_orchestrator run --plan <plan.json> --sim <simulation.json> --out <report.json>`。`plan.json` 包含 `job_id`、`max_attempts`、`workers`（worker id 列表）和 `shards`（每项含 `shard_id`、`records`，record 为 `{key, value, version}`）。`simulation.json` 的 `faults` 列表每项为 `{shard_id, attempt, worker, kind}`，`kind` 取 `transient`、`timeout`、`ack_lost`、`permanent`；当某次派发的三元组与故障项匹配时模拟该故障，同一故障项只消费一次，未匹配则成功返回该分片的 records。

调度与纠错约束：初始按 `shard_id` 字典序、`workers` 列表轮转派发，分片串行执行。`transient`、`timeout` 可重试，必须在剩余尝试次数内改派给不同于上次失败的 worker（存在其他 worker 时），优先选择 worker_id 字典序最小的候选；`timeout` 视为租约过期，旧 worker 的迟到结果必须忽略；`ack_lost` 表示写入已发生但确认丢失，重试后最终只能形成一次逻辑提交；`permanent` 不重试，直接进入死信；达到 `max_attempts` 仍失败也进入死信。

提交合并规则：所有成功分片结果按 `key` 合并。值相同且 `version` 相同则去重；`version` 不同时高版本胜出并记入自动解决记录；`version` 相同但 `value` 不同视为未解决冲突，两个候选都不得进入 `committed`，该 key 进入 `conflicts` 并生成 `review_tasks`，其他无冲突 key 仍继续提交。

必须输出 JSON 报告：`job_id`、`status`（`completed`/`partial`/`failed`）、`committed`（key -> `{value, version, source}`）、`shards`（每项含 `shard_id`、`status`（`committed`/`dead_lettered`/`conflicted`）、`attempts`、`history`（每次 `{attempt, worker, outcome}`））、`conflicts`（`{key, candidates}`）、`review_tasks`、`metrics`（至少含 `dispatches`、`retries`、`reassignments`、`commits`、`stale_results_ignored`）。所有分片成功且无冲突时 `status=completed`；部分提交或存在未解决冲突时为 `partial`；没有任何提交且分片全部死信时为 `failed`。退出码：正常产出报告为 0，输入非法为 2。项目还需包含基于 `unittest` 的自测。
