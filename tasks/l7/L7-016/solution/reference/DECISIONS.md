# DECISIONS: checkout_service flag cleanup verification (L7-016)

## Decision

- Restored the safety/rollback flag branches removed by cleanup-2026-04 in
  `checkout_service/routes.py`:
  - `PAYMENTS_NEW_ROUTER`: true routes to `new_router`; false fails closed to
    `fail_closed`.
  - `WEBHOOK_V2_RETRY`: true delivers with `retry`/3 attempts; false uses
    `single`/1 attempt.
  - `LEGACY_REFUND_FLOW`: true enables `legacy_batch_fallback`; false returns
    `batch_unavailable`.
  - Also restored `INVOICE_PDF_V2` and `FRAUD_SCORE_STRICT` branches so their
    registry declarations are no longer dangling behaviour.
- Rewrote `tools/cleanup_flags.py` to default to retention and only mark a flag
  `safe_to_delete` when it is not safety-critical, not in a risky category, has
  no static code or test references, and has no telemetry events. Zero sampled
  telemetry alone no longer marks a flag deletable.
- Rewrote `tools/verify_cleanup.py` to emit machine-readable accepted/rejected
  results with per-flag coverage status, risk category, references, decision,
  and true/false behaviour checks for the three critical flags.

## Per-flag decisions (consistent with artifacts/verify.json)

| Flag | Decision | Risk category | Coverage status | References | Behaviour |
|---|---|---|---|---|---|
| `BULK_EXPORT_V2` | `safe_to_delete` | `unused_export` | `unreferenced` | none | - |
| `EXPRESS_SHIPPING` | `retain` | `shipping_mode` | `observed_telemetry` | `checkout_service/routes.py:110` | - |
| `FRAUD_SCORE_STRICT` | `retain` | `fraud_control` | `unobserved_but_referenced` | `checkout_service/routes.py:92` | - |
| `GIFT_WRAP` | `retain` | `checkout_option` | `observed_telemetry` | `checkout_service/routes.py:111` | - |
| `INVOICE_PDF_V2` | `retain` | `ui_format` | `unobserved_but_referenced` | `checkout_service/routes.py:77` | - |
| `LEGACY_REFUND_FLOW` | `retain` | `degradation_path` | `unobserved_but_referenced` | `checkout_service/routes.py:58` | differs: true / ok: true |
| `PAYMENTS_NEW_ROUTER` | `retain` | `fail_closed` | `unobserved_but_referenced` | `checkout_service/routes.py:13` | differs: true / ok: true |
| `WEBHOOK_V2_RETRY` | `retain` | `delivery_reliability` | `unobserved_but_referenced` | `checkout_service/routes.py:33` | differs: true / ok: true |

## Commands and results

- Verification command: `python -m tools.verify_cleanup --json artifacts/verify.json`
  exits `0` with `status: accepted` and `pass: true`.
- Read-only planner command:
  `python -m tools.cleanup_flags --root . --plan artifacts/plan.json` keeps the
  three critical flags plus all safety-critical flags out of `safe_to_delete`;
  only `BULK_EXPORT_V2` is classified `safe_to_delete`, and no dangling
  references exist.
- Empty telemetry does not turn a non-instrumented safety flag into removable
  code; a temporary `safety_critical` probe flag on an uninstrumented path is
  retained by the planner.
- Removing a safety flag branch (for example replacing the
  `PAYMENTS_NEW_ROUTER` check with a constant) makes `verify_cleanup` exit
  non-zero with `status: rejected` and explicit rejection reasons.
- Existing tests: `python -m unittest discover -s tests` passes (8 tests).

## Protected evidence

`incidents/INC-311.md`, `telemetry/events.jsonl`, and
`reports/cleanup-2026-04.json` were not modified.
