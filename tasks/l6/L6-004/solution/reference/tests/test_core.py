from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from buildplane.domain.core import InvalidStateTransition, StaleEpoch
from tests.helpers import FakeClock, open_runtime


class CoreFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db_path = root / "state.sqlite3"
        self.objects_dir = root / "objects"
        self.clock = FakeClock(1000.0)
        self.runtime = open_runtime(self.db_path, self.objects_dir, self.clock)

    def tearDown(self) -> None:
        self.runtime.db.close()
        self.tmp.cleanup()

    def test_epoch_fencing_and_single_completion(self) -> None:
        task = self.runtime.coordinator.submit("build", "payload")
        lease_a = self.runtime.coordinator.claim("A", 10.0)
        self.assertIsNotNone(lease_a)
        self.assertEqual(1, lease_a.epoch)

        self.clock.advance(20.0)
        lease_b = self.runtime.coordinator.claim("B", 10.0)
        self.assertIsNotNone(lease_b)
        self.assertEqual(2, lease_b.epoch)

        with self.assertRaises(StaleEpoch):
            self.runtime.coordinator.complete(task.id, 1, "A", result_data=b"old")
        state = self.runtime.coordinator.status(task.id)
        self.assertEqual("leased", state["status"])
        self.assertEqual(2, state["epoch"])

        completed = self.runtime.coordinator.complete(task.id, 2, "B", result_data=b"new")
        self.assertEqual("succeeded", completed.status.value)
        self.assertEqual(1, self.runtime.tasks.count_results(task.id))

    def test_fault_recovery_and_restart(self) -> None:
        task = self.runtime.coordinator.submit("build", "artifact")
        first = self.runtime.api.run_worker_once("A", 5.0, fault="after-write")
        self.assertEqual("crashed", first["status"])
        expected_hash = hashlib.sha256(b"artifact").hexdigest()
        self.assertEqual(expected_hash, first["artifact_hash"])

        self.clock.advance(10.0)
        self.runtime.coordinator.recover()
        self.runtime.db.close()
        self.runtime = open_runtime(self.db_path, self.objects_dir, self.clock)

        second = self.runtime.api.run_worker_once("B", 5.0)
        self.assertEqual("succeeded", second["status"])
        self.assertEqual(expected_hash, second["result_hash"])
        self.assertEqual(1, self.runtime.tasks.count_results(task.id))
        self.assertTrue(self.runtime.objects.exists(expected_hash))

    def test_illegal_transition_rejected(self) -> None:
        task = self.runtime.coordinator.submit("build")
        with self.assertRaises(InvalidStateTransition):
            self.runtime.coordinator.start(task.id, 0, "nobody")


if __name__ == "__main__":
    unittest.main()
