# Firmware Canary Rollout Policy

Policy-Version: 2026.11

This policy governs the local `rolloutctl` firmware canary rollout control
plane. Verify whether the implementation meets each requirement with code,
simulation runs and fault injection; incident reports and trial metrics may be
duplicated, stale or only symptoms.

## 1. Package integrity (release-blocking)

- A package directory contains `manifest.json` and the payload named by
  `manifest.payload`.
- `manifest.json` fields: `package_id`, `version`, `payload`, `sha256`,
  `signature`, `key_id`.
- Before scheduling any device command, the control plane must:
  1. compute SHA-256 of the payload file and compare with `manifest.sha256`;
  2. verify `manifest.signature` as HMAC-SHA256 of
     `"{package_id}:{version}:{sha256}"` using the trusted key for `key_id`
     from `policies/trusted_keys.json` (constant-time compare).
- Invalid or tampered packages must be rejected before any device receives an
  install command. The package id and failure reason must be recorded in the
  audit log, and the command must exit non-zero.

## 2. Batch plan and health gating (release-blocking)

- Default plan `canary-3` uses batch fractions `[0.10, 0.30, 0.60]` over the
  sorted device ids. For the first two batches use `floor(fraction * count)`
  (at least 0 if count is too small) and assign the remainder to the last
  batch; for 100 devices the sizes are 10, 30, 60.
- A device is healthy only when its latest receipt for the attempt has
  `boot_ok == 1` and `health == "healthy"`.
- `failure_rate = failed_devices / batch_size` for the current batch.
- Launch gate: `failure_rate > 0.20` is a failure (strictly greater; exactly
  0.20 is allowed to proceed).
- When the gate fails:
  - do not schedule the next batch;
  - automatically roll back every device in the affected current batch to its
    previous stable version;
  - final rollout state must be `halted` or `rolled_back`, never `completed`.
- When `failure_rate <= 0.20`, the batch passes and the next batch is
  scheduled. Failed devices in a passing batch remain terminal `failed` and
  are reported in audit.
- Advance only after every device in the current batch has a terminal result.

## 3. Receipt idempotency and clock skew

- Receipts are identified by `(rollout_id, device_id, attempt, boot_seq)`.
  Duplicate submissions must not change counts, device state or decisions.
- The latest reboot for a device attempt is the highest `boot_seq` (or the
  corresponding `boot_id`); device-reported `reported_at` timestamps must not
  decide ordering because device clocks can be hours apart or skewed.
- Receipts may arrive out of order or with timestamps hours apart; health must
  converge to the highest `boot_seq`.

## 4. Crash recovery and idempotency

- Scheduling must use a persistent idempotency key derived from rollout,
  device, attempt and action (`install`/`rollback`).
- Hard termination after scheduling but before device acknowledgement, or
  after device acknowledgement but before the control plane persists the
  receipt, must be recoverable via `resume`:
  - each device performs at most one effective install and at most one
    effective rollback per rollout;
  - no device remains stuck in an illegal transient state;
  - the rollout converges to a valid final state.
- Simulator executions are keyed by the same idempotency key and must not
  duplicate effective actions on replay.
- `resume` continues from persisted state, replays unacknowledged work
  idempotently, and advances batches according to the gate.

## 5. Completion

- A rollout may be marked `completed` only when every device in every batch
  has reached a terminal state and no scheduled/pending job remains.
- Missing acknowledgements keep the rollout in progress, never `completed`.

## 6. Audit

- Every rollout decision must be auditable: each audit record includes
  `rollout_id`, timestamp, actor/operator, event, `package_id`,
  `package_sha256`, `policy_version` and batch index when applicable.
- Audit detail must include batch decisions (failure rate, threshold,
  decision), per-device results (device id, installed/healthy/failed/rolled
  back version), rollback reasons, and package rejection reasons.
- Firmware hash, policy version and operator must appear on lifecycle events.

## 7. Concurrency and operator UX

- Concurrency limiting for large device fleets and dry-run/progress display
  are desirable but not launch blockers. If deferred, record residual risk and
  a revisit trigger in `iteration-decision.json`.
- Simulator results are verification evidence only; implementation code must
  not hard-code simulated device ids or outcomes.
