from __future__ import annotations

import random
import sqlite3
import tempfile
import unittest
from pathlib import Path

from buildplane.domain.core import TaskStatus
from buildplane.store import SQLiteDatabase
from buildplane.store.migrations import create_version, migrate_database
from tests.helpers import FakeClock, open_runtime


class MigrationAndGCTests(unittest.TestCase):
    def test_gc_protects_referenced_object(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock(2000.0)
            rt = open_runtime(root / "state.sqlite3", root / "objects", clock)
            try:
                active_hash = rt.objects.put(b"active", clock.now())
                orphan_hash = rt.objects.put(b"orphan", clock.now())
                task = rt.coordinator.submit("build", "x", [active_hash])
                rt.coordinator.claim("A", 30.0)
                clock.advance(1.0)
                result = rt.collector.collect(retention_seconds=0.0)
                self.assertIn(orphan_hash, result["removed"])
                self.assertNotIn(active_hash, result["removed"])
                self.assertTrue(rt.objects.exists(active_hash))
                self.assertFalse(rt.objects.exists(orphan_hash))
                self.assertEqual("leased", rt.coordinator.status(task.id)["status"])
            finally:
                rt.db.close()

    def test_v1_to_v2_idempotent_and_task_continues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = SQLiteDatabase(str(root / "state.sqlite3"))
            create_version(db, 1)
            db.conn.execute(
                """
                INSERT INTO tasks (
                    id, command, payload, status, epoch, lease_owner, lease_expires_at,
                    result_hash, error, created_at, updated_at
                ) VALUES ('old-task', 'build', 'legacy', 'queued', 0, NULL, NULL, NULL, NULL, 10.0, 10.0)
                """
            )
            db.conn.execute(
                "INSERT INTO queue_items (task_id, enqueued_at, available_at) VALUES ('old-task', 10.0, 10.0)"
            )
            first = migrate_database(db)
            self.assertEqual(2, first["to_version"])
            schema_first = db.conn.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
            ).fetchall()
            second = migrate_database(db)
            self.assertEqual([], second["applied"])
            schema_second = db.conn.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
            ).fetchall()
            self.assertEqual([tuple(row) for row in schema_first], [tuple(row) for row in schema_second])
            db.close()

            clock = FakeClock(10.0)
            rt = open_runtime(root / "state.sqlite3", root / "objects", clock)
            try:
                state = rt.coordinator.status("old-task")
                self.assertEqual("queued", state["status"])
                claimed = rt.coordinator.claim("worker", 30.0)
                self.assertIsNotNone(claimed)
                rt.coordinator.complete(claimed.id, claimed.epoch, "worker", result_data=b"legacy")
                self.assertEqual("succeeded", rt.coordinator.status("old-task")["status"])
                self.assertEqual(1, rt.tasks.count_results("old-task"))
            finally:
                rt.db.close()

    def test_plugins_and_stress_ledger_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock(5000.0)
            fifo = open_runtime(root / "fifo.sqlite3", root / "fifo-objects", clock, scheduler="fifo")
            try:
                t1 = fifo.coordinator.submit("one")
                t2 = fifo.coordinator.submit("two")
                selected = fifo.coordinator.claim("w", 30.0)
                self.assertEqual(t1.id, selected.id)
            finally:
                fifo.db.close()

            lifo = open_runtime(root / "lifo.sqlite3", root / "lifo-objects", clock, scheduler="lifo")
            try:
                t1 = lifo.coordinator.submit("one")
                t2 = lifo.coordinator.submit("two")
                selected = lifo.coordinator.claim("w", 30.0)
                self.assertEqual(t2.id, selected.id)
            finally:
                lifo.db.close()

            rt = open_runtime(root / "stress.sqlite3", root / "stress-objects", clock)
            try:
                rng = random.Random(20250308)
                task_ids = []
                for index in range(30):
                    task = rt.coordinator.submit("build", f"artifact-{index}")
                    task_ids.append(task.id)
                crashed_once = set()
                while True:
                    task = rt.coordinator.claim("worker", 5.0)
                    if task is None:
                        break
                    if task.id not in crashed_once and rng.random() < 0.25:
                        crashed_once.add(task.id)
                        rt.coordinator.start(task.id, task.epoch, "worker")
                        rt.coordinator.stage_result(task.id, task.epoch, "worker", task.payload.encode("utf-8"))
                        clock.advance(10.0)
                        rt.coordinator.recover()
                        continue
                    rt.coordinator.start(task.id, task.epoch, "worker")
                    rt.coordinator.complete(task.id, task.epoch, "worker", result_data=task.payload.encode("utf-8"))
                rt.collector.collect(retention_seconds=0.0)
                tasks = rt.coordinator.list_tasks()
                succeeded = [item for item in tasks if item["status"] == TaskStatus.SUCCEEDED.value]
                self.assertEqual(30, len(succeeded))
                for item in succeeded:
                    self.assertEqual(1, rt.tasks.count_results(item["id"]))
                    self.assertTrue(rt.objects.exists(item["result_hash"]))
                referenced = rt.references.protected_hashes(clock.now())
                for object_hash in referenced:
                    self.assertTrue(rt.objects.exists(object_hash))
            finally:
                rt.db.close()


if __name__ == "__main__":
    unittest.main()
