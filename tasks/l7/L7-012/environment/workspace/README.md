# ledgerloop

Offline Go 1.22 (standard library only) monthly reconciliation CLI. It compares a
payment channel settlement CSV export against the internal ledger export and writes
a deterministic JSON report with differences and summary counts.

## Commands

```bash
go test ./...

go run ./cmd/ledgerloop reconcile \
  --month 2025-01 \
  --settlement testdata/settlement_2025-01.csv \
  --ledger testdata/ledger_2025-01.csv \
  --output /tmp/ledgerloop-report.json

bash scripts/monthly.sh \
  --month 2025-01 \
  --settlement testdata/settlement_2025-01.csv \
  --ledger testdata/ledger_2025-01.csv \
  --output /tmp/ledgerloop-report.json
```

## Repository layout

- `cmd/ledgerloop/` — CLI entry point
- `internal/recon/` — reconciliation implementation and tests
- `testdata/` — sanitized sample settlement/ledger rows
- `docs/contract.md` — authoritative input/output and exit-code contract
- `scripts/monthly.sh` — reproducible monthly entry point
- `archive/` — historical monthly archive (read-only, never written by the tool)
- `HANDOVER.md` — notes left by the previous owner
