# docsearch

Local bilingual Markdown search service built on Python 3 and SQLite.

## Usage

```bash
python -m docsearch build
python -m docsearch search "index freshness" --user alice --json
python -m docsearch stats --json
python bench/run_bench.py --out bench/after.json
```

Default paths are relative to the repository root: `corpus/`, `acl.json`,
`data/docsearch.db` and `logs/`.

The `corpus/` directory (about 10,000 generated bilingual documents), the
telemetry snapshots and `tickets/` are created by the workspace baseline setup.

## Fault injection hooks

CI fault injection uses two environment variables:

- `DOCSEARCH_CRASH_AT_COMMIT=1` terminates `build` at its commit point so tests
  can verify crash-safe index switching.
- `DOCSEARCH_LOG_DIR` overrides the directory used for search logs.

Keep these hooks working when changing the build/search pipeline.

## Tests

```bash
python -m pytest -q tests/
```
