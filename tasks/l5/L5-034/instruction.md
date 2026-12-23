请用 Python 3.11 标准库实现项目 `doc_merge`，公开函数 `merge_edits(document: dict, edits: list[dict], resolver) -> dict`，用于协调多编辑者并发修改同一分块文档：处理重复投递、过期基线、重叠冲突与冲突仲裁失败后的重新派发。

`document` 含 `doc_id` 与 `blocks`（每项 `{id, version, lines}`，lines 为字符串列表）。每条 edit 含 `edit_id`、`editor`、`block_id`、`base_version`、`start`、`end`、`lines`，表示在 base_version 快照上把行区间 `[start, end)` 替换为 lines。编辑按输入列表顺序依次处理。

合并规则：若 edit 的 `base_version` 等于块当前版本，直接应用并把块版本加 1。若小于当前版本且该历史快照存在，则尝试自动 rebase：只要 base_version 之后已接受的其他修改与当前 edit 的目标区间不重叠，就按行数变化平移区间并应用，同时记入 `auto_rebased`；若区间重叠或历史版本不存在，则形成冲突。同一 `edit_id` 再次出现：载荷完全一致时忽略并记入 `duplicates_ignored`；载荷不一致时拒绝后到者，记入 `rejected_conflicts` 且不得修改块。

冲突处理：调用 `resolver(conflict) -> dict`，conflict 含 `block_id`、`edit_id`、`current_lines`、`candidate_lines`（candidate 为该 edit 作用于其 base 快照后的完整块）。resolver 返回 `{"decision":"accept_current"|"accept_candidate"|"merge","lines":[...]}`（merge 时必须提供 lines）或 `{"status":"failed","error":...}`，也可能抛出异常。resolver 失败时最多重新派发 1 次（总调用 2 次）；仍失败则块保持当前内容，edit 记入 `unresolved_conflicts` 并生成 `manual_resolution_tasks`，后续 edit 继续独立处理。接受冲突解决后块版本加 1 并记录 `resolved_conflicts`。

返回报告必须包含：`doc_id`、`final_blocks`（每项 `{id, version, lines}`）、`applied`（`{edit_id, block_id, from_version, to_version}`）、`auto_rebased`、`duplicates_ignored`、`rejected_conflicts`、`resolved_conflicts`（含 resolver_attempts 与 decision）、`unresolved_conflicts` 和 `manual_resolution_tasks`，各列表按块 id、edit_id 等稳定键排序。项目需附带 `tests/` 标准库 `unittest` 自测。
