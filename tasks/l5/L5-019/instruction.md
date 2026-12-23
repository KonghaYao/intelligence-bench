实现一个可复用的 Python 工作流引擎库，支持依赖解析、并行/串行执行、验证钩子与检查点恢复。仅使用 Python 3.11 标准库。

交付物：根目录 `workflow_engine.py`，导出 `WorkflowError` 与 `Engine` 类：
- `Engine(max_parallel: int = 2, state_path: str | None = None)`；
- `add_task(name: str, fn: Callable[[dict], object], depends_on: Iterable[str] = (), verify: Callable[[object, dict], bool] | None = None) -> None`：
  - `fn(context)` 中 `context` 为 `{"task": name, "results": {已完成任务名: 结果}}`，返回值必须可 JSON 序列化；
  - `verify(result, context)` 在 `fn` 成功后调用，返回 False 或抛出异常都视为该任务失败；
- `plan() -> list[list[str]]`：返回按依赖分层的 wave 列表，每层按任务名排序；存在重复任务名、未知依赖或环时抛出 `WorkflowError`，且不执行任何任务；
- `run() -> dict`：按 wave 顺序执行，同一 wave 内并行度不超过 `max_parallel`。

执行语义：
- 任务 `fn` 抛异常或 `verify` 失败时，该任务状态为 `failed`，记录错误字符串；依赖它的任务状态为 `skipped` 且不执行；与失败无依赖关系的分支继续执行。
- 返回报告：`{"status": "success"|"failed", "waves": [[...]], "tasks": {"<name>": {"status": "success"|"failed"|"skipped", "result": <值|null>, "error": str|null}}}`，所有任务键按名字排序；`status` 仅当全部任务成功时为 success。
- 检查点：若提供 `state_path`，任务完成或失败后需原子更新状态文件（JSON，记录每个任务状态与结果）；再次使用同一 `state_path` 运行（重新 `add_task` 相同任务）时，状态为 success 的任务不得重新调用 `fn`，应直接复用其结果并注入后续任务的 context；failed/skipped 任务按正常依赖逻辑重新执行。状态文件损坏时抛出 `WorkflowError`。
- 并发要求：同一 wave 内相互独立的慢任务必须真实并行执行；`max_parallel=1` 时必须严格串行。
- 最终返回前需自检报告一致性（所有任务恰好出现一次、状态合法、waves 与 plan 一致），否则抛出 `WorkflowError`。
