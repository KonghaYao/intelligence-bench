# segstore Operations Runbook

## Diagnose

Run:

    python -m segstore verify --dir <dir> --json

Inspect each error entry for `path`, `first_bad_offset` (also exposed as
`bad_offset`), `affected_sequence_range`, and `reason`. Exit status is non-zero
whenever any segment, sequence, quarantine loss, manifest, or index problem is
present.

Useful inventory command:

    python -m segstore stats --dir <dir> --json

`index.json` is disposable. If verify reports only `index_inconsistency`, run:

    python -m segstore repair --dir <dir>

## Torn tail or interrupted rollover/compaction

Run:

    python -m segstore recover --dir <dir>

The command removes unreferenced segment files and temporary files, truncates
bytes beyond the committed active-segment size, and rebuilds a missing/stale
index when all committed segments parse cleanly. It never renumbers committed
records and never reuses a sequence number.

## Repair from a replica

Replication is an offline directory copy. Before use, validate the replica path
and ensure it contains the corresponding `segments/` file and manifest entry.
Then run:

    python -m segstore repair --dir <dir> --replica <replica-dir>

The repair path scans and CRC-validates the replica segment and checks its
manifest size/digest/sequence metadata before atomically replacing the damaged
segment. Confirm with:

    python -m segstore verify --dir <dir> --json

## Handle an isolated loss interval

If no healthy replica exists, `repair` moves corrupt files into
`<dir>/quarantine/` and writes `report-*.json`. The report records the original
segment path, quarantined path, first bad offset, and lost sequence interval.
Healthy segments remain available. `verify` intentionally continues to report
the quarantine loss until the interval is restored externally or accepted.

After quarantine, writes continue in a new or existing healthy active segment.
Do not delete quarantine reports: they are the authoritative audit record of
the loss interval.

## Compaction and migration

Compaction:

    python -m segstore compact --dir <dir>

If interrupted at any stage, run `recover`, then `verify`. A new generation is
adopted only after its manifest switch; otherwise unreferenced new files are
removed.

V1 migration:

    python -m segstore migrate --dir <dir>

The operation is idempotent. On an already-v2 store it returns
`migrated: false` without rewriting the manifest. On interruption before the
manifest switch, `recover` removes the new unreferenced files and preserves v1.
On interruption after the manifest switch, `recover` rebuilds the index and
removes the old `.s1` files.

## Fault injection for validation

Set one of:

- `SEGSTORE_FAULT=after_rollover_before_manifest`
- `SEGSTORE_FAULT=after_compact_segment_before_manifest`
- `SEGSTORE_FAULT=after_manifest_before_index`

for the relevant `put` or `compact` command. The process exits non-zero. Run
`recover` (and/or `repair`), then `verify`; committed keys and values must be
unchanged, sequences must remain unique, and orphan/temporary files must be
removed or adopted exactly once.
