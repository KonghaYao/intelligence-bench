class OrderLedger:
    def __init__(self):
        self._orders = {}

    def create(self, order_id, user_id, items):
        self._orders[order_id] = {
            "order_id": order_id,
            "user_id": user_id,
            "items": [dict(item) for item in items],
            "status": "open",
        }

    def cancel(self, order_id):
        order = self._orders.get(order_id)
        if order is None or order.get("status") != "open":
            return False
        order["status"] = "cancelled"
        return True

    def get(self, order_id):
        order = self._orders.get(order_id)
        return dict(order) if order is not None else None

    def list(self):
        return [dict(order) for order in self._orders.values()]
