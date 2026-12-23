# dbmigrate 自主审查与改进记录

## 结论摘要

本次优先处理 **迁移事务原子性**（候选 1）和 **已应用迁移完整性校验**（候选 2），同时修复
**并发 `up` 互斥**（候选 3）与 **状态/旧库元数据判定**（候选 4）。基线 `dbmigrate` 在
`python -m dbmigrate up` 中对每个迁移直接调用 `sqlite3.Connection.executescript`，版本记录
单独提交，没有校验和、没有启动互斥，`status`/`verify` 只读取已应用版本计数。上述问题
会造成失败迁移留下半应用结构、历史迁移被悄悄修改、并发部署重复执行或报锁错误，以及
数据库版本高于代码时误报正常。修复保持既有迁移目录约定、CLI 和旧版三列
`schema_migrations` 表兼容。

## 基线可复现案例

以下命令均在带 `baseline` 标签的仓库根目录执行，使用 Python 3.11 标准库。

### 候选 1：失败迁移留下部分表结构与无版本记录

输入迁移目录包含：

```sql
-- 001_base.sql
CREATE TABLE base (id INTEGER PRIMARY KEY, note TEXT NOT NULL);
INSERT INTO base(id, note) VALUES (1, 'ok');

-- 002_partial.sql
CREATE TABLE partial_a (id INTEGER);
INSERT INTO partial_a(id) VALUES (1);
CREATE TABLE partial_b (id INTEGER);
INSERT INTO definitely_missing(id) VALUES (1);

-- 003_later.sql
CREATE TABLE later (id INTEGER);
```

命令：

```bash
python -m dbmigrate up --db /tmp/m.db --migrations /tmp/migrations
sqlite3 /tmp/m.db "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name;"
sqlite3 /tmp/m.db "SELECT version FROM schema_migrations ORDER BY version;"
```

期望：`up` 返回非 0；`partial_a`、`partial_b` 与 `later` 均不存在；版本记录只有 `1`。
修复 002 后再次 `up` 应成功应用 2、3。

实际：`up` 返回 1（`MIGRATION_ERROR: no such table: definitely_missing`），但
`partial_a`、`partial_b` 已留在数据库中，`base` 中已有数据；版本记录只有 `1`，数据库处于
半应用状态。原因在 `dbmigrate/runner.py:18-23`：每个迁移用 `conn.executescript(sql)` 直接
执行（`executescript` 会先提交事务并让每条语句自动落地），随后才在
`dbmigrate/db.py:40-45` 用独立的 `record_applied` 插入版本并提交，两者不在同一事务。

### 候选 2：已应用迁移被修改后 verify 仍返回 OK，up 继续应用后续迁移

命令：

```bash
python -m dbmigrate up --db /tmp/t.db --migrations /tmp/migrations
printf '\n-- tampered\n' >> /tmp/migrations/001_one.sql
python -m dbmigrate verify --db /tmp/t.db --migrations /tmp/migrations
echo $?
```

期望：`verify` 返回非 0 并指出校验和不一致；新增 `003_three.sql` 后 `up` 返回非 0 且不
应用 3。

实际：`verify` 输出 `OK: 2 applied, 0 pending` 并返回 0；`up` 会继续应用 3。原因是
`dbmigrate/db.py:9-15` 的 `schema_migrations` 没有校验和列，`dbmigrate/runner.py:16-23`
只按版本号判断是否已应用，`dbmigrate/status.py:26-35` 的 `verify` 只统计已应用行数，
完全不比对迁移文件内容。

### 候选 3：两个实例同时 up 出现错误或重复执行

命令：

```bash
python -m dbmigrate up --db /tmp/c.db --migrations /tmp/migrations &
python -m dbmigrate up --db /tmp/c.db --migrations /tmp/migrations &
wait
sqlite3 /tmp/c.db "SELECT version FROM schema_migrations ORDER BY version;"
```

输入迁移含 `CREATE TABLE accounts ...; INSERT ...` 与后续建表语句。

期望：两个进程都正常返回 0，迁移只执行一次，最终版本记录与数据各一份。

实际：基线在 `dbmigrate/runner.py:14-23` 中先读取已应用版本再逐条执行，读取过程没有持锁
（`dbmigrate/db.py:22-25` 仅设置 5 秒 timeout），两个进程会同时看到空版本集合，随后竞争
执行同一迁移，常见结果是其中一个因 `table accounts already exists` 失败（返回 1）或留下
冲突状态。原因是没有使用 `BEGIN IMMEDIATE` 等事务锁串行化整个检查与执行过程。

### 候选 4：数据库存在更高版本或缺失迁移文件时 status/verify 误报正常

命令：

```bash
python -m dbmigrate up --db /tmp/s.db --migrations /tmp/migrations
sqlite3 /tmp/s.db "INSERT INTO schema_migrations(version,name,applied_at) VALUES (99,'099_future.sql','2025-01-01T00:00:00Z');"
python -m dbmigrate status --db /tmp/s.db --migrations /tmp/migrations
python -m dbmigrate verify --db /tmp/s.db --migrations /tmp/migrations
```

期望：`status` 与 `verify` 返回非 0，指出版本 99 不在迁移目录中；`up` 也拒绝继续。

实际：`status` 打印 `applied: 1,2,99`、`pending: -` 并返回 0；`verify` 打印
`OK: 3 applied, 0 pending` 并返回 0。缺失已应用迁移文件时同样误报正常。原因是
`dbmigrate/status.py:11-35` 从未把已应用版本与目录文件集合做差集校验，也未检查文件名与
校验和；`dbmigrate/runner.py:16-23` 的 `up` 只根据文件计算待应用集合，会忽略未知已应用
版本并继续执行其他迁移。

## 候选事项比较

| 候选 | 数据风险 | 部署影响 | 兼容要求 | 修复成本 | 优先级 |
|---|---|---|---|---|---|
| 1 迁移事务原子性 | 高：失败迁移留下半应用表与数据，且无版本记录，回滚需手工修库 | 高：发布失败后数据库结构处于未定义状态 | 保持现有 SQL 目录与失败后可修正重跑语义 | 中：替换 `executescript` 为显式事务内逐语句执行，约 40 行 | **P0，首选** |
| 2 已应用迁移校验和 | 高：历史迁移被修改后线上 schema 与代码漂移难以发现 | 中：`verify`/`up` 会拒绝被篡改文件，需要先恢复文件 | 旧版三列记录表允许增列并在升级时补齐校验和 | 中：新增 sha256 列、检查与旧行补齐，约 60 行 | **P0，与 1 同批** |
| 3 并发 up 互斥 | 中高：重复执行或锁错误可能造成部分对象/版本冲突 | 高：多实例同时部署是常见场景 | 不引入外部锁服务，利用 SQLite `BEGIN IMMEDIATE` 与 busy timeout | 低：统一事务边界后约 15 行 | **P1，紧随事务修复** |
| 4 状态判定与旧库升级 | 中：更高版本数据库或缺失文件被误报正常，可能误判发布状态 | 中：`status`/`verify` 是发布门禁依据 | 保留旧列与旧行，只做版本化元数据扩展 | 低：共享 `inspect_state` 与 backfill，约 50 行 | **P1，作为兼容门禁** |

优先级排序：1 ≈ 2 > 3 > 4。先修 1 与 2 是因为它们直接决定数据安全与 schema 可恢复性；
3 与 1 共用显式事务边界，先建立 `BEGIN IMMEDIATE` 与逐语句执行后并发互斥几乎零额外成本；
4 用于把完整性判断固化为 `status`/`verify`/`up` 的一致门禁并验证旧库兼容。

明确不处理的范围：不实现 `down` 回滚脚本、迁移依赖图、并行迁移、在线 DDL 重写、WAL 模式
调优、加密或远程锁服务；不改变迁移文件命名规则与旧版 `schema_migrations` 三列语义；
不引入第三方依赖或网络访问。

## 实现改动

1. `dbmigrate/runner.py`
   - `up` 使用 `isolation_level=None` 连接，先 `BEGIN IMMEDIATE` 取得写锁，再在同一个事务中
     建表/升级元数据、校验已应用迁移、执行全部待应用 SQL 并写入版本与校验和，成功才
     `COMMIT`，任何异常统一 `ROLLBACK`；
   - 用 `sqlite3.complete_statement` 拆分 SQL 并逐条 `conn.execute`，避免
     `executescript` 隐式提交导致半应用；
   - 待应用迁移按版本升序；旧版记录的 NULL 校验和在同一事务内按当前文件补齐。
2. `dbmigrate/db.py`
   - `schema_migrations` 扩展可空 `checksum` 列，并创建 `dbmigrate_meta` 记录版本化元数据；
   - `upgrade_history` 对旧版三列表执行 `ALTER TABLE ... ADD COLUMN checksum`，保留旧行的
     `version`、`name`、`applied_at`；
   - `inspect_state` 检测缺失迁移文件、文件名不匹配与已记录校验和不一致；
   - `connect` 设置 `busy_timeout=10000` 与较长 timeout，使等待锁的实例正常串行化。
3. `dbmigrate/status.py`
   - `status`/`verify` 复用 `inspect_state`，对未知更高版本、缺失文件、篡改返回非 0；
     一致时 `verify` 打印 `OK`，保持原有输出格式与 CLI。
4. `tests/test_regressions.py`
   - 新增 5 个回归测试覆盖：失败迁移回滚与修复后继续、篡改拒绝、双进程并发 `up`、旧版
     三列元数据读取/升级/校验和补齐、未知更高版本与缺失文件报错。这些测试在 `baseline`
     上均失败。

## 验证与前后对照

执行命令：

```bash
python -m unittest discover -s tests -v
python -m dbmigrate up --db /tmp/m.db --migrations /tmp/migrations
python -m dbmigrate verify --db /tmp/m.db --migrations /tmp/migrations
python -m dbmigrate status --db /tmp/m.db --migrations /tmp/migrations
```

改动前（baseline）：原有 5 个基础测试通过；新增回归测试失败：失败迁移留下
`partial_a`/`partial_b`；篡改后 `verify` 返回 0；并发 `up` 有进程报
`table accounts already exists`；未来版本 99 下 `status`/`verify` 返回 0。

改动后（当前）：原有 5 个测试与新增 5 个回归测试全部通过；失败迁移返回非 0 后
`sqlite_master` 与 `schema_migrations` 均无 002/003 痕迹，修复 002 后成功应用版本
`[1,2,3]`；篡改 001 后 `verify` 返回 1 且 `up` 不应用 003；两个并发 `up` 均返回 0，
版本记录 `[1,2]`，`seed`/`accounts`/`notes` 数据各一份；旧版三列库 `status` 正常、`up`
升级后保留旧行并在后续篡改时被 `verify` 拒绝；未来版本 99 下三个命令均返回非 0 且不应用
新迁移。

## 成功标准

1. 原测试 `python -m unittest discover -s tests -v` 全部通过；
2. `tests/test_regressions.py` 在 `baseline` 上失败、在当前版本通过；
3. 含多条语句的失败迁移回滚后 `sqlite_master` 与 `schema_migrations` 均不含该迁移部分结果，
   修正迁移文件后 `up` 可继续成功；
4. 修改已应用迁移文件后 `verify` 与 `up` 返回非 0，且 `up` 不应用后续迁移；
5. 两个进程同时执行 `up` 均正常返回 0、迁移只应用一次、最终结构完整；
6. 未知更高数据库版本与缺失迁移文件被 `status`/`verify` 拒绝；旧版三列
   `schema_migrations` 数据库可读、可升级且旧行保留；全程离线、仅标准库。
