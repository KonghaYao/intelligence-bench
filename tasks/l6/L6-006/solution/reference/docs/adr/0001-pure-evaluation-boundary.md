# ADR 0001: 纯求值边界

## 决策

`policy.evaluator` 只接收内存中的 `RuleProgram`、输入对象、预算和 `ExtensionPort`。它不得导入 `policy.adapters`、`policy.cli`、`policy.extensions`、`policy.compiler`，也不得导入文件系统或 SQLite 驱动。

## 上下文

规则求值必须能被文件存储、SQLite 存储、在线服务或测试直接复用，且不能因适配器变化而改变语义。

## 后果

- 所有 I/O、时间、审计副作用均位于 CLI/adapters。
- 扩展函数只能通过端口调用。
- `python -m policy check-architecture` 在导入图中强制执行该约束。
