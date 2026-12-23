# SchemaGuard RUNBOOK

## 1. 失败恢复

迁移执行失败或进程崩溃后，先运行：

```bash
python -m schemaguard check --db app.db --migrations migrations --json
python -m schemaguard recover --db app.db --migrations migrations
python -m schemaguard check --db app.db --migrations migrations --json
```

`recover` 是幂等的。`schemaguard_operation` 中若有未完成操作：

- 当前逻辑状态等于预期迁移后状态且验证命令通过：补记 `applied` 并创建 verified 快照。
- SQL 未生效、状态不一致或验证失败：恢复迁移前快照，记录 rejected，并保留失败库取证副本及回滚证据。

## 2. 文件漂移处置

若已应用迁移文件被改动，`check` 会报告 expected/actual 摘要。`apply` 会在创建新快照前拒绝执行。

优先运行：

```bash
python -m schemaguard doctor --db app.db --migrations migrations --repair
```

仅当工具内部归档原文的 sha256 与记录一致时，才原子恢复迁移文件。归档本身损坏时不会猜测修复。

## 3. Schema 漂移与取证恢复

绕过工具修改 schema 后，`check` 会报告 `schema_drift`，`profile apply` 不会改动数据库。`doctor --repair` 只诊断并返回非 0，不会自动覆盖人工改动。

确认后显式执行：

```bash
python -m schemaguard restore --db app.db --migrations migrations --snapshot latest
```

`restore` 会先把当前库完整备份到 `<db>.schemaguard/forensics/`，再落地最新 verified 快照。

## 4. 锁

锁文件为 `<db>.schemaguard.lock`，JSON 至少包含 `pid` 与 `heartbeat_at_ms`。只有 PID 不存在或心跳超过 5 秒才视为陈旧锁。存活锁存在时，写入命令返回非 0 且不修改数据库。

## 5. 旧状态升级

```bash
python -m schemaguard migrate-state --db legacy.db
```

该命令可从 v1 元数据幂等升级到 v2，保留已应用版本和摘要。fixture 位于 `fixtures/v1_state.sql` 与 `fixtures/v1_state.py`。

## 6. 故障注入

测试可设置：

- `SCHEMAGUARD_FAULT=after_sql_before_mark`
- `SCHEMAGUARD_FAULT=after_mark_before_verify`

触发后进程非 0 退出，保留 `applying` 状态供 `recover` 收敛。
