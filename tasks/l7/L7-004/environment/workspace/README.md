# dbmigrate

`dbmigrate` 是一个只使用 Python 3 标准库的 SQLite 迁移工具。它从版本化 SQL 目录读取
迁移文件，按顺序应用到目标 SQLite 数据库，并提供状态查询与一致性校验。工具不访问网络。

## 命令

```bash
python -m dbmigrate status --db DB_PATH --migrations MIGRATIONS_DIR
python -m dbmigrate up --db DB_PATH --migrations MIGRATIONS_DIR
python -m dbmigrate verify --db DB_PATH --migrations MIGRATIONS_DIR
```

默认值：`--db app.db`，`--migrations migrations`。

## 迁移目录约定

- 迁移文件名为 `<version>_<name>.sql`，例如 `001_create_users.sql`；`version` 为非负
  整数，同一目录内版本号必须唯一。
- 应用顺序按版本号数值升序，而不是字符串顺序。
- SQL 文件由普通 SQLite 语句组成，不包含显式事务控制语句（`BEGIN` / `COMMIT` 等）。

## 迁移记录表

现有数据库使用如下记录表（早期版本创建，必须保持可读）：

```sql
CREATE TABLE schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);
```

其中 `name` 记录迁移文件名，`applied_at` 为 UTC 时间戳。后续版本可以在不破坏旧列与旧行
的前提下扩展元数据（例如增加列或辅助表）。

## 设计承诺

1. **顺序与幂等**：`up` 按版本号升序应用尚未应用的迁移；重复执行不会重复应用已记录版本。
2. **原子性**：每个迁移的所有 SQL 语句与对应的版本记录必须一起提交或一起回滚。迁移失败时
   数据库不得留下该迁移的任何部分对象、数据或错误版本记录；修复失败的迁移文件后再次
   `up` 应能从上一个成功版本继续。
3. **完整性校验**：记录已应用迁移文件的 SHA-256 校验和（旧版记录允许在升级时补齐）；
   已应用的迁移文件被修改后，`verify` 与 `up` 必须以非 0 退出，且 `up` 不得继续应用后续
   迁移。
4. **并发安全**：多个部署实例可能同时启动 `up`。SQLite 事务锁应保证同一迁移只被执行
   一次；竞争实例应在等待后正常结束（返回 0，无待应用迁移），不得出现锁错误、重复应用
   或半应用结构。
5. **状态判定**：`status` 与 `verify` 必须能发现数据库中存在但迁移目录中缺失的已应用
   版本（包括比当前代码更新的数据库版本）。发现不一致或缺失文件时返回非 0 并说明原因；
   一致时 `verify` 打印 `OK` 并返回 0。
6. **旧库兼容**：旧版三列 `schema_migrations` 数据库可被 `status`、`verify`、`up` 正常
   读取；`up` 可以以向后兼容的方式升级元数据并保留全部旧行（`version`、`name`、
   `applied_at` 不变）。

## 仓库内容

- `examples/migrations/`：示例迁移目录；
- `tools/make_legacy_db.py`：生成本地旧版元数据数据库的辅助脚本；
- `tests/`：基础测试（单进程正常应用、状态、校验、非法目录）。

运行测试：

```bash
python -m unittest discover -s tests -v
```
