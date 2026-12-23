class Inventory:
    def __init__(self):
        self._stock = {}

    def set_stock(self, sku, qty):
        self._stock[sku] = qty

    def get_stock(self, sku):
        return self._stock.get(sku, 0)

    def adjust(self, sku, delta):
        self._stock[sku] = self._stock.get(sku, 0) + delta
