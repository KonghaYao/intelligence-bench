from __future__ import annotations

import tempfile
from pathlib import Path
from types import SimpleNamespace

from buildplane.adapters.clock import SystemClock
from buildplane.api import BuildPlaneAPI
from buildplane.coordinator import Coordinator
from buildplane.gc import GCCollector
from buildplane.observability import EventLogger
from buildplane.queue import SQLiteQueue
from buildplane.scheduler import load_plugin
from buildplane.store import (
    SQLiteDatabase,
    SQLiteObjectStore,
    SQLiteQueueReferenceQuery,
    SQLiteTaskStore,
)
from buildplane.store.migrations import ensure_runtime_schema


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.value = float(start)

    def now(self) -> float:
        return self.value

    def advance(self, delta: float) -> float:
        self.value += float(delta)
        return self.value


def open_runtime(db_path: Path, objects_dir: Path, clock, scheduler: str = "fifo", eviction: str = "lru") -> SimpleNamespace:
    db = SQLiteDatabase(str(db_path))
    ensure_runtime_schema(db)
    tasks = SQLiteTaskStore(db)
    objects = SQLiteObjectStore(db, str(objects_dir))
    queue = SQLiteQueue(db)
    references = SQLiteQueueReferenceQuery(db)
    events = EventLogger(False)
    coordinator = Coordinator(
        tasks,
        objects,
        queue,
        clock,
        load_plugin(scheduler),
        events,
    )
    collector = GCCollector(
        references,
        objects,
        clock,
        load_plugin(eviction),
        events,
    )
    api = BuildPlaneAPI(coordinator, collector, objects, clock)
    return SimpleNamespace(
        db=db,
        tasks=tasks,
        objects=objects,
        queue=queue,
        references=references,
        coordinator=coordinator,
        collector=collector,
        api=api,
        clock=clock,
    )
