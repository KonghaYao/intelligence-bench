# ciplan

`ciplan` is an offline CI job planner and historical replay tool written in Python 3
(standard library only). It reads job definitions from `jobs/`, derives an execution
plan from the current scheduling policy, and replays recorded nightly build events from
`history/` to compare policies on identical workloads.

## Commands

```bash
python -m ciplan plan [--jobs DIR] [--out FILE]
python -m ciplan replay [HISTORY_DIR] [--out FILE]
```

* `plan` defaults to `--jobs jobs` and prints the plan JSON to stdout.
* `replay` defaults to `history/` and prints the replay metrics JSON to stdout.
* `--out FILE` additionally writes the same JSON document to `FILE`.
* `history/` is read-only input data. Replay never writes into it.

## Job definitions (`jobs/*.json`)

Each JSON file contains a pipeline object:

```json
{
  "pipeline": "nightly",
  "jobs": [
    {
      "id": "api-build",
      "suite": "core",
      "depends_on": ["lint"],
      "duration_sec": 220,
      "cache": {
        "enabled": true,
        "key_inputs": ["source_hash", "deps_hash"],
        "restore_sec": 25
      }
    }
  ]
}
```

`plan` output contains `pipeline`, `policy`, sorted `jobs`, `order` (lexicographic
Kahn topological order), `waves`, `schedule` (deterministic start/end times honouring
the policy parallelism and suite caps), and `summary`.

## History layout (`history/`)

* `history/events/*.json` — recorded nightly build events. Each event contains
  `run_id`, `date`, `runner_capacity` and a `jobs` array. Every job records
  `base_duration_sec`, `suite`, `depends_on`, `cache` (enabled/key_inputs/restore_sec),
  the observed `inputs` map (including volatile metadata such as `ci_timestamp`), and
  an optional `failure` (`{"kind": "deterministic"}` or `{"kind": "transient"}`).
* `history/configs/*.json` — historical policy snapshots (evidence only).
* `history/notes/` — previous adjustment notes (evidence only).

Replay applies the *current* policy to every recorded event in chronological order,
keeping a cross-run cache store so that identical declared cache inputs can be reused
in later runs. The replay report includes:

* `runs`, `run_ids`
* `total_wall_seconds`, `mean_wall_seconds`
* `timeouts`, `retries`, `failures`
* `cache_hits`, `cache_misses`, `cache_violations`
* `objective` = `mean_wall_seconds + 20 * timeouts + 5 * retries`

Hard constraints: `failures`, `timeouts` and `cache_violations` must not regress.
`history/` must never be modified.

## Tests

```bash
python -m unittest discover -s tests -v
```
