"""Tenant- and generation-aware bounded LRU price cache."""

from __future__ import annotations

import threading
from collections import OrderedDict


class PriceCache:
    def __init__(self, capacity: int = 256) -> None:
        self.capacity = max(1, int(capacity))
        self._data: "OrderedDict[object, int]" = OrderedDict()
        self._lock = threading.RLock()

    def get(self, key: object) -> int | None:
        with self._lock:
            if key not in self._data:
                return None
            self._data.move_to_end(key)
            return self._data[key]

    def set(self, key: object, value: int) -> None:
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
            self._data[key] = int(value)
            while len(self._data) > self.capacity:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def entries(self) -> int:
        with self._lock:
            return len(self._data)
