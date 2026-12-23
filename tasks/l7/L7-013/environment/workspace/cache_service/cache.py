"""In-process price cache introduced by the 2026-03 optimization."""

from __future__ import annotations


class PriceCache:
    """Simple in-process cache used by PricingService.

    The 2026-03 optimization used a plain dictionary keyed by SKU.
    """

    def __init__(self, capacity: int = 256) -> None:
        self.capacity = int(capacity)
        self._data: dict[object, int] = {}

    def get(self, key: object) -> int | None:
        return self._data.get(key)

    def set(self, key: object, value: int) -> None:
        self._data[key] = value

    def clear(self) -> None:
        self._data.clear()

    def entries(self) -> int:
        return len(self._data)
