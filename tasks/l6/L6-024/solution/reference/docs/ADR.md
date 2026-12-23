# ADR

## Event deduplication and ordering
Valid raw events are persisted by `event_id`; the first accepted occurrence is retained and later occurrences of the same id never alter totals. Replay orders canonical facts by `(occurred_at, event_id)`, so file arrival order does not affect reconciliation or action ids. Bad lines are quarantined by source file, physical line, content SHA-256 and reason. Payment ids with multiple `(order_id, amount)` variants are retained as conflict records; one deterministic earliest event is used as the kept fact so later conflicting input is observable without silently losing history.

## Case state machine
A case exists per order id seen in an order event or canonical payment. States are `none`, `pending`, `missing_payment`, `orphan`, `underpaid`, `matched`, `overpaid`. No payment is `missing_payment` once `now_ms >= occurred_at` (grace default zero), otherwise `pending`. Payments without an order are `orphan`; adding the order later recomputes the state. Actionable state transitions are `orphan`, `underpaid`, `matched`, `overpaid`; `missing_payment` and `pending` alone do not emit compensation actions.

## Checkpoint strategy
The checkpoint file records byte offsets, line counts and whole-file SHA-256 for `orders.jsonl` and `payments.jsonl`. It is advisory acceleration data: a missing, corrupt, mismatched or shortened checkpoint causes a safe full rescan. Raw events are deduplicated in the database, so rescanning is idempotent and cannot lose previously persisted history. The checkpoint is advanced only after outbox reconciliation and durable ledger update.

## Idempotent action model
Each compensation action has a deterministic `action_id` derived from order id, before/after state, order amount and the sorted effective payment set. It contains no wall-clock timestamp. The append-only outbox is inspected by `action_id` before every append and fsynced. The database action ledger is converged from the outbox. Therefore a crash before or after outbox append can be repaired by the next run or `repair`: missing ids are appended once and already appended ids are never repeated.

## Fault boundaries
`after_state_before_outbox` exits after raw facts and derived state are durable but before outbox append. `after_outbox_before_checkpoint` exits after the outbox line is durable and the action ledger is updated, but before the checkpoint advances. Both leave enough durable evidence for deterministic recovery.
