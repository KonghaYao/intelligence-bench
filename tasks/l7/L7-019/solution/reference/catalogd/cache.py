from __future__ import annotations

import time
from collections import OrderedDict


class CacheEntry:
    __slots__ = ("key", "payload", "body", "expires_at")

    def __init__(self, key, payload, body, expires_at):
        self.key = key
        self.payload = payload
        self.body = body
        self.expires_at = expires_at


class CatalogCache:
    """Bounded dict LRU cache storing ready-to-send response bytes."""

    def __init__(self, ttl_seconds, max_entries=0):
        self.ttl_seconds = float(ttl_seconds)
        self.max_entries = int(max_entries)
        self._entries = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key):
        entry = self._entries.get(key)
        if entry is None:
            self.misses += 1
            return None
        if time.monotonic() >= entry.expires_at:
            del self._entries[key]
            self.misses += 1
            return None
        self._entries.move_to_end(key)
        self.hits += 1
        return entry

    def set(self, key, payload, body, now=None):
        now = time.monotonic() if now is None else now
        entry = CacheEntry(key, payload, body, now + self.ttl_seconds)
        self._entries[key] = entry
        self._entries.move_to_end(key)
        if self.max_entries > 0:
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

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
