# tool_broker

`tool_broker` 是一个仅依赖 Python 3.11 标准库的确定性工具选择与调用代理。

## CLI

```bash
python -m tool_broker.cli dispatch \
  --tools data/tools.json \
  --requests data/requests.json \
  --budget-cents 100 \
  --out result.json
```

`--budget-cents` 和 `--out` 可省略；省略 `--out` 时结果输出到标准输出。非法输入或工具定义返回退出码 2。

## Python API

```python
from tool_broker import dispatch

result = dispatch(requests, tools, budget_cents=None, runner=None)
```

`runner` 默认为 `mock_tools.call_tool`，也可注入形如 `(tool_id, payload) -> dict` 的替身函数。`dispatch` 不修改 `requests` 和 `tools`。

## 处理语义

- 按请求顺序处理，并为每个工具维护批次内剩余调用配额；失败调用同样消耗配额。
- 硬过滤条件包括能力、健康状态、区域、最大成本、最大延迟和剩余配额。
- 未指定 `preferred_tool` 或首选不可用时，按 `(cost_cents, timeout_ms, priority, id)` 排序选择。
- 调用前按工具的简化 JSON Schema 校验输入并应用默认值，未知字段和 `bool` 冒充 `integer` 均视为非法。
- 单工具实际最大重试次数为 `min(tool.retries, constraints.max_retries)`。重试耗尽后先尝试该工具的 `fallback` 列表，再尝试排序后的其余候选，且同一请求不重复尝试同一工具。
- 只有成功调用计入批次预算；预算不足时跳过当前工具并继续选择可负担候选。
- `fallback_used` 表示成功前是否实际尝试了多个不同工具。

## 测试

```bash
pytest -q tests
```
