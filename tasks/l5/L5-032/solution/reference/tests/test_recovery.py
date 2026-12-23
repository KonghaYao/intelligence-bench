import unittest

from ci_recovery import run_recovery


class ScriptedRunner:
    def __init__(self, scripts):
        self.scripts = {stage: list(responses) for stage, responses in scripts.items()}
        self.calls = []

    def __call__(self, stage, attempt):
        sid = stage["id"]
        self.calls.append((sid, attempt))
        queue = self.scripts.get(sid, [])
        if queue:
            return queue.pop(0)
        return {"status": "ok", "artifacts": {}}


def base_workflow(stages, max_retries=1, lock_ttl=60):
    return {
        "pipeline_id": "pipeline-1",
        "max_retries": max_retries,
        "lock_ttl": lock_ttl,
        "stages": stages,
    }


class RecoveryTests(unittest.TestCase):
    def test_minimal_rerun_and_discard_failed_artifacts(self):
        workflow = base_workflow(
            [
                {"id": "build", "needs": [], "priority": 1},
                {"id": "lint", "needs": [], "priority": 2},
                {"id": "test", "needs": ["build"], "priority": 1},
                {"id": "deploy", "needs": ["test"], "priority": 1},
            ]
        )
        previous = {
            "run_id": "old",
            "stages": [
                {"id": "build", "status": "success", "artifacts": {"build": "b1"}},
                {"id": "lint", "status": "success", "artifacts": {"lint": "l1"}},
                {"id": "test", "status": "failed", "artifacts": {"bad": "discard"}},
                {"id": "deploy", "status": "skipped", "artifacts": {}},
            ],
            "locks": {},
        }
        runner = ScriptedRunner(
            {
                "test": [
                    {"status": "transient", "artifacts": {"bad": "discard"}},
                    {"status": "ok", "artifacts": {"test": "t2"}},
                ],
                "deploy": [{"status": "ok", "artifacts": {"deploy": "d1"}}],
            }
        )

        report = run_recovery(workflow, previous, runner)

        called = [stage for stage, _ in runner.calls]
        self.assertNotIn("build", called)
        self.assertNotIn("lint", called)
        self.assertIn("test", called)
        self.assertIn("deploy", called)
        self.assertEqual(set(report["reused"]), {"build", "lint"})
        self.assertEqual(report["status"], "success")
        self.assertEqual(report["artifacts"]["test"], {"test": "t2"})
        self.assertNotIn("bad", report["artifacts"]["test"])

    def test_transient_retry_uses_only_final_artifacts(self):
        workflow = base_workflow(
            [{"id": "test", "needs": [], "priority": 1}], max_retries=1
        )
        previous = {
            "run_id": "old",
            "stages": [{"id": "test", "status": "failed", "artifacts": {}}],
            "locks": {},
        }
        runner = ScriptedRunner(
            {
                "test": [
                    {"status": "transient", "artifacts": {"x": "first"}},
                    {"status": "ok", "artifacts": {"x": "second"}},
                ]
            }
        )

        report = run_recovery(workflow, previous, runner)

        attempts = [e for e in report["executed"] if e["stage"] == "test"]
        self.assertEqual([e["attempt"] for e in attempts], [1, 2])
        self.assertEqual([e["status"] for e in attempts], ["transient", "ok"])
        self.assertEqual(report["artifacts"]["test"], {"x": "second"})
        self.assertEqual(report["status"], "success")

    def test_permanent_failure_skips_downstream_and_keeps_independent_reuse(self):
        workflow = base_workflow(
            [
                {"id": "build", "needs": [], "priority": 1},
                {"id": "lint", "needs": [], "priority": 2},
                {"id": "test", "needs": ["build"], "priority": 1},
                {"id": "deploy", "needs": ["test"], "priority": 1},
            ]
        )
        previous = {
            "run_id": "old",
            "stages": [
                {"id": "build", "status": "failed", "artifacts": {}},
                {"id": "lint", "status": "success", "artifacts": {"lint": "ok"}},
                {"id": "test", "status": "skipped", "artifacts": {}},
                {"id": "deploy", "status": "skipped", "artifacts": {}},
            ],
            "locks": {},
        }
        runner = ScriptedRunner(
            {"build": [{"status": "permanent", "error": "bad"}]}
        )

        report = run_recovery(workflow, previous, runner)

        self.assertIn("build", report["failed"])
        skipped_by_stage = {item["stage"]: item["reason"] for item in report["skipped"]}
        self.assertIn("build", skipped_by_stage["test"])
        self.assertIn("build", skipped_by_stage["deploy"])
        self.assertEqual(report["reused"], ["lint"])
        self.assertEqual(report["status"], "partial")
        self.assertNotIn("test", [stage for stage, _ in runner.calls])
        self.assertNotIn("deploy", [stage for stage, _ in runner.calls])

    def test_stale_previous_lock_is_reclaimed(self):
        workflow = base_workflow(
            [
                {"id": "test", "needs": [], "priority": 1},
                {
                    "id": "deploy",
                    "needs": ["test"],
                    "priority": 1,
                    "exclusive_lock": "deploy-lock",
                },
            ],
            lock_ttl=60,
        )
        previous = {
            "run_id": "old",
            "stages": [
                {"id": "test", "status": "failed", "artifacts": {}},
                {"id": "deploy", "status": "blocked", "artifacts": {}},
            ],
            "locks": {
                "deploy-lock": {"holder": "other-run", "heartbeat_age": 61}
            },
        }
        runner = ScriptedRunner(
            {
                "test": [{"status": "ok", "artifacts": {}}],
                "deploy": [{"status": "ok", "artifacts": {"app": "v1"}}],
            }
        )

        report = run_recovery(workflow, previous, runner)

        self.assertIn("deploy-lock", report["stale_locks_reclaimed"])
        self.assertIn(("deploy", 1), runner.calls)
        self.assertEqual(report["final_stage_status"]["deploy"], "success")
        self.assertEqual(report["status"], "success")

    def test_active_previous_lock_blocks_without_runner_call(self):
        workflow = base_workflow(
            [
                {"id": "test", "needs": [], "priority": 1},
                {
                    "id": "deploy",
                    "needs": ["test"],
                    "priority": 1,
                    "exclusive_lock": "deploy-lock",
                },
            ],
            lock_ttl=60,
        )
        previous = {
            "run_id": "old",
            "stages": [
                {"id": "test", "status": "failed", "artifacts": {}},
                {"id": "deploy", "status": "blocked", "artifacts": {}},
            ],
            "locks": {
                "deploy-lock": {"holder": "other-run", "heartbeat_age": 10}
            },
        }
        runner = ScriptedRunner(
            {"test": [{"status": "ok", "artifacts": {}}]}
        )

        report = run_recovery(workflow, previous, runner)

        self.assertNotIn("deploy", [stage for stage, _ in runner.calls])
        self.assertIn("deploy", report["blocked"])
        self.assertEqual(report["status"], "blocked")

    def test_artifact_conflict_priority_wins(self):
        workflow = base_workflow(
            [
                {"id": "z-lower", "needs": [], "priority": 5},
                {"id": "a-higher", "needs": [], "priority": 1},
            ]
        )
        previous = {"run_id": "old", "stages": [], "locks": {}}
        runner = ScriptedRunner(
            {
                "z-lower": [{"status": "ok", "artifacts": {"shared": "loser"}}],
                "a-higher": [{"status": "ok", "artifacts": {"shared": "winner"}}],
            }
        )

        report = run_recovery(workflow, previous, runner)

        self.assertTrue(report["conflicts"])
        self.assertEqual(report["artifacts"]["a-higher"]["shared"], "winner")
        self.assertNotIn("shared", report["artifacts"]["z-lower"])
        self.assertEqual(report["status"], "success")

    def test_max_retries_is_strict_and_downstream_not_called(self):
        workflow = base_workflow(
            [
                {"id": "test", "needs": [], "priority": 1},
                {"id": "deploy", "needs": ["test"], "priority": 1},
            ],
            max_retries=2,
        )
        previous = {
            "run_id": "old",
            "stages": [
                {"id": "test", "status": "failed", "artifacts": {}},
                {"id": "deploy", "status": "skipped", "artifacts": {}},
            ],
            "locks": {},
        }
        runner = ScriptedRunner(
            {
                "test": [
                    {"status": "transient", "error": "1"},
                    {"status": "transient", "error": "2"},
                    {"status": "transient", "error": "3"},
                ],
                "deploy": [{"status": "ok", "artifacts": {}}],
            }
        )

        report = run_recovery(workflow, previous, runner)

        test_calls = [attempt for stage, attempt in runner.calls if stage == "test"]
        self.assertEqual(test_calls, [1, 2, 3])
        self.assertNotIn("deploy", [stage for stage, _ in runner.calls])
        self.assertEqual(report["final_stage_status"]["test"], "failed")
        self.assertEqual(report["final_stage_status"]["deploy"], "skipped")


if __name__ == "__main__":
    unittest.main()
