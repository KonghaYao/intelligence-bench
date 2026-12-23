# ADR 0002: 结构化错误模型

## 决策

所有可预期错误使用 `PolicyError(code, message, details)`。CLI 输出稳定 JSON，失败时退出码非 0，并同时保留 `error_code` 与 `error.code`。

## 错误码

- `VALIDATION_ERROR`：规则包、manifest 或输入格式错误。
- `NO_MATCH`：没有规则匹配。
- `LIMIT_EXCEEDED`：超过步数、嵌套深度或输出大小预算。
- `UNKNOWN_EXTENSION`：调用了未声明或未加入白名单的函数。
- `AUDIT_WRITE_FAILED`：模拟/真实审计写入失败。
- `STORAGE_ERROR`：文件或 SQLite 状态读写失败。
- `ARCHITECTURE_VIOLATION`：导入图检查失败。

## 后果

调用方可以稳定依据错误码做告警、重试或拒绝执行，不依赖异常文本。
