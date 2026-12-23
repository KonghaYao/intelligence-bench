# ADR 0001: SchemaGuard 架构

## 状态

已接受。

## 背景

本地 SQLite 长期服务需要支持跨版本迁移、崩溃恢复、文件漂移检测、人工 schema 漂移隔离、锁安全和旧元数据升级。迁移必须全有或全无，不能让半套 schema 留在主库中。

## 决策

### 1. 迁移状态机

状态存储在同一 SQLite 库的 `schemaguard_*` 元数据表中：

1. `prepared`：已创建 pre 快照并写入迁移意图。
2. `sql_applied`：迁移 SQL 事务已提交，但尚未完成验证与最终登记。
3. `applied`：验证通过，已保存原文归档、checksum、schema 指纹和 verified 快照。
4. `rejected`：验证失败或状态不完整，已恢复 pre 快照并留存证据。

为支持 `after_sql_before_mark`，SQL 提交与状态标记不强绑在同一事务。执行前会在影子副本上预演迁移并保存预期 schema/数据逻辑摘要；`recover` 通过比较当前逻辑摘要与预期/迁移前摘要判断 SQL 是否完整生效，再执行验证命令决定补记或回滚。

### 2. 快照策略

使用 Python `sqlite3.Connection.backup` 创建一致性快照，存放在 `<db>.schemaguard/snapshots/`：

- `pre-*`：每次迁移前快照，用于失败回滚。
- `verified-*`：验证通过后的快照，供显式 `restore --snapshot latest` 使用。
- 失败库副本存放于 `forensics/`，作为回滚或取证证据。

`restore` 与自动回滚均通过临时文件和原子替换落地，并在替换前关闭连接、清理 WAL/SHM/journal 边车文件。

### 3. 校验与锁

每个迁移的原始字节计算 sha256。已应用 SQL 原文保存在 `schemaguard_applied.sql_text`，用于检测归档与当前文件漂移，也可在归档摘要正确时恢复被篡改的迁移文件。

写入命令通过 `<db>.schemaguard.lock` 互斥。锁为原子创建的 JSON，包含 `pid`、`heartbeat_at_ms` 和唯一 token。后台线程每秒刷新心跳。仅当 PID 不存在、心跳超过 5 秒或锁文件损坏且超过 5 秒时才允许接管。

### 4. Schema 指纹归一化

从 `sqlite_master` 获取用户 table/index/trigger/view，排除 `sqlite_*` 与 `schemaguard_*`。对 SQL 去除注释、折叠空白、规范标点并转小写，按 `(type, name)` 排序后序列化并计算 SHA-256。同时保存规范结构 JSON，以便 `check` 输出 added/removed/changed 详情。

### 5. 数据状态摘要与零半套

迁移 SQL 在一个显式事务中执行；异常时 SQLite 回滚。迁移前保存逻辑状态摘要，并在迁移前快照的影子副本上预演得到预期摘要。验证失败、摘要不一致或 `recover` 判定 SQL 未完整生效时，恢复 pre 快照。验证命令通过标准库 subprocess 执行，环境变量 `SCHEMAGUARD_DB` 指向当前数据库。

### 6. v1 -> v2 升级

v1 元数据只包含基础 meta 与 applied 表。`migrate-state` 通过 `PRAGMA table_info` 检查并补齐列，创建 operation/rejected 表，保留既有版本、checksum 与原文，并在缺少基线时写入当前应用 schema 的指纹。重复执行不改变已有指纹。

## 后果

- 状态表位于业务数据库中，因此快照天然包含迁移元数据；恢复快照会同时恢复当时的一致性状态。
- schema 指纹会忽略工具元数据表，避免状态写入造成误报。
- 未记录的 schema 漂移永不自动覆盖，只能通过显式 `restore` 处置。
