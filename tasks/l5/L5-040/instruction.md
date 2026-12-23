请用 Python 3.11 标准库实现项目 `lock_coordinator`，提供命令行 `python -m lock_coordinator run --scenario <scenario.json> --out <report.json>`，用确定性离散轮次模拟多个任务按序申请排他锁，协调并发冲突、等待图死锁检测、牺牲者选择、失败终止与重新派发。

scenario 含 `max_rounds`（缺省 100）和 `tasks`（每项 `{task_id, priority, max_retries, locks}`）。priority 数值越小越重要；locks 是按顺序申请的排他资源名列表，同一资源同一时刻最多被一个任务持有。

每轮按以下语义执行：
1. 所有活动任务（未完成、未失败且未等待下一轮重启）按 `(priority, task_id)` 升序依次申请下一把锁。资源空闲则授予；已被其他任务持有则本任务进入等待并形成 wait-for 边 `申请者 -> 持有者`；若申请者已持有该资源则视为重入，直接通过。
2. 请求阶段结束后，已经取得全部所需锁的活动任务立即完成并释放其全部持有锁。
3. 对剩余活动任务的等待图反复检测环（按 task_id 升序 DFS，邻居按 task_id 升序）：每发现一个环，在环成员中选择 `(priority, task_id)` 最大者作为牺牲者并记录 deadlock 事件；释放牺牲者全部锁并撤销其等待边。若牺牲者已重试次数小于 max_retries，则 attempts 与 retries 各加 1，并在下一轮从第一把锁重新开始（重新派发）；否则标记 failed，failed_reason=`deadlock_retry_exhausted`。继续检测直到等待图无环。
4. 每轮结束后进入下一轮；全部任务完成或失败时停止。若运行完 max_rounds 轮仍有活动任务，这些任务标记 pending，整体 status=timeout。任务串行等待不得阻塞其他无冲突任务在后续轮次继续推进。

报告必须包含：`status`（全部 completed 为 `completed`；全部 failed 为 `failed`；completed/failed 混合为 `partial`；存在 pending 为 `timeout`）、`rounds`、`tasks`（每项 `{task_id, status, attempts, retries, completed_round, failed_reason}`，status 取 `completed`/`failed`/`pending`）、`deadlocks`（每项 `{round, cycle, victim, action}`，cycle 为环上任务 id 列表，victim 必须在 cycle 内，action 取 `retry`/`failed`）与 `metrics`（`deadlocks_detected`、`aborts`、`retries`、`completed`、`failed`、`pending`）。正常输出退出码 0；空 task_id、重复 task_id、空 locks 或 max_rounds<1 等非法输入退出码 2。项目提供 `tests/` 自测。
