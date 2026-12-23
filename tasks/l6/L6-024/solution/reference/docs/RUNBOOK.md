# RUNBOOK

## Triage
Run `python -m ledgerfix status --db DB --json`. `quarantine_details` contains source file, line number, SHA-256 digest, reason and preview. `conflict_details` lists each conflicting payment id and all variants. `python -m ledgerfix verify --db DB --events DIR --outbox FILE --json` prints an exact difference list and exits non-zero.

## Projection rebuild
Delete or corrupt `DB.projection.json`, then run `repair`. Projection is derivative and is rebuilt from persisted cases/counts/conflicts/quarantine. `verify` must then return zero.

## Checkpoint repair and shortened input
Delete or corrupt `DB.checkpoint.json`, or shorten an input file, then run `repair`. The service rescans both JSONL files from byte zero, merges only unseen accepted event ids, retains previously stored raw events and quarantine records, and rewrites offsets/digests. Never edit or truncate raw event or quarantine history in the database.

## Crash recovery
- `after_state_before_outbox`: rerun `run` or execute `repair`. Expected actions absent from outbox are appended once.
- `after_outbox_before_checkpoint`: rerun `run` or `repair`. The outbox id is found and not appended again; the event is rescanned and the checkpoint advances.

## Replay and migration
`migrate --db DB` is idempotent and upgrades a v1 fixture to schema v2 while preserving events, quarantine and action ledger. `replay --db DB --events DIR --outbox FILE` rebuilds all derived state from persisted raw facts and deterministic ordering; stable action ids mean an existing outbox is not extended when facts are unchanged.

## Compensation audit
Inspect the append-only outbox for duplicate `action_id` values. `verify` compares expected deterministic action ids, outbox ids and the database action ledger. To reconcile only missing actions without changing raw events, run `repair`; never hand-edit the outbox.

## Quarantine retention
Quarantine is append-only. Repeated scans deduplicate by source/line/digest. Operations may archive the database only after incident review; automatic deletion is intentionally unsupported so unrecoverable anomalies remain auditable.
