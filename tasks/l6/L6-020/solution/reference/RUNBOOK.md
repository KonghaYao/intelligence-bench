# relayq Operations Runbook

## Basic use

```
python -m relayq enqueue --db queue.db --job '{"handler":"write","args":{"key":"a","value":1}}'
python -m relayq run --db queue.db --once --sink sink_dir --now 1000
python -m relayq list --db queue.db --json
python -m relayq doctor --db queue.db --json
```

Omit `--once` for continuous polling. In continuous mode the worker refreshes
`worker.lock` while claiming due jobs and sleeping. `--now` is intended for
deterministic tests and freezes queue time for that invocation.

## Diagnosing state

`list --json` reports every job, its status, attempts, lease metadata, last
error, and the effect records. `doctor --json` is read-only: it reports stale
leases, done jobs whose effect files are missing or mismatched, dead jobs, and
schema status. It does not modify the database or sink without `--repair`.

## Lease takeover

A worker writes `<db-directory>/worker.lock` with `pid` and
`heartbeat_at_ms`. If a process dies, the next `run` sees a dead PID and takes
over the lock. A heartbeat older than five seconds is also considered stale.
If the holder is alive and its heartbeat is fresh, a second worker exits with
code 2 before touching queue state or the sink.

Expired job leases are recovered at the start of a run. The attempt was already
counted when the lease was issued; recovery returns the job to `ready` (or
`dead` if the attempt budget is exhausted), and another claim increments the
attempt counter again. Recovery never blocks other ready jobs.

## Fault injection

`RELAYQ_FAULT` supports:

- `after_lease_before_run`: exits after committing a lease.
- `after_write_before_ack`: exits after materializing the sink file but before
  marking the job done.
- `after_ack_before_sink`: marks the job done before materialization, leaving a
  repairable missing effect.

All three cause a nonzero exit. A later run after lease expiry replays the first
two cases; the third is repaired by `doctor --repair`.

## Dead letters

A job reaches `dead` when its attempt count reaches `max_attempts`. Unknown
handlers and invalid write arguments fail only that job and are scheduled with
exponential backoff until dead. Dead jobs remain visible in `list --json`; they
do not block ready jobs. To retry one, inspect `last_error`, fix the cause or
re-enqueue a corrected job. There is intentionally no automatic dead deletion.

## Effect repair

Run:

```
python -m relayq doctor --db queue.db --json
python -m relayq doctor --db queue.db --repair --json
python -m relayq doctor --db queue.db --json
```

The repair pass materializes every missing or mismatched effect using the
stored effect intent and updates the `materialized` marker. It also inserts an
effect record when a done write job predates the effect table. Re-running repair
is idempotent.

## Migration

Given a legacy database created from `fixtures/v1.sql`:

```
python -m relayq migrate --db queue.db
python -m relayq migrate --db queue.db
```

The second invocation is a no-op with respect to jobs and effects. Schema version
is upgraded to 2 (`PRAGMA user_version=2` and `meta.schema_version=2`). New
tasks can then be enqueued and run normally.
