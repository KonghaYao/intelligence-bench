"""Telemetry sampling notes and offline event format.

Only routes listed in ``INSTRUMENTED_ROUTES`` emit flag-evaluation events.
Payment, webhook, refund, invoice, and risk routes are not instrumented, so
absence of events for a flag does not prove the flag is unused.
"""

INSTRUMENTED_ROUTES = ("shipping.quote",)
UNINSTRUMENTED_ROUTES = (
    "payments.charge",
    "webhooks.deliver",
    "refunds.batch",
    "invoices.render",
    "risk.score",
)
