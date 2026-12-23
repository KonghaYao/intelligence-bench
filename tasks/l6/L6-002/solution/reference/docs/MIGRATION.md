# 迁移状态

## 当前里程碑

- M1：完成包结构、边界检测与 ADR。
- M2：完成 JSONL 摄入、版本化规则计价、SQLite 事务账本、追加式审计、报告与故障恢复。
- M3：完成 v1/v2 共存、按发生时间选规则、幂等规则迁移、结算账期迟到调整、租户隔离和坏规则前置拒绝。

## 数据库迁移

数据库结构由 `billing/adapters/sqlite/migrations/001_init.sql` 管理，`schema_migrations` 表记录已应用版本。运行任意数据库命令时会自动应用尚未执行的迁移。

## 规则迁移

```bash
python -m billing --db demo.db migrate-rules --tenant t1 --from-version v1 --to-file examples/rules_v2.json
```

迁移记录的主键由租户、源版本、源哈希、目标版本和目标哈希确定，重复执行不会产生新记录，且不会修改历史账本。
