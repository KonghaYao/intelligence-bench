请用 Python 3.11 标准库实现项目 `review_coordinator`，公开函数 `coordinate(case: dict, dispatch) -> dict`。场景：多个评审智能体协作审查同一补丁，会出现执行失败、返回过期 revision、重复结论和同一位置严重级别冲突，需要协调器重派、去重与仲裁后给出合并门禁结论。

`case` 含 `change`（`{id, base_revision, files}`）、`reviewers`（每项 `{id, roles}`）、`tasks`（每项 `{id, file, required_role, priority}`）。`dispatch(task: dict, reviewer_id: str) -> dict` 由调用方注入，返回 `{"status":"ok","revision":str,"findings":[{rule,line,severity,evidence}]}` 或 `{"status":"failed","error":str}`；`severity` 取 `block`/`warn`/`info`。仅 `revision == change.base_revision` 的 ok 结果有效，否则视为 stale。

调度约束：任务按 `(priority, id)` 顺序初始派发，选择具备 `required_role` 且当前累计派发次数最少的 reviewer，平手取 id 字典序最小者。每个任务的首次结果失败或 stale 时，必须重派给一名不同的合格 reviewer（同样按负载、id 选择）；每个任务最多派发 2 次，第二次仍失败或 stale 则记入 `unresolved_tasks`。有效结果中的非法 finding（缺 rule、line<=0、severity 非法）必须丢弃并记录。

合并与冲突：相同 `(file, rule, line, severity, evidence)` 的 finding 去重并合并 `supporters`。同一 `(file, rule, line)` 出现不同 severity 时形成冲突，不得擅自取多数；必须从具有对应 `required_role` 且不属于冲突双方的 reviewer 中选 id 字典序最小者做一次独立仲裁。仲裁以 `task_id` 为 `tie:<file>:<rule>:<line>` 调用 `dispatch`，其有效结果中同一位置的 severity 为最终结论；若仲裁失败、stale、无该 finding 或无独立评审者，则进入 `unresolved_conflicts`。仲裁调用不参与任务重派计数，但必须出现在 `dispatches` 中。

返回报告须包含：`change_id`、`base_revision`、`dispatches`（每项 `{task_id, reviewer, attempt, outcome}`）、`merged_findings`（`{file, rule, line, severity, supporters, evidence}`）、`conflicts`（`{file, rule, line, candidates, resolved_by, winner}` 或未解决标记）、`unresolved_conflicts`、`unresolved_tasks`、`stale_results`、`invalid_findings` 和 `gate_status`。`gate_status` 规则：存在未解决任务或未解决冲突为 `blocked`；否则任一合并 finding 为 `block` 为 `changes_requested`；否则为 `approved`。所有列表按稳定键排序。项目提供 `tests/` 标准库 `unittest` 自测。
