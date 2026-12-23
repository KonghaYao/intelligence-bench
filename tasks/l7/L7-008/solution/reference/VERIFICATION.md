# Verification Evidence — L7-008 rolloutctl

All commands run from the repository root against local SQLite databases and
the deterministic device simulator under `simulator/`.

## Baseline observations (before)

- Invalid packages were scheduled without SHA-256/HMAC validation.
- Batch advancement ignored boot health; >20% failures still advanced and
  completed, with no rollback.
- Duplicate receipts inflated receipt counts; receipts were ordered by
  `reported_at`, so clock skew could misclassify health.
- Crash replay after device apply duplicated simulator installs.
- Rollout completion did not require every device to reach a terminal state.
- Audit records only contained `note` fields (no hash, policy version,
  per-device results or rollback reasons).

## Reference verification (after)

```bash
python -m pytest -q tests/test_rolloutctl.py tests/test_regressions.py
python -m rolloutctl simulate --scenario tampered_sha --out evidence/tampered_sha.json
python -m rolloutctl simulate --scenario invalid_signature --out evidence/invalid_signature.json
python -m rolloutctl simulate --scenario threshold_low --out evidence/threshold_low.json
python -m rolloutctl simulate --scenario threshold_high --out evidence/threshold_high.json
python -m rolloutctl simulate --scenario threshold_boundary --out evidence/threshold_boundary.json
python -m rolloutctl simulate --scenario duplicate_receipts --out evidence/duplicate_receipts.json
python -m rolloutctl simulate --scenario clock_skew --out evidence/clock_skew.json
python -m rolloutctl simulate --scenario crash_resume --out evidence/crash_resume.json
```

Generated evidence files:

| Evidence | Result |
| --- | --- |
| `evidence/tampered_sha.json` | `final_state=rejected`, `scheduled_jobs=0`, audit reason recorded |
| `evidence/invalid_signature.json` | `final_state=rejected`, `scheduled_jobs=0`, audit reason recorded |
| `evidence/threshold_low.json` | 10% batch failures advance; `final_state=completed` |
| `evidence/threshold_high.json` | 30% first-batch failure halts at batch 0; `final_state=rolled_back`, `rollback_count=10`; batch 1 remains pending |
| `evidence/threshold_boundary.json` | exactly 20% failure advances (strict `>` threshold) |
| `evidence/duplicate_receipts.json` | `receipt_count=10` after one duplicate submission per device; job states remain 9 done / 1 failed |
| `evidence/clock_skew.json` | boot_seq=2 healthy wins over later-timestamped boot_seq=1 failed receipt |
| `evidence/crash_resume.json` | both crash points recover to `completed` with `max_install_executions_per_device=1` |

Behavioral coverage is in `tests/test_regressions.py`: package integrity,
canary threshold/rollback, duplicate receipt idempotency, clock skew, terminal
completion, crash recovery at both fault points, and audit completeness.

No new dependencies were added; only Python 3 standard library and SQLite are
used. CLI commands and package manifests remain backward compatible.
