# Incident Router

按服务归属、严重级、值班时段、技能、工具权限和当前负载选择响应工程师，并在无人可用时按升级链处理。

## 运行

```bash
python -m incident_router.cli plan \
  --services data/services.json \
  --engineers data/engineers.json \
  --incidents data/incidents.json \
  --out plan.json
```

省略 `--out` 时，结果作为 JSON 写到标准输出。

## 规则摘要

- 事件按 `P0`、`P1`、`P2`、`P3` 排序，同级按 UTC 时间戳、再按事件 ID 排序。
- 事件工具必须先通过所属服务的 `allowed_tools` 白名单。
- 工程师时区使用固定偏移换算本地时间；`start > end` 表示跨午夜班次。
- 候选排序为 `(当前占用数, hourly_cost_cents, id)`。
- `P0` 必须在同一阶段选出两名不同工程师；`P1`–`P3` 选一名。
- 首选阶段为 `owner_team`，之后按服务的 `escalation` 顺序逐项尝试 `team:<name>` 或 `manager:<id>`。
- manager 阶段不要求技能，但仍要求 oncall、值班时段、所需工具与容量。
- 无可用工程师时记录 `insufficient_responders`；服务不存在记录 `unknown_service`；工具不被允许记录 `tool_not_allowed`。

## 测试

```bash
pytest -q tests
```

实现仅使用 Python 3 标准库，不访问网络。
