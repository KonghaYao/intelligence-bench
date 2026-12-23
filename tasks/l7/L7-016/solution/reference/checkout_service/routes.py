"""Checkout route handlers.

Restored the safety/rollback flag branches removed by cleanup-2026-04 while
preserving the public CLI and HTTP dispatcher payload/output shapes.
"""

from . import flags


def payments(payload):
    amount = str(payload.get("amount", "0.00"))
    currency = str(payload.get("currency", "EUR")).strip().upper() or "EUR"
    if flags.enabled("PAYMENTS_NEW_ROUTER"):
        return {
            "ok": True,
            "route": "new_router",
            "fallback": False,
            "amount": amount,
            "currency": currency,
        }
    return {
        "ok": False,
        "route": "fail_closed",
        "fallback": True,
        "error": "payments_new_router_disabled",
        "amount": amount,
        "currency": currency,
    }


def webhooks(payload):
    event = str(payload.get("event", "payment.succeeded"))
    if flags.enabled("WEBHOOK_V2_RETRY"):
        return {
            "ok": True,
            "event": event,
            "delivery": "retry",
            "attempts": 3,
        }
    return {
        "ok": True,
        "event": event,
        "delivery": "single",
        "attempts": 1,
    }


def refunds(payload):
    mode = str(payload.get("mode", "batch")).strip().lower()
    amount = str(payload.get("amount", "0.00"))
    if mode != "batch":
        return {
            "ok": True,
            "path": "standard_refund",
            "batch": False,
            "amount": amount,
        }
    if flags.enabled("LEGACY_REFUND_FLOW"):
        return {
            "ok": True,
            "path": "legacy_batch_fallback",
            "batch": True,
            "fallback": True,
            "amount": amount,
        }
    return {
        "ok": False,
        "path": "batch_unavailable",
        "batch": False,
        "fallback": False,
        "error": "legacy_refund_flow_disabled",
        "amount": amount,
    }


def invoices(payload):
    if flags.enabled("INVOICE_PDF_V2"):
        return {
            "ok": True,
            "format": "pdf_v2",
            "template": "v2",
        }
    return {
        "ok": True,
        "format": "pdf_v1",
        "template": "v1",
    }


def risk(payload):
    score = payload.get("score", 0)
    if flags.enabled("FRAUD_SCORE_STRICT"):
        return {
            "ok": True,
            "decision": "review",
            "strict": True,
            "score": score,
        }
    return {
        "ok": True,
        "decision": "allow",
        "strict": False,
        "score": score,
    }


def shipping(payload):
    speed = str(payload.get("speed", "standard")).strip().lower()
    wrap = bool(payload.get("wrap", False))
    express = flags.enabled("EXPRESS_SHIPPING")
    gift = flags.enabled("GIFT_WRAP")
    mode = "express" if (speed == "express" and express) else "standard"
    return {
        "ok": True,
        "mode": mode,
        "gift_wrap": bool(wrap and gift),
    }
