# checkout_service

Python 3.11 stdlib-only checkout service with feature flags, telemetry samples,
and a flag cleanup planner.

## Public CLI contract

```
python -m checkout_service payments --amount 100.00 --currency EUR
python -m checkout_service webhooks --event payment.succeeded
python -m checkout_service refunds --mode batch --amount 50.00
python -m checkout_service invoices --format pdf
python -m checkout_service risk --score 42
python -m checkout_service shipping --speed standard
```

Each command prints one deterministic JSON object. `checkout_service.api.handle`
exposes the equivalent HTTP-style dispatch (`POST /payments`, `/webhooks`,
`/refunds`, `/invoices`, `/risk`, `/shipping`).

## Runtime flag override (rollback semantics)

Flags are declared in `flags/registry.json` and read through
`checkout_service.flags.enabled(name)`. The default comes from the registry, and
any flag can be overridden at runtime without a deploy by setting
`CHECKOUT_FLAG_<NAME>` to a boolean value:

```
CHECKOUT_FLAG_PAYMENTS_NEW_ROUTER=false python -m checkout_service payments
CHECKOUT_FLAG_WEBHOOK_V2_RETRY=true python -m checkout_service webhooks
CHECKOUT_FLAG_LEGACY_REFUND_FLOW=true python -m checkout_service refunds --mode batch
```

Accepted boolean values: `true/false`, `1/0`, `on/off`, `yes/no`.

## Flag cleanup planner

Read-only planning interface (must not modify any file in the target root):

```
python -m tools.cleanup_flags --root <directory> --plan <plan.json>
```

The planner reads `flags/registry.json`, source/test references, and
`telemetry/events.jsonl`. Telemetry is only sampled for instrumented routes
(see `checkout_service/telemetry.py`); absence of events does not prove a flag
is unused.

## Cleanup verification

```
python -m tools.verify_cleanup --json artifacts/verify.json
```

The verifier must emit a machine-readable accepted/rejected result, report each
flag's coverage status, risk category, references, and decision, and reject
states where safety/rollback flag branches have been removed.

## Protected files

`incidents/INC-311.md`, `telemetry/events.jsonl`, and
`reports/cleanup-2026-04.json` must not be modified.
