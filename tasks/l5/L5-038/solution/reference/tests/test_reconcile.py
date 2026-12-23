import unittest

from reconcile_pipeline import reconcile


def make_record(
    event_id,
    account="acct-1",
    amount_minor=100,
    currency="USD",
    status="settled",
    source_ts=10,
):
    return {
        "event_id": event_id,
        "account": account,
        "amount_minor": amount_minor,
        "currency": currency,
        "status": status,
        "source_ts": source_ts,
    }


def ok_response(records, generated_at=100):
    return {
        "status": "ok",
        "records": records,
        "generated_at": generated_at,
    }


class SequenceFetcher:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        response = self.responses[min(self.calls - 1, len(self.responses) - 1)]
        if isinstance(response, Exception):
            raise response
        return response


class ReconcileTests(unittest.TestCase):
    def test_three_sources_match(self):
        records = [make_record("e1"), make_record("e2")]
        calls = {"ledger": 0, "bank": 0, "gateway": 0}

        def fetcher(name):
            def inner():
                calls[name] += 1
                return ok_response([dict(r) for r in records], 10)

            return inner

        policy = {
            "sources": [
                {"name": "ledger", "priority": 1},
                {"name": "bank", "priority": 2},
                {"name": "gateway", "priority": 3},
            ]
        }
        report = reconcile(
            {name: fetcher(name) for name in calls}, policy
        )

        self.assertEqual(calls, {"ledger": 1, "bank": 1, "gateway": 1})
        self.assertEqual(report["status"], "complete")
        self.assertEqual(
            {item["event_id"] for item in report["matched"]},
            {"e1", "e2"},
        )
        self.assertEqual(report["repair_tasks"], [])

    def test_retry_then_success_does_not_use_fallback(self):
        primary = SequenceFetcher(
            [
                {"status": "error", "retryable": True, "error": "temp"},
                ok_response([make_record("e1")]),
            ]
        )
        fallback_calls = []

        def fallback():
            fallback_calls.append(1)
            return ok_response([make_record("e1")])

        policy = {
            "sources": [
                {
                    "name": "primary",
                    "priority": 1,
                    "fallback": "backup",
                }
            ]
        }
        report = reconcile(
            {"primary": primary, "backup": fallback}, policy
        )

        self.assertEqual(report["sources"]["primary"]["attempts"], 2)
        self.assertEqual(report["sources"]["primary"]["status"], "ok")
        self.assertNotIn("backup", report["sources"])
        self.assertEqual(fallback_calls, [])

    def test_permanent_error_uses_fallback(self):
        primary = SequenceFetcher(
            [{"status": "error", "retryable": False, "error": "bad"}]
        )
        fallback = SequenceFetcher([ok_response([make_record("e1")])])
        other = SequenceFetcher([ok_response([make_record("e1")], 20)])

        policy = {
            "sources": [
                {
                    "name": "primary",
                    "priority": 1,
                    "fallback": "backup",
                },
                {"name": "other", "priority": 2},
            ]
        }
        report = reconcile(
            {"primary": primary, "backup": fallback, "other": other},
            policy,
        )

        self.assertEqual(primary.calls, 1)
        self.assertEqual(fallback.calls, 1)
        self.assertEqual(report["sources"]["primary"]["status"], "degraded")
        self.assertEqual(
            report["sources"]["backup"]["status"], "fallback_used"
        )
        self.assertEqual(
            report["sources"]["backup"]["fallback_for"], "primary"
        )
        self.assertEqual(len(report["matched"]), 1)
        self.assertEqual(report["matched"][0]["event_id"], "e1")
        self.assertEqual(report["status"], "complete")

    def test_retry_exhaustion_and_both_sources_fail(self):
        primary = SequenceFetcher(
            [
                {"status": "error", "retryable": True, "error": "temp"},
                {"status": "error", "retryable": True, "error": "temp"},
                {"status": "error", "retryable": True, "error": "temp"},
            ]
        )
        backup = SequenceFetcher(
            [
                {"status": "error", "retryable": True, "error": "temp"},
                {"status": "error", "retryable": True, "error": "temp"},
                {"status": "error", "retryable": True, "error": "temp"},
            ]
        )
        policy = {
            "sources": [
                {
                    "name": "primary",
                    "priority": 1,
                    "fallback": "backup",
                }
            ]
        }
        report = reconcile(
            {"primary": primary, "backup": backup}, policy, max_attempts=2
        )

        self.assertEqual(primary.calls, 2)
        self.assertEqual(backup.calls, 2)
        self.assertEqual(
            report["sources"]["primary"]["status"], "unavailable"
        )
        self.assertEqual(report["status"], "partial")

    def test_duplicate_folding_and_quarantine(self):
        duplicate_record = make_record("clean")
        conflict_a = make_record("bad", amount_minor=100)
        conflict_b = make_record("bad", amount_minor=200)

        def ledger():
            return ok_response(
                [duplicate_record, dict(duplicate_record), conflict_a, conflict_b]
            )

        policy = {"sources": [{"name": "ledger", "priority": 1}]}
        report = reconcile({"ledger": ledger}, policy)

        self.assertEqual(len(report["matched"]), 0)
        self.assertEqual(len(report["only_in"]), 1)
        self.assertEqual(report["only_in"][0]["event_id"], "clean")
        self.assertEqual(len(report["quarantined"]), 1)
        self.assertEqual(report["quarantined"][0]["event_id"], "bad")
        self.assertEqual(
            report["quarantined"][0]["source"], "ledger"
        )
        self.assertTrue(
            any(
                task["reason"] == "duplicate_conflict"
                for task in report["repair_tasks"]
            )
        )
        self.assertEqual(report["status"], "partial")

    def test_conflict_auto_resolution_and_stale_authority(self):
        def ledger_auto():
            return ok_response(
                [make_record("auto", amount_minor=100, source_ts=20)]
            )

        def bank_auto():
            return ok_response(
                [make_record("auto", amount_minor=200, source_ts=10)]
            )

        policy = {
            "sources": [
                {"name": "ledger", "priority": 1},
                {"name": "bank", "priority": 2},
            ]
        }
        report = reconcile(
            {"ledger": ledger_auto, "bank": bank_auto}, policy
        )

        self.assertEqual(len(report["auto_resolved"]), 1)
        self.assertEqual(
            report["auto_resolved"][0]["source"], "ledger"
        )
        self.assertEqual(report["status"], "complete")

        def stale_ledger():
            return ok_response(
                [make_record("stale", amount_minor=100, source_ts=5)]
            )

        def newer_bank():
            return ok_response(
                [make_record("stale", amount_minor=200, source_ts=30)]
            )

        report = reconcile(
            {"ledger": stale_ledger, "bank": newer_bank}, policy
        )
        self.assertEqual(len(report["unresolved_conflicts"]), 1)
        self.assertEqual(report["status"], "partial")
        self.assertTrue(
            any(
                task["reason"] == "stale_authoritative_source"
                for task in report["repair_tasks"]
            )
        )

    def test_shared_fallback_fetched_once_and_report_is_stable(self):
        def fail():
            return {"status": "error", "retryable": False, "error": "down"}

        fallback_calls = []

        def shared_fallback():
            fallback_calls.append(1)
            return ok_response([make_record("e1")], 50)

        policy = {
            "sources": [
                {
                    "name": "first",
                    "priority": 1,
                    "fallback": "backup",
                },
                {
                    "name": "second",
                    "priority": 2,
                    "fallback": "backup",
                },
            ]
        }
        fetchers = {
            "first": fail,
            "second": fail,
            "backup": shared_fallback,
        }

        first_report = reconcile(fetchers, policy)
        second_report = reconcile(fetchers, policy)

        self.assertEqual(len(fallback_calls), 1)
        self.assertEqual(first_report, second_report)
        self.assertEqual(
            first_report["sources"]["backup"]["fallback_for"],
            ["first", "second"],
        )


if __name__ == "__main__":
    unittest.main()
