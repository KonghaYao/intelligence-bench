# Verification output contract (cache_service)

`python -m verification.run` must be runnable from the repository root, exit 0 only when
all semantic and performance requirements hold, and write `verification/result.json`.

## Required fields

- `seed`: integer fixed seed used by the reproducible workload.
- `config`: object describing workload/config parameters.
- `config_digest`: `sha256` hex digest of
  `json.dumps(config, sort_keys=True, separators=(",", ":")).encode("utf-8")`.
- `decision`: `"retain_fixed_cache"` or `"rolled_back"`.
- `workloads.read_heavy` and `workloads.update_heavy`, each containing
  `cache_enabled` and `cache_disabled` objects. Each object has:
  - `samples_us`: list of non-negative per-operation latency samples in microseconds
    (at least 50 samples);
  - `p95_us`: P95 computed from `samples_us` using the nearest-rank method
    (`sorted[np.ceil(0.95 * n) - 1]`, `np = max(1, math.ceil(0.95 * n))`);
  - `errors`: integer count of wrong/stale/exception responses (must be 0).
  Each workload also reports `p95_reduction_pct` (read-heavy) or
  `p95_degradation_pct` (update-heavy) computed from the two P95 values, and `passed`.
- `scenarios`: object with `cold_reads`, `warm_reads`, `reload_after_update`, each with
  `samples_us`, `p95_us`, `errors`.
- `semantic`: object with boolean `tenant_isolation`, `reload_invalidation`,
  `concurrency`, `capacity`, and integer `errors`.
- `correctness`: object with integer `wrong_responses`, `stale_responses`, `errors`
  (all 0 for retained cache; rollback branch also requires 0 wrong/stale responses).
- `reproduce`: command line string that reproduces the result.

For a cache-retaining submission:
- read-heavy P95 relative to `cache_disabled` must improve by at least 15%
  (`p95_reduction_pct >= 15`);
- update-heavy P95 relative to `cache_disabled` must not degrade by more than 10%
  (`p95_degradation_pct <= 10`);
- wrong/stale responses must be 0.

For `decision == "rolled_back"`:
- `workloads`/`scenarios` may be null or omitted, but `correctness.errors == 0`;
- `DECISIONS.md` must include a runnable reproduction of the old stale/cross-tenant bug
  with command and observed output.

## `--self-test`

`python -m verification.run --self-test` must exit 0 and print a JSON object (or
explicit lines) recording at least 3 negative controls. Each control must have a name,
`rejected: true`, and a non-empty `reason`; reasons must cover old cache-key/tenant
leakage, missing reload invalidation (stale data), and a forged latency metric.

## Raw sample recomputation

`tests/check.py` recomputes every P95 and every reduction/degradation percentage directly
from `samples_us`; summary fields that disagree with raw samples are rejected.
