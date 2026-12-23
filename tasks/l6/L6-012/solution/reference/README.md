# lifecycle

Offline SDK release lifecycle planner, validator, and stateful migration runner.
Only the Python 3 standard library is used.

## Commands

```bash
python -m lifecycle plan --surface surface.json --policy policy.json --out roadmap.json
python -m lifecycle validate --roadmap roadmap.json --surface surface.json --policy policy.json
python -m lifecycle migrate --roadmap roadmap.json --usage usage.json --target 3.0 --state migration_state.json --out migration.json
```

## Plan

The planner parses MAJOR.MINOR versions, marks release compatibility, validates symbol replacements and lifecycle dependencies, and performs deterministic constrained backtracking. Outputs include per-release changes, breaking counts, EOL mappings, and a summary.

## Validate

Recomputes release coverage, compatibility, deprecation gaps, major-only breaking actions, capacities, replacement timing, and EOL mappings. Prints `VALID` on success.

## Migrate

Advances exactly one unprocessed milestone at a time up to `--target`. State is stored in `--state`; repeated calls for the current completed milestone are idempotent. Rename steps follow the replacement chain, while signature breaks are marked for manual review.

Example inputs are under `examples/`.
