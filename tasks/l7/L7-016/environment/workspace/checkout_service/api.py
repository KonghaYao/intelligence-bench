"""Public HTTP-style dispatcher used by the CLI and tests."""

from . import routes

_ACTIONS = {
    "payments": routes.payments,
    "webhooks": routes.webhooks,
    "refunds": routes.refunds,
    "invoices": routes.invoices,
    "risk": routes.risk,
    "shipping": routes.shipping,
}

_PATHS = {
    "/payments": "payments",
    "/webhooks": "webhooks",
    "/refunds": "refunds",
    "/invoices": "invoices",
    "/risk": "risk",
    "/shipping": "shipping",
    "/health": "health",
}


def dispatch(action, payload=None):
    if action == "health":
        return {"ok": True, "status": "healthy"}
    handler = _ACTIONS.get(action)
    if handler is None:
        return {"ok": False, "error": "unknown_route"}
    return handler(payload or {})


def handle(method, path, payload=None):
    if method.upper() != "POST":
        return {"ok": False, "error": "method_not_allowed"}
    action = _PATHS.get(path)
    if action is None:
        return {"ok": False, "error": "unknown_route"}
    return dispatch(action, payload)
