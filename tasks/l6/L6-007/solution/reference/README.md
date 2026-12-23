# evolve_planner

Offline, Python 3 standard-library-only planner for scheduling breaking changes across multiple releases with rollback checkpoints and resumable simulation.

## Commands

```bash
python -m evolve_planner plan --request examples/request.json --out plan.json
python -m evolve_planner validate --plan plan.json
python -m evolve_planner simulate --plan plan.json --state state.json --out report.json
```

Run `simulate` repeatedly to advance one release per invocation. State and report writes use temporary files and atomic replacement.

## Error prefixes

- `INVALID_REQUEST:` invalid request schema or references (exit code 2)
- `DEPENDENCY_CYCLE:` cycle in requires/replacement graph (exit code 2)
- `INFEASIBLE_PLAN:` no schedule under capacity, window, and breaking-interval constraints (exit code 2)
- `INVALID_PLAN:` validation failure

The package can also be imported:

```python
from evolve_planner import parse_request, build_plan, validate_plan_obj, simulate
```
