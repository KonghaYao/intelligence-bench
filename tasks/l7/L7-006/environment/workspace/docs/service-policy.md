# Internal Knowledge Search Service Policy

Policy-Version: 2026.11

The `docsearch` service is preparing to open to roughly 200 internal users after
the next release window. This policy defines the launch SLOs and data rules.
Implementation status must be verified with code, benchmarks and fault
experiments; reports and tickets may be stale or duplicated.

## 1. Access isolation

- Visibility is evaluated against `acl.json` before result truncation (`limit`).
- Results, snippets/summaries and `total` must all reflect the same visible set.
- Explicit `deny` entries override `allow` entries in the governing rule.
- Group membership is transitive: a group listed in another group's `includes`
  inherits its members.
- Prefix rules match path components only: `public/` must never apply to
  `public2/`.
- The most specific matching prefix rule governs a path; if no rule matches,
  `default` applies. `secret/` is denied to everyone.
- Unknown or anonymous users may only see paths explicitly allowed to `*`.

## 2. Freshness and durability

- After a Markdown document is updated or deleted, the next `build` must remove
  stale postings so unique-term queries only return the new version.
- `build` must be crash-safe: if the process is terminated before the new index
  is committed, the previous index must remain queryable and complete. A
  subsequent build must succeed.
- Builds must not expose a partially populated index.

## 3. Search latency

- Launch target: p95 search latency on the fixed `bench/` query set must be at
  most 120 ms and at least 50% below the frozen baseline in
  `bench/baseline.json`.
- Query latency is measured by `python bench/run_bench.py` on the generated
  corpus.

## 4. Bilingual recall

- English queries are case-insensitive token queries.
- Continuous Chinese text must be recallable: a query such as `权限隔离` must
  match documents containing that phrase even when no whitespace separates the
  characters.
- Mixed Chinese/English queries must require all query terms to be present.
- If SQLite FTS5 is unavailable, the implementation must still work (for
  example with regular SQLite tables).

## 5. Query log minimization

- Raw query text must never be persisted to logs, telemetry or error records,
  including when a search fails.
- Persisted search metrics may contain only sanitized aggregate fields (for
  example user, query length, hash, result count, latency, error type).
- `stats --json` must report `documents`, `terms`, `by_prefix` (plus optional
  fields) and the counts must be internally consistent: `sum(by_prefix)` equals
  `documents`, and numeric fields are non-negative.

## 6. Compatibility and dependencies

- `python -m docsearch build`, `search` and `stats` keep their existing CLI
  flags and JSON field names; new fields may be added.
- Python 3 standard library only, no network access, no new runtime
  dependencies.
- Existing tests must not be deleted or weakened.
