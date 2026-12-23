import unittest

from saga_coordinator import execute_saga


class SagaCoordinatorTests(unittest.TestCase):
    def test_all_steps_succeed(self):
        calls = []
        steps = []

        for name in ("reserve", "charge", "ship"):
            def make_step(step_name):
                def action():
                    calls.append(("action", step_name))
                    return {"status": "ok", "payload": step_name + "-payload"}

                def compensate(payload):
                    calls.append(("compensate", step_name, payload))
                    return {"status": "ok"}

                return {
                    "name": step_name,
                    "action": action,
                    "compensate": compensate,
                }

            steps.append(make_step(name))

        result = execute_saga({"saga_id": "s1"}, steps)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["completed_steps"], ["reserve", "charge", "ship"])
        self.assertEqual(calls, [("action", "reserve"), ("action", "charge"), ("action", "ship")])
        self.assertEqual(result["compensations"], [])

    def test_transient_then_success(self):
        step2_calls = []

        def step2_action():
            step2_calls.append(1)
            if len(step2_calls) == 1:
                return {"status": "transient", "error": "temporary"}
            return {"status": "ok", "payload": "p2"}

        steps = [
            {
                "name": "s1",
                "action": lambda: {"status": "ok", "payload": "p1"},
                "compensate": lambda payload: {"status": "ok"},
            },
            {
                "name": "s2",
                "action": step2_action,
                "compensate": lambda payload: {"status": "ok"},
            },
            {
                "name": "s3",
                "action": lambda: {"status": "ok", "payload": "p3"},
                "compensate": lambda payload: {"status": "ok"},
            },
        ]

        result = execute_saga({"saga_id": "s2"}, steps)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(step2_calls), 2)
        self.assertEqual(result["completed_steps"], ["s1", "s2", "s3"])

    def test_permanent_failure_compensates_in_reverse(self):
        compensated = []

        def compensate(name):
            def fn(payload):
                compensated.append(name)
                return {"status": "ok"}

            return fn

        def third_action():
            return {"status": "permanent", "error": "bad"}

        steps = [
            {
                "name": "s1",
                "action": lambda: {"status": "ok", "payload": "p1"},
                "compensate": compensate("s1"),
            },
            {
                "name": "s2",
                "action": lambda: {"status": "ok", "payload": "p2"},
                "compensate": compensate("s2"),
            },
            {
                "name": "s3",
                "action": third_action,
                "compensate": compensate("s3"),
            },
        ]

        result = execute_saga({"saga_id": "s3"}, steps)

        self.assertEqual(result["status"], "compensated")
        self.assertEqual(compensated, ["s2", "s1"])
        self.assertEqual(result["attempts"][-1], {"step": "s3", "attempt": 1, "outcome": "permanent"})

    def test_unknown_committed_true_does_not_repeat_action(self):
        action_calls = []
        later_calls = []
        compensated = []

        def action():
            action_calls.append(1)
            return {"status": "unknown", "token": "t-1"}

        def query(token):
            self.assertEqual(token, "t-1")
            return {"status": "ok", "committed": True, "payload": "committed-payload"}

        steps = [
            {
                "name": "s1",
                "action": action,
                "query": query,
                "compensate": lambda payload: compensated.append(payload) or {"status": "ok"},
            },
            {
                "name": "s2",
                "action": lambda: later_calls.append(1) or {"status": "ok", "payload": "p2"},
                "compensate": lambda payload: {"status": "ok"},
            },
        ]

        result = execute_saga({"saga_id": "s4"}, steps)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(action_calls), 1)
        self.assertEqual(len(later_calls), 1)
        self.assertEqual(compensated, [])
        self.assertIn("s1", result["completed_steps"])
        self.assertEqual(result["queries"][0]["committed"], True)

    def test_unknown_committed_false_then_action_succeeds(self):
        action_calls = []
        query_calls = []

        def action():
            action_calls.append(1)
            if len(action_calls) == 1:
                return {"status": "unknown", "token": "t-2"}
            return {"status": "ok", "payload": "p2"}

        def query(token):
            query_calls.append(token)
            return {"status": "ok", "committed": False}

        steps = [
            {
                "name": "s1",
                "action": action,
                "query": query,
                "compensate": lambda payload: {"status": "ok"},
            }
        ]

        result = execute_saga({"saga_id": "s5"}, steps, max_attempts=2)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(action_calls), 2)
        self.assertEqual(query_calls, ["t-2"])
        self.assertEqual(result["completed_steps"], ["s1"])

    def test_missing_or_failed_query_enters_manual_review_without_compensation(self):
        later_called = []
        compensated = []

        def unknown_action():
            return {"status": "unknown", "token": "t-3"}

        steps = [
            {
                "name": "s1",
                "action": lambda: {"status": "ok", "payload": "p1"},
                "compensate": lambda payload: compensated.append("s1") or {"status": "ok"},
            },
            {
                "name": "s2",
                "action": unknown_action,
                "compensate": lambda payload: compensated.append("s2") or {"status": "ok"},
            },
            {
                "name": "s3",
                "action": lambda: later_called.append(1) or {"status": "ok"},
                "compensate": lambda payload: {"status": "ok"},
            },
        ]

        result = execute_saga({"saga_id": "s6"}, steps)

        self.assertEqual(result["status"], "manual_review")
        self.assertEqual(result["manual_review"]["step"], "s2")
        self.assertEqual(later_called, [])
        self.assertEqual(compensated, [])

    def test_compensation_retry_already_compensated_and_failed_earlier_continue(self):
        events = []

        def comp_s3(payload):
            events.append("s3")
            return {"status": "already_compensated"}

        s2_calls = []

        def comp_s2(payload):
            s2_calls.append(1)
            if len(s2_calls) == 1:
                return {"status": "transient", "error": "temp"}
            return {"status": "ok"}

        def comp_s1(payload):
            events.append("s1")
            return {"status": "permanent", "error": "cannot undo"}

        def failing_action():
            return {"status": "permanent", "error": "nope"}

        steps = [
            {
                "name": "s1",
                "action": lambda: {"status": "ok", "payload": "p1"},
                "compensate": comp_s1,
            },
            {
                "name": "s2",
                "action": lambda: {"status": "ok", "payload": "p2"},
                "compensate": comp_s2,
            },
            {
                "name": "s3",
                "action": lambda: {"status": "ok", "payload": "p3"},
                "compensate": comp_s3,
            },
            {
                "name": "s4",
                "action": failing_action,
                "compensate": lambda payload: {"status": "ok"},
            },
        ]

        result = execute_saga({"saga_id": "s7"}, steps, max_attempts=2)

        self.assertEqual(result["status"], "compensation_failed")
        self.assertEqual(events, ["s3", "s1"])
        self.assertEqual(len(s2_calls), 2)
        self.assertEqual(result["manual_review"]["step"], "s1")
        s3_records = [r for r in result["compensations"] if r["step"] == "s3"]
        self.assertEqual(len(s3_records), 1)

    def test_exceptions_are_retried_and_never_escape(self):
        action_calls = []
        compensation_calls = []

        def raising_action():
            action_calls.append(1)
            raise RuntimeError("boom")

        def raising_compensation(payload):
            compensation_calls.append(1)
            raise ValueError("compensation boom")

        steps = [
            {
                "name": "s1",
                "action": lambda: {"status": "ok", "payload": "p1"},
                "compensate": raising_compensation,
            },
            {
                "name": "s2",
                "action": raising_action,
                "compensate": lambda payload: {"status": "ok"},
            },
        ]

        result = execute_saga({"saga_id": "s8"}, steps, max_attempts=2)

        self.assertEqual(result["status"], "compensation_failed")
        self.assertEqual(len(action_calls), 2)
        self.assertEqual(len(compensation_calls), 2)
        self.assertEqual(result["manual_review"]["step"], "s1")
        s1_records = [r for r in result["compensations"] if r["step"] == "s1"]
        self.assertEqual(len(s1_records), 2)
        self.assertTrue(
            all(r["outcome"] == "transient" for r in s1_records)
        )
        self.assertTrue(all(r["attempt"] <= 2 for r in result["attempts"]))


if __name__ == "__main__":
    unittest.main()
