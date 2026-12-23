# rolloutctl

Local firmware canary rollout control plane (Python 3 + SQLite).

## CLI

```bash
python -m rolloutctl init --db data/rollout.db
python -m rolloutctl seed-devices --db data/rollout.db --count 100 --version 1.0.0
python -m rolloutctl start --db data/rollout.db --rollout-id r1 \
  --package packages/fw-2.3.0 --operator alice --batches 3
python -m rolloutctl simulate-devices --db data/rollout.db --rollout-id r1 --fail-rate 0.0
python -m rolloutctl advance --db data/rollout.db --rollout-id r1
python -m rolloutctl status --db data/rollout.db --rollout-id r1 --json
python -m rolloutctl audit --db data/rollout.db --rollout-id r1 --json
python -m rolloutctl executions --db data/rollout.db --rollout-id r1 --json
python -m rolloutctl receipt --db data/rollout.db --rollout-id r1 --device-id dev-000 \
  --attempt 1 --boot-seq 2 --boot-id b2 --boot-ok 1 --health healthy \
  --reported-at 2026-11-20T08:00:00+00:00
python -m rolloutctl resume --db data/rollout.db --rollout-id r1 --fail-rate 0.0
```

Simulator/fault helpers:

```bash
python -m simulator.fault_tools tamper-package --src packages/fw-2.3.0 \
  --dest /tmp/bad-pkg --mode signature
```

## Fault-injection hooks

- `ROLLOUTCTL_CRASH_AT=after_schedule` exits during `start` after batch 0 is
  scheduled and committed.
- `ROLLOUTCTL_CRASH_AT=after_ack_before_commit` exits during
  `simulate-devices` after simulated devices applied their command but before
  the control plane persists receipts.

Keep these hooks working for crash-recovery tests.

## Tests

```bash
python -m pytest -q tests/
```
