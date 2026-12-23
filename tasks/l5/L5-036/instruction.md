请用 Python 3.11 标准库实现项目 `report_batch`，提供命令行 `python -m report_batch run --scenario <scenario.json> --out <report.json>`，模拟报表批处理协调器如何用租约、心跳、重派与 fencing 序号处理 worker 失败、失联和迟到重复结果。

scenario 含 `batch_id`、`lease_ttl`、`max_attempts`、`workers`、`jobs`（每项 `{job_id, priority, output}`）和 `events`。事件按 `(t, 输入顺序)` 处理，类型包括：`heartbeat`（worker、job、attempt）、`complete`（worker、job、attempt、可选 output）、`fail`（error）、`worker_offline`、`worker_ready` 和 `tick`。同优先级按 `job_id` 字典序排序。

调度规则：t=0 时所有 worker 在线，先按 `(priority, job_id)` 将就绪 job 派给空闲 worker（worker_id 字典序）；每个 worker 同时只能执行一个 job。每次派发生成递增 attempt 作为 fencing 序号并设 `last_seen=t`，租约在 `t - last_seen > lease_ttl` 时过期。每个事件处理前，先检查并回收所有过期租约；事件处理完成后，只要存在就绪 job 和在线空闲 worker 就立即继续派发。过期或失败后重派时，若存在其他空闲 worker，必须避开该 job 上次失败的 worker；否则才允许复用。

纠错规则：租约过期、有效 `fail` 或 `worker_offline` 会终止当前 attempt；若该 job 已用尝试次数小于 `max_attempts` 则重新入就绪队列，否则 job 标记 `failed`。`worker_offline` 立即撤销该 worker 的在途租约并使其直至 `worker_ready` 前不可派发。只有 worker、job、attempt 三者都与当前有效租约匹配的 `heartbeat`/`complete`/`fail` 才生效；租约已被接管后旧 worker 的完成、重复完成或未知 attempt 结果全部写入 `stale_results`，不得改变 job 状态或覆盖已接受 output。有效 `complete` 接受唯一结果并将 job 标记 `completed`；同一 job 后续重复 complete 也必须被隔离。`heartbeat` 更新 `last_seen=t` 从而延长租约。

输出报告包含：`batch_id`、`status`（全部 completed 为 `completed`；全部 failed 为 `failed`；其余为 `partial`）、`jobs`（每项 `{job_id, status, attempts, accepted_attempt, worker, output, history:[{attempt, worker, outcome}]}`，outcome 取 `completed`/`failed`/`lease_expired`/`worker_offline`/`active`）、`dispatches`、`stale_results` 与 `metrics`（`dispatches`、`lease_expirations`、`reassignments`、`stale_ignored`、`completed`、`failed`）。正常输出退出码 0，scenario 非法退出码 2。项目提供 `tests/` 自测。
