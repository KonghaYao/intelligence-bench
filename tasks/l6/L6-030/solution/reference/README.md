# cachectl v2

cachectl is a local multi-process build cache coordinator implemented with the Python standard library only.

## Commands

- `python -m cachectl run --cache DIR --workspace DIR --spec SPEC.json` runs one cached build. Add `--v1` for legacy path-key mode.
- `python -m cachectl migrate --cache DIR --to 2` migrates a flat v1 tar cache into content-addressed v2 storage while retaining a read-only v1 backup and compatibility index.
- `python -m cachectl verify --cache DIR` checks manifests and object digests, quarantines corrupt objects and invalidates pointers referencing them.
- `python -m cachectl gc --cache DIR` removes expired leases, stale temporary files and unreferenced objects while respecting active leases and reservations.
- `python -m cachectl route --cache DIR show` prints the versioned shard route and recent controller decisions.
- `python -m cachectl route --cache DIR rebalance` resumes an interrupted migration or performs a data-driven split when contention warrants it.
- `python -m cachectl replay --scenario FILE --workdir DIR` launches real parallel builder subprocesses, injects faults, records metrics and writes `DIR/summary.json`.
- `python -m cachectl stats --cache DIR` prints a compact metrics view.

## Storage layout

Objects are immutable files named by SHA-256 under `objects/<prefix>/<digest>`. Manifests are atomic JSON pointers under `shards/<shard-id>/<logical-key>.json` and contain relative output paths, sizes, permission bits and blob digests. Temporary files are never visible as cache entries. `route.json` is a versioned range map and `route_history/` retains old route versions. Leases live under `leases/`, quarantine under `quarantine/`, and metrics under `metrics/events.jsonl`.

## Logical keys and wrapped builds

A key hashes the normalized command, digest of all declared input bytes, toolchain identifier and declared environment. Absolute workspace paths inside command arguments and declared environment values are replaced by `$WORKSPACE`; undeclared environment variables do not participate. On a miss the command runs in an isolated directory populated with declared inputs. Declared outputs are captured, content-addressed, published with a manifest, and then moved into the workspace. On a hit outputs are reconstructed in a sibling staging directory, every object digest is verified, and only then are files atomically installed with their recorded mode bits.

## Concurrency and crash safety

Global locks are never held while executing a build command. Same-key builders use a renewable lease with bounded singleflight waiting; after a timeout an independent builder may proceed. Commits use a short per-key lock, a shared GC guard and a short shard lock. A commit with an expired or superseded token is rejected. Objects and manifests are written to temporary files, fsynced and atomically renamed. Undigested or truncated objects are never accepted as hits.

## Quota governance

When quota pressure is reached, admission is explicitly degraded: hits continue and misses still execute and return successfully, but new cache writes are skipped. Space is reclaimed by evicting entries with low value density, calculated from observed access frequency, rebuild cost and size. Active key and object leases and reservations are respected. Recovery uses a low watermark and hysteresis so admission resumes without restart.

## Runtime sharding

The controller observes lock-wait events, shard occupancy, read latency and disk watermark. Sustained p95 lock wait above the configured threshold, after cooldown and with bounded shard count, triggers an online split. New writes use the new route. Existing pointers are copied, double-read remains available, and the route is switched atomically before old duplicate pointers are cleaned. Stable traffic produces no further splits or moves.

## Replay scenario schema

A scenario is JSON with optional `quota_bytes`, `controller`, and `phases`. A phase may define `builds`, `repeat`/`counts`, `parallel`, `kills`, `quota_changes`, and `actions` (`gc`, `verify`, `migrate`, `rebalance`, `set_quota`, `corrupt`). A build may define `id`, `inputs`/`files`, `outputs`, `size_bytes`, `duration_ms`, `rebuild_cost_ms`, `env`, `toolchain`, `mode` or `executable`. If no command is supplied, replay generates a deterministic local builder command; if a command is supplied it is executed by the wrapper in the isolated build directory.

`summary.json` includes at least `hit_ratio`, `baseline_hit_ratio`, `executions`, `lock_wait_p95_ms`, `shard_share`, `reshard_events`, `eviction_events`, `disk_peak_bytes`, `corruptions_detected` and `migration_resume_count`.
