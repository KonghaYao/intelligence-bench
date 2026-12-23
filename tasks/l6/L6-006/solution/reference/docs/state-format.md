# 状态存储格式

## 文件后端

当前 schema_version 为 1：

```json
{
  "schema_version": 1,
  "decisions": {
    "decision-id": {
      "decision_id": "decision-id",
      "rule_id": "adult_ops",
      "rule_version": "2024.1",
      "schema_version": 2,
      "decision": "allow",
      "input_digest": "sha256...",
      "created_at": "2024-01-01T00:00:00+00:00"
    }
  },
  "audit": [
    {"decision_id": "decision-id", "decision": "allow"}
  ]
}
```

`decisions` 是重放来源，以 `decision_id` 为键。`audit` 逻辑上只追加，追加前检查 id。没有 `schema_version` 的旧快照会按 v0 读取并规范化。

## SQLite 后端

表：

- `meta(key, value)`：保存 `schema_version=1`。
- `decisions(decision_id PRIMARY KEY, record)`：决策日志。
- `audit(seq AUTOINCREMENT, decision_id UNIQUE, record)`：审计日志。

所有记录以 JSON 文本保存。`append_audit` 先检查 `decision_id`，重复写入返回 false。`replay` 从 `decisions` 扫描到 `audit` 并跳过已存在 id。
