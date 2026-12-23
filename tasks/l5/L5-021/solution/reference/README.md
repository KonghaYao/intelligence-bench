# agent-router

离线任务派发工具，仅使用 Python 3.11 标准库。

## 用法

```bash
python -m agent_router.cli plan \
  --agents data/agents.json \
  --tasks data/tasks.json
```

成功时向标准输出写入 UTF-8 JSON，顶层包含 `assignments` 与 `unassigned`。
输入缺失、文件不存在、非 JSON 或结构非法时返回退出码 `2`，并将错误写入标准错误。

也可以在 Python 中调用：

```python
from agent_router import route_tasks

plan = route_tasks(agents, tasks)
```

`route_tasks` 不修改传入的 `agents` 和 `tasks`。

## 测试

```bash
pytest -q tests
```
