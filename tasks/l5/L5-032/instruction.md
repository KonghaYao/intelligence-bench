请用 Python 3.11 标准库实现项目 `ci_recovery`，提供公开函数 `run_recovery(workflow: dict, previous_run: dict, runner) -> dict`，用于在一次失败流水线后计算最小重跑范围、复用有效结果、重试失败阶段并处理锁冲突与产物冲突。不得依赖第三方库，模块导入时不得启动子进程或访问网络。

输入结构：`workflow` 含 `pipeline_id`、`max_retries`、`lock_ttl`（默认 60）和 `stages`；每个 stage 含 `id`、`needs`、`priority`（数值越小优先级越高）、可选 `artifacts` 与可选 `exclusive_lock`。`previous_run` 含 `run_id`、`stages`（每项含 `status` 为 `success`/`failed`/`skipped`/`blocked`、`artifacts`）以及 `locks`（锁名 -> `{holder, heartbeat_age}`）。

`runner(stage, attempt)` 返回字典：`{"status":"ok","artifacts":{name:digest}}`、`{"status":"transient","error":...}`、`{"status":"permanent","error":...}` 或 `{"status":"lock_conflict","holder":...,"stale":true|false}`。编排器必须以 stage id 的拓扑顺序执行，在就绪阶段中按 `(priority, id)` 选择。

纠错规则：上一轮 `success` 且其所有祖先都未被重跑的阶段可标记为 `reused`，不得调用 runner；其他阶段需要执行。`transient` 最多重试 `max_retries` 次（总尝试数 `max_retries+1`），失败尝试返回的 artifacts 必须丢弃，只允许最终成功尝试的 artifacts 进入结果；`permanent` 或重试耗尽则阶段失败，其所有下游标记 `skipped` 且原因含失败上游 id，但独立分支继续执行。需要 `exclusive_lock` 的阶段若发现上一轮锁仍由其他 run 持有：`heartbeat_age > lock_ttl` 视为陈旧锁，释放并继续执行同时记入 `stale_locks_reclaimed`；否则阶段 `blocked`，不得调用 runner，下游 skipped。runner 返回 `lock_conflict` 时同样按 `stale` 决定重试一次或阻塞。

冲突规则：本轮不同成功阶段产出同名 artifact 且 digest 不同，视为产物冲突；priority 更小者胜出（相同则 stage id 字典序更小者胜出），落败方的该 artifact 不写入最终 artifacts，并在 `conflicts` 中记录。

返回报告须包含：`pipeline_id`、`status`（全部 success/reused 为 `success`；存在任一被活跃锁阻塞为 `blocked`；否则为 `partial`）、`reused`、`executed`（每次尝试 `{stage, attempt, status}`）、`failed`、`skipped`、`blocked`、`stale_locks_reclaimed`、`artifacts`（按 stage 分组）、`conflicts` 与 `final_stage_status`。提供 `tests/` 标准库 `unittest` 自测。
