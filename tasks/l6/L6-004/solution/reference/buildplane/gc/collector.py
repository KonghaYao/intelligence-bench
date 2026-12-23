from __future__ import annotations

from typing import Any, Dict, Optional

from buildplane.domain.core import ObjectMeta
from buildplane.observability.events import EventLogger
from buildplane.ports.interfaces import Clock, EvictionPolicy, ObjectStore, ReferenceQueryPort


class GCCollector:
    def __init__(
        self,
        references: ReferenceQueryPort,
        object_store: ObjectStore,
        clock: Clock,
        eviction: EvictionPolicy,
        events: Optional[EventLogger] = None,
    ) -> None:
        self.references = references
        self.object_store = object_store
        self.clock = clock
        self.eviction = eviction
        self.events = events

    def _emit(self, event: str, **fields: Any) -> None:
        if self.events is not None:
            self.events.emit(event, **fields)

    def collect(self, retention_seconds: float = 0.0, quota_bytes: Optional[int] = None, max_delete: Optional[int] = None) -> Dict[str, Any]:
        now = self.clock.now()
        retention = max(0.0, float(retention_seconds))
        protected = self.references.protected_hashes(now)
        objects = self.object_store.list_objects()
        candidates = []
        for obj in objects:
            if obj.hash in protected:
                continue
            reference_time = max(obj.created_at, obj.last_accessed_at or obj.created_at)
            if now - reference_time >= retention:
                candidates.append(obj)

        ordered = self.eviction.order(candidates)
        if quota_bytes is None:
            victims = list(ordered)
        else:
            total = self.object_store.total_size()
            victims = []
            for obj in ordered:
                if total <= int(quota_bytes):
                    break
                victims.append(obj)
                total -= obj.size

        if max_delete is not None and int(max_delete) >= 0:
            victims = victims[: int(max_delete)]
        removed = []
        for obj in victims:
            if self.object_store.delete(obj.hash):
                removed.append(obj.hash)
        swept = self.object_store.sweep_orphan_files()
        result = {
            "removed": removed,
            "removed_count": len(removed),
            "protected_count": len(protected),
            "candidate_count": len(candidates),
            "orphan_files_removed": swept,
            "now": now,
        }
        self._emit("gc_completed", **result)
        return result
