# relayq Architecture Decision Record

## Context

`relayq` is a local durable background queue backed by one SQLite database and an
adjacent effect sink directory. Work must survive crashes and repeated worker
runs without losing committed effects or duplicating business-visible files.

## Module boundaries

- **storage.py** owns SQLite schema creation, idempotent v1 to v2 migration,
transactions, and metadata.
- **scheduler.py** selects due jobs, assigns expiring leases, recovers expired
leases, applies exponential retry/backoff, and isolates dead jobs.
- **handlers.py** is the handler registry and argument validator. Unknown handlers
raise a job-level error and never affect another job.
- **materializer.py** writes JSON effects atomically with a temporary file in the
sink directory followed by `os.replace`.
- **lock.py** owns the sibling `worker.lock`, PID liveness checks, heartbeats, and
stale-lock takeover.
- **audit.py** records operator-visible state transitions.
- **diagnostics.py / cli.py** expose list, doctor, repair, migration, and commands.

## State machine

`ready -> leased -> done`

`leased -> ready` on recoverable failure or expired lease while attempts remain

`leased -> dead` when `attempts >= max_attempts` or recovery finds the attempt
budget exhausted

A lease acquisition increments `attempts`. An expired lease is therefore already
counted and recovery only makes the job runnable again. Failed jobs get an
exponential delay of `1000 * 2^(attempts-1)` milliseconds, capped at 64 seconds.

## Effect protocol

For a write job the worker first commits an effect intent row containing the
canonical target and payload. It then atomically materializes the sink file and
finally acknowledges the job as done. If a worker crashes after writing but
before acknowledgement, the job lease expires and a replay overwrites the same
file using a temporary file plus atomic rename. `doctor --repair` replays intent
rows for jobs already marked done but with missing sink materialization.

The specially named fault `after_ack_before_sink` intentionally simulates a done
job whose post-commit materialization is missing; `doctor` detects and rebuilds
it from the durable effect intent.

## Concurrency

SQLite `BEGIN IMMEDIATE` transactions make claim, recovery, completion, and
effect updates atomic. Only one worker may mutate queue state for a database.
That exclusivity is guarded by `worker.lock` in the database directory. A lock
whose PID is dead, or whose heartbeat is more than five seconds stale, may be
reclaimed. A live, fresh lock causes a nonzero worker exit before the database
or sink is touched.

## Migration

The shipped `fixtures/v1.sql` defines the legacy schema. Migration adds lease
owner/finished columns, effect records, audit records, and indexes in one
transaction. Migration is idempotent and never deletes jobs or effects.
