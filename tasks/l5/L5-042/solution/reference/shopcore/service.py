from __future__ import annotations

from typing import Any

from .errors import ShopError


def _is_nonempty_text(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


class ShopService:
    def __init__(self, users: Any, inventory: Any, ledger: Any) -> None:
        self.users = users
        self.inventory = inventory
        self.ledger = ledger

        self._known_skus: set[str] = set()
        self._restocked: dict[str, int] = {}
        self._statuses: dict[str, str] = {}

        raw_orders = self.ledger.list() or []
        for order in raw_orders:
            for item in order.get("items", []) or []:
                sku = item.get("sku")
                if isinstance(sku, str):
                    self._known_skus.add(sku)

    @staticmethod
    def _require_nonempty_text(value: Any, field: str) -> None:
        if not _is_nonempty_text(value):
            raise ShopError("INVALID_INPUT", f"{field} must be a non-empty string")

    @staticmethod
    def _require_sku(value: Any) -> None:
        if not _is_nonempty_text(value):
            raise ShopError("INVALID_INPUT", "sku must be a non-empty string")

    @staticmethod
    def _require_positive_int(value: Any, field: str) -> None:
        if not _is_positive_int(value):
            raise ShopError("INVALID_INPUT", f"{field} must be a positive integer")

    def _stock_value(self, sku: str) -> int:
        value = self.inventory.get_stock(sku)
        return 0 if value is None else value

    def _order_status(self, order: dict[str, Any]) -> str:
        order_id = order.get("order_id")
        if order_id in self._statuses:
            return self._statuses[order_id]
        status = order.get("status")
        if isinstance(status, str):
            return status
        return "open"

    def _open_reserved_for(self, sku: str) -> int:
        total = 0
        for order in self.ledger.list() or []:
            if self._order_status(order) != "open":
                continue
            for item in order.get("items", []) or []:
                if item.get("sku") == sku:
                    total += item.get("qty", 0)
        return total

    def _ensure_tracked(self, sku: str) -> None:
        if sku in self._restocked:
            self._known_skus.add(sku)
            return
        current = self._stock_value(sku)
        reserved = self._open_reserved_for(sku)
        self._restocked[sku] = current + reserved
        self._known_skus.add(sku)

    def create_user(self, user_id: str, email: str, name: str) -> None:
        self._require_nonempty_text(user_id, "user_id")
        self._require_nonempty_text(name, "name")

        if not isinstance(email, str) or "@" not in email or any(ch.isspace() for ch in email):
            raise ShopError("INVALID_INPUT", "email must contain @ and no whitespace")

        if self.users.get(user_id) is not None:
            raise ShopError("DUPLICATE_USER", f"duplicate user_id: {user_id}")

        normalized_email = email.strip().lower()
        for user in self.users.list() or []:
            existing = user.get("email")
            if isinstance(existing, str) and existing.strip().lower() == normalized_email:
                raise ShopError("DUPLICATE_EMAIL", f"duplicate email: {email}")

        self.users.add(user_id, email, name)

    def delete_user(self, user_id: str) -> None:
        self._require_nonempty_text(user_id, "user_id")

        if self.users.get(user_id) is None:
            raise ShopError("USER_NOT_FOUND", f"user not found: {user_id}")

        for order in self.ledger.list() or []:
            if order.get("user_id") == user_id and self._order_status(order) == "open":
                raise ShopError("USER_HAS_OPEN_ORDERS", f"user has open orders: {user_id}")

        if not self.users.delete(user_id):
            raise ShopError("USER_NOT_FOUND", f"user not found: {user_id}")

    def restock(self, sku: str, qty: int) -> None:
        self._require_sku(sku)
        self._require_positive_int(qty, "qty")

        self._ensure_tracked(sku)
        current = self._stock_value(sku)
        self.inventory.set_stock(sku, current + qty)
        self._restocked[sku] += qty

    def _normalize_items(
        self, items: Any
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        if not isinstance(items, list) or len(items) == 0:
            raise ShopError("INVALID_INPUT", "items must be a non-empty array")

        normalized: list[dict[str, Any]] = []
        aggregate: dict[str, int] = {}

        for item in items:
            if not isinstance(item, dict):
                raise ShopError("INVALID_INPUT", "each item must be an object")

            sku = item.get("sku")
            qty = item.get("qty")
            self._require_sku(sku)
            self._require_positive_int(qty, "item.qty")

            normalized.append({"sku": sku, "qty": qty})
            aggregate[sku] = aggregate.get(sku, 0) + qty

        return normalized, aggregate

    def place_order(
        self, order_id: str, user_id: str, items: list[dict[str, Any]]
    ) -> None:
        self._require_nonempty_text(order_id, "order_id")
        self._require_nonempty_text(user_id, "user_id")

        if self.users.get(user_id) is None:
            raise ShopError("USER_NOT_FOUND", f"user not found: {user_id}")

        if self.ledger.get(order_id) is not None or order_id in self._statuses:
            raise ShopError("DUPLICATE_ORDER", f"duplicate order_id: {order_id}")

        normalized_items, aggregate = self._normalize_items(items)

        for sku in aggregate:
            self._ensure_tracked(sku)

        for sku, required in aggregate.items():
            if self._stock_value(sku) < required:
                raise ShopError(
                    "INSUFFICIENT_STOCK",
                    f"insufficient stock for sku {sku}: required {required}",
                )

        applied: list[tuple[str, int]] = []
        try:
            for sku, required in aggregate.items():
                self.inventory.adjust(sku, -required)
                applied.append((sku, required))
            self.ledger.create(
                order_id,
                user_id,
                [{"sku": item["sku"], "qty": item["qty"]} for item in normalized_items],
            )
        except Exception:
            for sku, required in reversed(applied):
                try:
                    self.inventory.adjust(sku, required)
                except Exception:
                    pass
            raise

        self._statuses[order_id] = "open"

    def _aggregate_existing_items(self, items: Any) -> dict[str, int]:
        aggregate: dict[str, int] = {}
        for item in items or []:
            sku = item.get("sku")
            qty = item.get("qty", 0)
            aggregate[sku] = aggregate.get(sku, 0) + qty
        return aggregate

    def cancel_order(self, order_id: str) -> None:
        self._require_nonempty_text(order_id, "order_id")

        order = self.ledger.get(order_id)
        if order is None:
            raise ShopError("ORDER_NOT_FOUND", f"order not found: {order_id}")

        if self._order_status(order) != "open":
            raise ShopError("ORDER_NOT_CANCELLABLE", f"order is not open: {order_id}")

        aggregate = self._aggregate_existing_items(order.get("items", []))
        for sku in aggregate:
            self._ensure_tracked(sku)

        if not self.ledger.cancel(order_id):
            raise ShopError("ORDER_NOT_CANCELLABLE", f"order is not cancellable: {order_id}")

        for sku, qty in aggregate.items():
            self.inventory.adjust(sku, qty)

        self._statuses[order_id] = "cancelled"

    def snapshot(self) -> dict[str, Any]:
        raw_users = self.users.list() or []
        users: list[dict[str, Any]] = []
        for user in raw_users:
            users.append({
                "user_id": user.get("user_id"),
                "email": user.get("email"),
                "name": user.get("name"),
            })
        users.sort(key=lambda item: item["user_id"])

        raw_orders = self.ledger.list() or []
        orders: list[dict[str, Any]] = []
        open_reserved: dict[str, int] = {}
        sku_set: set[str] = set(self._known_skus) | set(self._restocked.keys())

        for order in raw_orders:
            order_items: list[dict[str, Any]] = []
            for item in order.get("items", []) or []:
                clean_item = {"sku": item.get("sku"), "qty": item.get("qty")}
                order_items.append(clean_item)
                sku = clean_item["sku"]
                if isinstance(sku, str):
                    sku_set.add(sku)
                    if self._order_status(order) == "open":
                        open_reserved[sku] = open_reserved.get(sku, 0) + clean_item["qty"]

            orders.append({
                "order_id": order.get("order_id"),
                "user_id": order.get("user_id"),
                "status": self._order_status(order),
                "items": order_items,
            })

        orders.sort(key=lambda item: item["order_id"])

        sorted_skus = sorted(sku_set)
        for sku in sorted_skus:
            self._ensure_tracked(sku)

        stock: dict[str, int] = {}
        invariants: list[dict[str, Any]] = []

        for sku in sorted_skus:
            current = self._stock_value(sku)
            stock[sku] = current
            reserved = open_reserved.get(sku, 0)
            restocked = self._restocked[sku]

            invariants.append({
                "name": f"stock_non_negative:{sku}",
                "passed": bool(current >= 0),
                "detail": f"sku={sku};stock={current}",
            })
            invariants.append({
                "name": f"stock_conservation:{sku}",
                "passed": bool(current + reserved == restocked),
                "detail": (
                    f"sku={sku};stock={current};open_reserved={reserved};"
                    f"restocked={restocked}"
                ),
            })

        return {
            "users": users,
            "stock": stock,
            "orders": orders,
            "invariants": invariants,
        }
