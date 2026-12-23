# splitplan

`splitplan` is an offline, standard-library-only planning and gating tool for
incrementally extracting target groups from a monolith into independently
released services.

## CLI

```bash
python -m splitplan plan \
  --snapshot snapshot.json --policy policy.json --out roadmap.json

python -m splitplan validate \
  --roadmap roadmap.json --snapshot snapshot.json --policy policy.json

python -m splitplan advance \
  --roadmap roadmap.json --snapshot snapshot.json --policy policy.json \
  --state state.json --out gate.json
```

`advance` processes the next unfinished release on each invocation. Once all
releases are complete, another invocation idempotently returns the final
recorded gate result. An optional `--release NAME` argument can be used to
inspect or retry a specific already-completed release without changing state.

## Behavior

- Builds a dependency graph between target groups.
- Detects group dependency cycles (`GROUP_CYCLE`).
- Schedules every group into exactly one policy release while respecting
  group-count and LOC budgets and strict/non-strict dependency ordering.
- Produces byte-identical JSON for identical inputs.
- Validates release coverage, group uniqueness, dependency ordering, budgets,
  module lists, gate metadata, and the remaining shared kernel.
- Persists gate checkpoints atomically in the state file.

## Error prefixes

- `INVALID_SNAPSHOT:`
- `INVALID_POLICY:`
- `UNKNOWN_MODULE:`
- `GROUP_CYCLE:`
- `INFEASIBLE_ROADMAP:`
- `INVALID_ROADMAP:`
- `GATE_FAILED:`

`plan` failures use exit code 2 and never create or overwrite the output file.
`validate` prints `VALID` on success. `advance` refuses to modify state when a
gate fails.

## Example

```bash
python -m splitplan plan \
  --snapshot examples/snapshot.json \
  --policy examples/policy.json \
  --out /tmp/roadmap.json

python -m splitplan validate \
  --roadmap /tmp/roadmap.json \
  --snapshot examples/snapshot.json \
  --policy examples/policy.json

python -m splitplan advance \
  --roadmap /tmp/roadmap.json \
  --snapshot examples/snapshot.json \
  --policy examples/policy.json \
  --state /tmp/state.json \
  --out /tmp/gate.json
```
