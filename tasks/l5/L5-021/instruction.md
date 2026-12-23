你需要在 /workspace/agent-router 完成一个离线任务派发项目：把一批异步任务分配给多个 AI 执行者（agent），并给出不可派发原因。

项目目录已提供：
- data/agents.json：执行者清单。每个对象包含 id、skills（字符串列表）、tools（可使用的工具名列表）、cost_per_task（数值）、latency_ms（整数）、max_tasks（整数，本批次最多接收任务数）、online（布尔值）。
- data/tasks.json：任务清单。每个对象包含 id、required_skills、required_tools、priority（整数，1 最大）、max_cost（数值）、max_latency_ms（整数）。
- tests/test_smoke.py：仅包含基础导入和输出结构检查，完整行为由隐藏测试验证。

请使用 Python 3.11 标准库实现可导入的包 agent_router 与命令行入口：
python -m agent_router.cli plan --agents data/agents.json --tasks data/tasks.json
命令成功时把派发计划以 UTF-8 JSON 写到标准输出并返回退出码 0；输入参数缺失或文件非法时返回退出码 2 并在 stderr 输出错误说明。

派发规则：
1. 任务按 priority 数字从小到大处理（1 最优先），同优先级保持 tasks.json 中的输入顺序。
2. 只有同时满足以下条件才是合格执行者：online 为 true；skills 包含全部 required_skills；tools 包含全部 required_tools；cost_per_task <= max_cost；latency_ms <= max_latency_ms；已分配数量小于 max_tasks。
3. 在所有合格执行者中，按 (cost_per_task, latency_ms, id) 的字典序选最小者。每派发一个任务，该执行者的已分配数量加 1，且不得修改入参对象。
4. 若没有任何满足 online、技能、工具、成本和延迟条件的执行者，任务进入 unassigned，reason 为 "no_capable_agent"；若至少存在一个满足这些条件但都没有剩余容量的执行者，reason 为 "capacity_exhausted"。
5. 输出 JSON 顶层必须包含 assignments 与 unassigned。assignments 按任务的输入顺序排列，每项包含 task_id、agent_id、tools（等于 required_tools 的副本）、estimated_cost、estimated_latency_ms；unassigned 按输入顺序排列，每项包含 task_id、reason。
6. 同时提供函数 route_tasks(agents: list[dict], tasks: list[dict]) -> dict，返回与 CLI 相同的结构，不修改两个入参列表及其元素。

交付物：agent_router/__init__.py（导出 route_tasks）、agent_router/cli.py、tests/test_router.py（自测硬约束、容量耗尽、tie-break、输入不被修改），以及简短的 README.md 说明用法。
