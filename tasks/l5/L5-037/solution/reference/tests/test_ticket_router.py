import unittest

from ticket_router import TicketRouter


class TicketRouterTests(unittest.TestCase):
    def make_router(self, *, max_attempts=3, agents=None, tickets=None):
        return TicketRouter(
            {
                "max_dispatch_attempts": max_attempts,
                "agents": agents
                or [
                    {
                        "id": "a1",
                        "skills": ["billing"],
                        "capacity": 2,
                        "online": True,
                    },
                    {
                        "id": "a2",
                        "skills": ["billing"],
                        "capacity": 2,
                        "online": True,
                    },
                ],
                "tickets": tickets
                or [
                    {
                        "id": "t1",
                        "group": "billing",
                        "created_at": 1,
                        "messages": [{"seq": 1, "text": "hello"}],
                        "version": 1,
                        "dispatch_count": 0,
                        "status": "open",
                        "assignee": None,
                    }
                ],
            }
        )

    def test_claim_conflict_and_idempotency(self):
        router = self.make_router()
        first = router.claim("t1", "a1", 1)
        self.assertTrue(first["success"])
        self.assertEqual(first["version"], 2)
        self.assertEqual(first["dispatch_count"], 1)

        second = router.claim("t1", "a2", 2)
        self.assertFalse(second["success"])
        self.assertEqual(second["winner"], "a1")

        again = router.claim("t1", "a1", 2)
        self.assertTrue(again["success"])
        self.assertTrue(again["idempotent"])
        self.assertEqual(router.tickets["t1"]["version"], 2)

    def test_claim_retries_latest_version(self):
        router = self.make_router(
            tickets=[
                {
                    "id": "t1",
                    "group": "billing",
                    "created_at": 1,
                    "messages": [],
                    "version": 5,
                    "dispatch_count": 0,
                    "status": "open",
                    "assignee": None,
                }
            ]
        )
        result = router.claim("t1", "a1", 4)
        self.assertTrue(result["success"])
        self.assertEqual(result["conflict_resolved"], "retried_latest")
        self.assertEqual(router.tickets["t1"]["version"], 6)
        snap = router.snapshot()
        self.assertEqual(snap["conflicts"][0]["type"], "version_mismatch")

    def test_transient_failure_reassigns_and_escalates_at_limit(self):
        router = self.make_router(max_attempts=2)
        router.claim("t1", "a1", 1)
        result = router.report_failure("t1", "a1", "transient", 2)
        self.assertTrue(result["success"])
        self.assertEqual(result["assignee"], "a2")
        self.assertEqual(result["version"], 3)
        self.assertEqual(result["dispatch_count"], 2)

        escalated = router.report_failure("t1", "a2", "transient", 3)
        self.assertTrue(escalated["success"])
        self.assertEqual(escalated["status"], "escalated")
        self.assertIsNone(escalated["assignee"])
        blocked = router.claim("t1", "a1", 4)
        self.assertFalse(blocked["success"])

    def test_transient_failure_can_return_to_same_agent(self):
        router = self.make_router(
            max_attempts=3,
            agents=[
                {
                    "id": "a1",
                    "skills": ["billing"],
                    "capacity": 1,
                    "online": True,
                }
            ],
        )
        router.claim("t1", "a1", 1)
        result = router.report_failure("t1", "a1", "transient", 2)
        self.assertTrue(result["success"])
        self.assertEqual(result["assignee"], "a1")
        self.assertEqual(result["version"], 3)
        self.assertEqual(result["dispatch_count"], 2)

    def test_invalid_failure_and_permanent_failure(self):
        router = self.make_router()
        router.claim("t1", "a1", 1)

        bad_agent = router.report_failure("t1", "a2", "transient", 2)
        self.assertFalse(bad_agent["success"])
        self.assertEqual(router.tickets["t1"]["assignee"], "a1")
        self.assertEqual(router.tickets["t1"]["version"], 2)

        bad_version = router.report_failure("t1", "a1", "transient", 1)
        self.assertFalse(bad_version["success"])
        self.assertEqual(router.tickets["t1"]["version"], 2)

        permanent = router.report_failure("t1", "a1", "permanent", 2)
        self.assertTrue(permanent["success"])
        self.assertEqual(permanent["status"], "escalated")
        self.assertIsNone(permanent["assignee"])
        self.assertGreaterEqual(len(router.snapshot()["conflicts"]), 2)

    def test_agent_offline_reassigns_and_reopens(self):
        tickets = [
            {
                "id": "t1",
                "group": "billing",
                "created_at": 1,
                "messages": [],
                "version": 1,
                "dispatch_count": 1,
                "status": "assigned",
                "assignee": "a1",
            },
            {
                "id": "t2",
                "group": "billing",
                "created_at": 2,
                "messages": [],
                "version": 1,
                "dispatch_count": 2,
                "status": "assigned",
                "assignee": "a1",
            },
        ]
        router = self.make_router(
            max_attempts=3,
            agents=[
                {
                    "id": "a1",
                    "skills": ["billing"],
                    "capacity": 2,
                    "online": True,
                },
                {
                    "id": "a2",
                    "skills": ["billing"],
                    "capacity": 1,
                    "online": True,
                },
            ],
            tickets=tickets,
        )
        results = router.agent_offline("a1")
        self.assertEqual(len(results), 2)
        self.assertEqual(router.tickets["t1"]["assignee"], "a2")
        self.assertIsNone(router.tickets["t2"]["assignee"])
        self.assertEqual(router.tickets["t2"]["status"], "open")

    def test_merge_duplicates_and_idempotency(self):
        tickets = [
            {
                "id": "t1",
                "group": "billing",
                "created_at": 1,
                "messages": [
                    {"seq": 2, "text": "b"},
                    {"seq": 1, "text": "a"},
                ],
                "version": 2,
                "dispatch_count": 1,
                "status": "assigned",
                "assignee": "a1",
            },
            {
                "id": "t2",
                "group": "billing",
                "created_at": 2,
                "messages": [
                    {"seq": 1, "text": "a"},
                    {"seq": 3, "text": "c"},
                ],
                "version": 4,
                "dispatch_count": 1,
                "status": "assigned",
                "assignee": "a2",
            },
        ]
        router = self.make_router(tickets=tickets)
        result = router.merge_duplicates("t2", "t1")
        self.assertTrue(result["success"])
        self.assertEqual(result["canonical_id"], "t1")
        self.assertEqual(router.tickets["t1"]["version"], 3)
        self.assertEqual(router.tickets["t1"]["assignee"], "a1")
        self.assertEqual(router.tickets["t2"]["status"], "merged")
        self.assertEqual(router.tickets["t2"]["merged_into"], "t1")
        self.assertEqual(
            [m["seq"] for m in router.tickets["t1"]["messages"]],
            [1, 2, 3],
        )
        snap = router.snapshot()
        agent_map = {a["id"]: a for a in snap["agents"]}
        self.assertEqual(agent_map["a2"]["active_count"], 0)

        again = router.merge_duplicates("t1", "t2")
        self.assertTrue(again["already_merged"])
        self.assertEqual(router.tickets["t1"]["version"], 3)
        self.assertEqual(len(router.snapshot()["merges"]), 1)


if __name__ == "__main__":
    unittest.main()
