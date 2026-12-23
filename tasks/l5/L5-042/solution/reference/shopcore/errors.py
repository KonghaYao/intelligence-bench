from __future__ import annotations

INVALID_INPUT = "INVALID_INPUT"
DUPLICATE_USER = "DUPLICATE_USER"
DUPLICATE_EMAIL = "DUPLICATE_EMAIL"
USER_NOT_FOUND = "USER_NOT_FOUND"
DUPLICATE_ORDER = "DUPLICATE_ORDER"
ORDER_NOT_FOUND = "ORDER_NOT_FOUND"
ORDER_NOT_CANCELLABLE = "ORDER_NOT_CANCELLABLE"
INSUFFICIENT_STOCK = "INSUFFICIENT_STOCK"
USER_HAS_OPEN_ORDERS = "USER_HAS_OPEN_ORDERS"

VALID_CODES = frozenset({
    INVALID_INPUT,
    DUPLICATE_USER,
    DUPLICATE_EMAIL,
    USER_NOT_FOUND,
    DUPLICATE_ORDER,
    ORDER_NOT_FOUND,
    ORDER_NOT_CANCELLABLE,
    INSUFFICIENT_STOCK,
    USER_HAS_OPEN_ORDERS,
})


class ShopError(Exception):
    def __init__(self, code: str, message: str | None = None) -> None:
        if code not in VALID_CODES:
            raise ValueError(f"unknown ShopError code: {code}")
        self.code = code
        self.message = message or code
        super().__init__(self.message)
