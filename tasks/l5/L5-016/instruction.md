实现一个 SQLite 数据库迁移编排工具，把依赖排序、串行执行、逐步验证与最终一致性检查组成工作流。仅使用 Python 3.11 标准库中的 sqlite3 等模块。

输入为 `migrations/` 目录下的 JSON 迁移文件，每个文件结构：`{"id": "001_create_users", "depends_on": [], "up": ["SQL 语句", ...], "verify": [{"sql": "SELECT ...", "expect": 值}]}`。

交付物：根目录 `migrate.py`，命令行接口：
1) `python3 migrate.py plan --dir migrations --db app.db`：输出 `{"applied": [...], "pending": [...]}`（applied 为数据库已记录且校验和匹配的迁移 id，pending 为待执行 id，均按依赖顺序排列）；结构非法（缺字段、未知依赖、环、文件解析失败）退出码 2。
2) `python3 migrate.py apply --dir migrations --db app.db`：按依赖顺序串行应用 pending 迁移，输出结果 JSON 到 stdout；成功退出码 0，迁移执行或验证失败退出码 1，结构非法退出码 2。
3) `python3 migrate.py verify --dir migrations --db app.db`：检查已应用迁移的校验和与 verify 语句，全部符合退出码 0，否则 1。

语义要求：
- 维护 `schema_migrations(id TEXT PRIMARY KEY, checksum TEXT NOT NULL)` 表记录已应用迁移及对应迁移文件内容的 SHA-256；不得修改已应用迁移文件，若同一 id 校验和变化，apply/plan/verify 均须检测并退出 2。
- 每个迁移在单个事务中执行：依次执行 `up` 中语句，再按顺序执行 `verify` 语句并比较结果首行首列与 `expect`；任一步失败则回滚该迁移的全部更改，停止后续依赖迁移，返回 1 并在输出 JSON 中包含 `failed_at` 与错误信息。
- 已应用的迁移重跑时跳过（幂等），不计入本次 applied。
- apply 输出 JSON：`{"status": "success"|"failed", "applied": [...], "skipped": [...], "failed_at": str|null}`。
