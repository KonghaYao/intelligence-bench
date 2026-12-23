# docflow

`docflow` is a deterministic, standard-library-only document workflow dispatcher.
It schedules OCR, translation, proofreading, summarization, and other workflow steps
across providers while enforcing dependencies, global/provider concurrency, page
quotas, budgets, retries, and fallbacks.

## CLI

```bash
python -m docflow.cli run \
  --workflow data/workflow.json \
  --providers data/providers.json \
  --out out/report.json
```

Omit `--out` to write the JSON report to stdout. Invalid input exits with code 2.

## Python API

```python
from docflow import execute_workflow

report = execute_workflow(workflow, providers, runner=None)
```

`runner` has the signature `runner(provider_id, request) -> dict` and defaults to
`mock_providers.run`. The scheduler uses integer-minute discrete-event simulation,
counts page quota for every attempt, charges the budget only for successful calls,
and records actual overlap to compute `peak_parallel`.

## Tests

```bash
pytest -q tests
```
