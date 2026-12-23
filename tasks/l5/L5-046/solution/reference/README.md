# migration_accept

Python 3.11 标准库实现的 SQLite 迁移校验与原子执行工具。

```bash
python -m migration_accept apply \
  --manifest migrations/manifest.json \
  --expected migrations/expected_schema.json \
  --invariants migrations/invariants.json \
  --db out/final.sqlite \
  --report out/report.json
```

退出码：0 表示全部通过；1 表示存在阻断问题或执行/校验失败，并写出报告；2 表示输入非法，不写输出文件。
