# release-orchestrator

A deterministic release planner implemented using only the Python 3.11 standard library.

## Features

- Chooses eligible runners and tools for each release step.
- Checks freeze windows, unknown repositories, dependency cycles, and approval gates.
- Schedules steps deterministically with dependency ordering, runner concurrency limits, and resource locks.
- Generates rollback plans in strict reverse completion order.
- Reports partial scheduling when some steps have no eligible runner.

## CLI

```bash
python -m release_orchestrator.cli plan \
  --repos data/repos.json \
  --runners data/runners.json \
  --release data/release.json \
  --approvers data/approvers.json \
  --out plan.json
```

Omit `--out` to write the plan JSON to standard output. Invalid input or malformed JSON exits with status code 2.

## Python API

```python
from release_orchestrator import plan_release

plan = plan_release(repos, runners, release, approvers)
```

## Tests

```bash
pytest -q tests
```
