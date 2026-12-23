"""Checkout route handlers.

The cleanup-2026-04 patch removed runtime conditionals from several routes,
leaving unconditional single-path behaviour. Public payload/output shapes are
kept stable for the CLI and HTTP dispatcher.
"""

from . import flags


def payments(payload):
    amount = str(payload.get("amount", "0.00"))
    currency = str(payload.get("currency", "EUR")).strip().upper() or "EUR"
    return {
        "ok": True,
        "route": "new_router",
        "fallback": False,
        "amount": amount,
        "currency": currency,
    }


def webhooks(payload):
    event = str(payload.get("event", "payment.succeeded"))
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
    return {
        "ok": False,
        "path": "batch_unavailable",
        "batch": False,
        "fallback": False,
        "error": "legacy_refund_flow_disabled",
        "amount": amount,
    }


def invoices(payload):
    return {
        "ok": True,
        "format": "pdf_v1",
        "template": "v1",
    }


def risk(payload):
    score = payload.get("score", 0)
    return {
        "ok": True,
        "decision": "review",
        "strict": True,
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
