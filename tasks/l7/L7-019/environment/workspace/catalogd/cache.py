from __future__ import annotations

import copy
import time


class CacheEntry:
    __slots__ = ("key", "value", "expires_at")

    def __init__(self, key, value, expires_at):
        self.key = key
        self.value = value
        self.expires_at = expires_at


class CatalogCache:
    """List-based TTL cache with defensive deep copies on every hit."""

    def __init__(self, ttl_seconds):
        self.ttl_seconds = float(ttl_seconds)
        self._entries = []
        self.hits = 0
        self.misses = 0

    def _find(self, key):
        for entry in self._entries:
            if entry.key == key:
                return entry
        return None

    def get(self, key):
        entry = self._find(key)
        if entry is None:
            self.misses += 1
            return None
        if time.monotonic() >= entry.expires_at:
            self._entries.remove(entry)
            self.misses += 1
            return None
        self.hits += 1
        return copy.deepcopy(entry.value)

    def set(self, key, value, now=None):
        now = time.monotonic() if now is None else now
        existing = self._find(key)
        if existing is not None:
            existing.value = copy.deepcopy(value)
            existing.expires_at = now + self.ttl_seconds
            return
        self._entries.append(
            CacheEntry(key, copy.deepcopy(value), now + self.ttl_seconds)
        )

    def clear(self):
        self._entries.clear()

    def size(self):
        return len(self._entries)

    def stats(self):
        total = self.hits + self.misses
        return {
            "entries": len(self._entries),
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": (self.hits / total) if total else 0.0,
        }
