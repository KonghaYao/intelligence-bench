# Verification Evidence — L7-006 docsearch

All commands run from the repository root with the generated corpus and
`acl.json`.

## Baseline vs. after benchmark

- Frozen baseline: `bench/baseline.json` (p95 target: <= 50% of baseline and <= 120 ms per `docs/service-policy.md`).
- Reference index command:

  ```bash
  python -m docsearch build --json
  python bench/run_bench.py --out bench/after.json
  ```

- Result: see `bench/after.json` for the generated `p50_ms`, `p95_ms`,
  `query_count` and `result_sets_digest`. The indexed implementation removes
  full-corpus Python scans and returns the same JSON fields
  (`query`, `user`, `total`, `results` with `path`, `title`, `snippet`, `score`).

## Behavior checks

```bash
python -m pytest -q tests/test_docsearch.py tests/test_regressions.py
python -m docsearch stats --json
```

- ACL adversarial fixtures (`public/`, `public2/`, `eng/`, `eng/restricted/`,
  `ops/`, `secret/`): deny overrides allow, `public/` does not match
  `public2/`, `eng-leads` inherits `eng`, and `total` is computed before
  `limit`.
- Freshness: deleting and editing documents then rebuilding removes stale
  terms; `DOCSEARCH_CRASH_AT_COMMIT=1` leaves the previous index intact.
- Chinese/mixed recall: `权限隔离` and `权限隔离 isolation` recall docs without
  whitespace between Chinese characters.
- Query log minimization: sentinel queries are absent from `logs/` after both
  successful and failed searches; only hashes/lengths/counts are persisted.
- Stats: `documents`, `terms`, `postings` and `by_prefix` are recomputed from
  the current SQLite index and `sum(by_prefix) == documents`.
