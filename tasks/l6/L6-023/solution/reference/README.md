# SchemaGuard

`SchemaGuard` is a local SQLite migration safety tool built with the Python 3 standard library only.

## Quick start

```bash
python -m schemaguard check --db app.db --migrations migrations --json
python -m schemaguard apply --db app.db --migrations migrations --verify-cmd "python verify.py"
python -m schemaguard recover --db app.db --migrations migrations
python -m schemaguard doctor --db app.db --migrations migrations --repair
python -m schemaguard restore --db app.db --migrations migrations --snapshot latest
python -m schemaguard migrate-state --db legacy.db
```

Migration files are SQL files whose stems start with a monotonically increasing numeric version, for example `0001_create_users.sql` or `0002_add_index.sql`.

See `adr/0001-architecture.md` and `RUNBOOK.md` for design and operational details.
