# ledgerfix

Local offline order-payment reconciliation batch service. Python 3 standard library only.

Run `python -m ledgerfix --help` for CLI usage.

The database is a crash-safe JSON document upgraded by `migrate`; derived `<db>.projection.json` and `<db>.checkpoint.json` files are rebuildable. See `docs/ADR.md` and `docs/RUNBOOK.md`.
