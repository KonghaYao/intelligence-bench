场景：多个团队提交了 SQLite 迁移脚本，需要在发布前集成排序、校验一致性和依赖、在全新数据库上原子执行，并核对最终 schema 与数据不变量。

工作区 `migrations/manifest.json` 结构：`{scripts: [{id, team, depends_on: [ids], file（相对 migrations 的 sql 路径）, sha256}]}`。`migrations/expected_schema.json` 结构：`{tables: {<table>: {columns: {<col>: {type, notnull, pk}}, indexes: [名称]}}}`，type 取 `TEXT`、`INTEGER`、`REAL`、`BLOB`、`NUMERIC`。`migrations/invariants.json` 为数组，每项 `{name, sql, expect}`，sql 在迁移后的数据库上执行并返回单行单列。

请用 Python 3.11 标准库实现包 `migration_accept`，提供命令 `python -m migration_accept apply --manifest migrations/manifest.json --expected migrations/expected_schema.json --invariants migrations/invariants.json --db out/final.sqlite --report out/report.json`，不得联网与使用第三方库。

规则：
- manifest 结构非法、JSON 解析失败或 SQL 文件不可读：退出码 2，stderr 以 `INVALID_INPUT:` 开头，不写输出文件。
- 阻断问题：重复 id 记 `DUPLICATE_ID`；文件缺失记 `MISSING_SCRIPT`；实际 sha256 与声明不符记 `CHECKSUM_MISMATCH`；依赖不存在记 `UNKNOWN_DEPENDENCY`；依赖成环记 `DEPENDENCY_CYCLE`。出现时退出码 1、只写 report，不创建数据库。
- 排序用 Kahn 算法，每步取字典序最小 id。所有脚本必须整体原子：在单个连接中手动开启事务，逐条执行各脚本内的 SQL 语句；任一语句报错记 `SQL_ERROR` 并回滚全部变更，退出码 1、报告该脚本 id 与错误信息、不留下 `--db` 指定文件。脚本以分号分隔语句且字符串内不含分号的条件可假设成立。
- 全部执行后核对 schema：表集合、每表列集合及 type/notnull/pk、以及索引名称集合（忽略 `sqlite_%` 内部索引）必须与 expected_schema 完全一致，任何差异合并为 `SCHEMA_MISMATCH` 并逐条说明；再按顺序执行 invariants，数值比较允许绝对误差 1e-6，不符记 `INVARIANT_FAILED`。
- 任一阻断问题 accepted 为 false、退出码 1、只写 report 且删除临时/目标数据库；全部通过退出码 0，写出 `--db` 数据库与报告。
- 报告格式：`{accepted, order: [执行或计划顺序], scripts: [{id, status: ok|skipped|failed, error}], invariants: [{name, passed, actual, expected}], issues: [{code, subject, detail}] 按 (code, subject, detail) 升序, summary: {script_count, passed_script_count, issue_count}}`，无时间戳，重复运行字节一致（数据库以同一 SQLite 版本生成可忽略文件字节）。

交付物为 `migration_accept` 包、`__main__.py` 与最少使用说明。
