请用 Python 3.11 标准库实现项目 `ticket_router`，公开类 `TicketRouter(config: dict)`，用于协调客服工单的乐观锁认领冲突、坐席失败重派、坐席下线接管与重复工单合并。`config` 含 `max_dispatch_attempts`、`agents`（每项 `{id, skills, capacity, online}`）和 `tickets`（每项 `{id, group, created_at, messages:[{seq,text}], version, dispatch_count, status, assignee}`）。

公开方法：`claim(ticket_id, agent_id, expected_version) -> dict`、`report_failure(ticket_id, agent_id, kind, expected_version) -> dict`、`agent_offline(agent_id) -> list`、`merge_duplicates(ticket_a, ticket_b) -> dict` 和 `snapshot() -> dict`。`kind` 取 `transient`/`permanent`。

资格与选择：合格坐席必须在线、具备工单 `group` 技能且当前已分配工单数小于 capacity；在多名合格坐席中选择当前负载最小者，平手取 id 字典序最小者。每次成功分配或重派都会递增工单的 `dispatch_count`；若已达 `max_dispatch_attempts` 仍无法继续，则工单升级为 `escalated`。

认领冲突：`claim` 校验版本与状态。若 ticket 未被分配但仍 open 且 expected_version 与当前版本不一致，必须记录 version 冲突并按最新版本重新校验后完成认领（成功返回 `conflict_resolved:"retried_latest"`）；若已被其他坐席占用则拒绝并返回 winner，不得抢占。同一坐席重复认领自己已持有的工单视为幂等成功且不增加版本。每次成功的 claim 使 version 加 1；容量不足或不在线返回失败且不改变状态。

失败处理：`report_failure` 仅接受当前 assignee 且版本匹配的请求，否则记录冲突并拒绝。`permanent` 立即释放坐席并将工单置为 `escalated`；`transient` 先释放当前坐席，在未超过 `max_dispatch_attempts` 时优先改派给其他合格坐席（无其他合格者才允许原坐席），没有合格坐席则保持 open 等待；达到尝试上限则 escalated。一次成功状态变更只使 version 加 1。`agent_offline` 将坐席置为下线，并按 ticket id 排序处理其全部在途工单：可改派则重派，达到上限则升级，无合格者则回到 open。

重复合并：`merge_duplicates` 自动以 `(created_at, id)` 更小者为 canonical，合并 messages 并按 `(seq, text)` 去重排序；duplicate 置为 `merged` 并记录 `merged_into`。两者都有不同 assignee 时 canonical 保留自己的坐席，另一坐席释放并记录 assignment 冲突；canonical 无坐席而 duplicate 有且该坐席合格时可转入。合并使 canonical version 加 1；对已合并的同一对再次调用须幂等返回 `already_merged`。

`snapshot()` 返回 `{tickets, agents, conflicts, reassignments, escalations, merges}`，tickets 与 agents 按 id 排序，tickets 含 `id/status/assignee/version/dispatch_count/messages/merged_into`，agents 含 `id/online/capacity/active_count`。项目提供 `tests/` 标准库 `unittest` 自测。
