import json
import tempfile
import unittest
from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ciplan import policy
from ciplan.cache import compute_cache_key
from ciplan.models import load_jobs
from ciplan.planner import build_plan


class UnitTests(unittest.TestCase):
    def test_cache_key_deterministic_and_sensitive_to_source_hash(self):
        job = {"id": "build", "cache": {"key_inputs": ["source_hash"]}}
        key_one = compute_cache_key(job, {"source_hash": "a1", "deps_hash": "d1"})
        key_two = compute_cache_key(job, {"source_hash": "a1", "deps_hash": "d1"})
        key_three = compute_cache_key(job, {"source_hash": "a2", "deps_hash": "d1"})
        self.assertEqual(key_one, key_two)
        self.assertNotEqual(key_one, key_three)
        self.assertEqual(len(key_one), 16)

    def test_load_jobs_and_build_plan(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "jobs.json"
            path.write_text(
                json.dumps(
                    {
                        "pipeline": "unit",
                        "jobs": [
                            {"id": "b", "suite": "core", "depends_on": ["a"], "duration_sec": 20},
                            {"id": "a", "suite": "core", "depends_on": [], "duration_sec": 10},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            doc = load_jobs(path)
            self.assertEqual([j["id"] for j in doc["jobs"]], ["a", "b"])
            plan = build_plan(doc)
            self.assertEqual(plan["order"], ["a", "b"])
            self.assertEqual(plan["summary"]["job_count"], 2)

    def test_policy_and_timeout_positive(self):
        snapshot = policy.policy_snapshot()
        self.assertGreater(snapshot["max_parallel"], 0)
        self.assertGreater(policy.effective_timeout({"duration_sec": 120}), 0)


if __name__ == "__main__":
    unittest.main()
