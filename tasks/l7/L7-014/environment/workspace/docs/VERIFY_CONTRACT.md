# Verification output contract (ledger_import)

## Source identity

The stable source key for a row must identify the source file and row, not just its
content. Recommended key format (used by the reference implementation):

```
<relative_file_path>|<file_sha256>:<line_no>
```

`line_no` is the physical CSV line number (header is line 1) or the 1-based element index
for JSON arrays. Re-importing the same batch must skip rows with an existing source key;
two identical-content rows at different line numbers must both be imported; the same
content in a different file (different name or different file hash) is a new event.

## Batch hash

For a batch directory, collect all regular files sorted by POSIX relative path. For each
file compute its SHA-256 hex digest. The batch hash is:

```
sha256( concat( relpath.encode("utf-8") + b"\0" + file_sha256_hex.encode("ascii") + b"\n" ) )
```

with the files in sorted relative-path order.

## `python -m ledger_import verify --report artifacts/verify.json`

Must exit 0 and write a JSON object with at least:

- `schema_version`: 1
- `decision`: string, e.g. `"source_key_idempotency"` (or a rollback decision that still
  preserves replay idempotency and legitimate duplicate semantics)
- `hash_algorithm`: string describing the batch hash algorithm above
- `batches`: list with one entry per directory under `batches/`:
  - `name`, `path`, `sha256`, `files` (`[{"path": ..., "sha256": ...}]`)
  - `first_import`: `{"input", "imported", "duplicate_skipped", "rejected", "status",
    "db_row_count"}`
  - `second_import`: same fields; second import must have `imported == 0`
  - both imports must satisfy `input == imported + duplicate_skipped + rejected`
- `same_content_scenario`:
  - `batch`: `"same-content"`
  - `legacy_content_hash`: `{"input", "imported", "duplicate_skipped", "rejected",
    "rows", "drops_legitimate_duplicate": true}` reproducing the old strategy dropping
    one of two identical-content rows (imported == 1, rows == 1, input == 2)
  - `submitted`: first import with input == 2, imported == 2, rows == 2
  - `submitted_reimport`: input == 2, imported == 0, duplicate_skipped == 2, rows == 2
  - `cross_file_same_content`: importing a different file with one identical-content row
    gives imported == 1 and rows == 3
- `legacy_db_migration`:
  - `source`: `"legacy_db/ledger-legacy.sqlite"`
  - `rows_before`, `rows_after`, `migrated: true`, `values_preserved: true`
  - `replay_input`, `replay_imported` (must be 0), `replay_duplicate_skipped`
- `invalid_batch`: `batch`, `input`, `imported`, `duplicate_skipped`, `rejected`,
  `conserved: true`
- `fatal_batch`: `status == "failed"`, `db_rows_after == 0`, `no_partial_writes: true`
- `summary`: `{"legacy_policy_dropped_rows": >=1, "submitted_policy_passed": true}`
- `passed`: true

## Legacy DB migration

`legacy_db/ledger-legacy.sqlite` has tables `transactions` (without source columns) and
`import_log(batch_name, file_name, file_sha256, line_no, transaction_id, imported_at)`.
Opening it with the importer must migrate it in place/transactionally, backfill source
keys for existing rows from `import_log`, preserve every existing row value exactly, and
make replaying `batches/legacy-batch` a no-op.
