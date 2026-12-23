import copy
import unittest

from doc_merge import merge_edits


def make_document(lines=None, version=1, block_id="b1"):
    if lines is None:
        lines = ["l0", "l1", "l2", "l3", "l4"]
    return {
        "doc_id": "doc-1",
        "blocks": [
            {
                "id": block_id,
                "version": version,
                "lines": list(lines),
            }
        ],
    }


def no_conflict_resolver(conflict):
    raise AssertionError("resolver should not have been called: %r" % (conflict,))


class MergeEditsTests(unittest.TestCase):
    def test_disjoint_stale_edits_are_auto_rebased(self):
        document = make_document()
        edits = [
            {
                "edit_id": "e1",
                "editor": "alice",
                "block_id": "b1",
                "base_version": 1,
                "start": 0,
                "end": 1,
                "lines": ["A", "A2"],
            },
            {
                "edit_id": "e2",
                "editor": "bob",
                "block_id": "b1",
                "base_version": 1,
                "start": 3,
                "end": 4,
                "lines": ["B"],
            },
        ]

        report = merge_edits(document, edits, no_conflict_resolver)

        block = report["final_blocks"][0]
        self.assertEqual(block["version"], 3)
        self.assertEqual(
            block["lines"], ["A", "A2", "l1", "l2", "B", "l4"]
        )
        self.assertEqual([item["edit_id"] for item in report["applied"]], ["e1", "e2"])
        self.assertEqual([item["edit_id"] for item in report["auto_rebased"]], ["e2"])
        self.assertEqual(report["auto_rebased"][0]["rebased_start"], 4)

    def test_overlap_accept_current(self):
        document = make_document(["a", "b", "c", "d", "e"])
        calls = []

        def resolver(conflict):
            calls.append(conflict)
            return {"decision": "accept_current"}

        edits = [
            {
                "edit_id": "e1",
                "editor": "a",
                "block_id": "b1",
                "base_version": 1,
                "start": 1,
                "end": 3,
                "lines": ["B", "C"],
            },
            {
                "edit_id": "e2",
                "editor": "b",
                "block_id": "b1",
                "base_version": 1,
                "start": 2,
                "end": 4,
                "lines": ["X"],
            },
        ]

        report = merge_edits(document, edits, resolver)
        block = report["final_blocks"][0]

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["candidate_lines"], ["a", "b", "X", "e"])
        self.assertEqual(block["lines"], ["a", "B", "C", "d", "e"])
        self.assertEqual(block["version"], 3)
        self.assertEqual(report["resolved_conflicts"][0]["decision"], "accept_current")
        self.assertEqual(report["resolved_conflicts"][0]["resolver_attempts"], 1)

    def test_overlap_accept_candidate(self):
        document = make_document(["a", "b", "c", "d", "e"])
        edits = [
            {
                "edit_id": "e1",
                "editor": "a",
                "block_id": "b1",
                "base_version": 1,
                "start": 1,
                "end": 3,
                "lines": ["B", "C"],
            },
            {
                "edit_id": "e2",
                "editor": "b",
                "block_id": "b1",
                "base_version": 1,
                "start": 2,
                "end": 4,
                "lines": ["X"],
            },
        ]

        report = merge_edits(
            document,
            edits,
            lambda conflict: {"decision": "accept_candidate"},
        )
        block = report["final_blocks"][0]

        self.assertEqual(block["lines"], ["a", "b", "X", "e"])
        self.assertEqual(block["version"], 3)
        self.assertEqual(report["resolved_conflicts"][0]["decision"], "accept_candidate")

    def test_overlap_merge_lines(self):
        document = make_document(["a", "b", "c", "d", "e"])
        edits = [
            {
                "edit_id": "e1",
                "editor": "a",
                "block_id": "b1",
                "base_version": 1,
                "start": 1,
                "end": 3,
                "lines": ["B", "C"],
            },
            {
                "edit_id": "e2",
                "editor": "b",
                "block_id": "b1",
                "base_version": 1,
                "start": 2,
                "end": 4,
                "lines": ["X"],
            },
        ]

        merged = ["a", "B", "X", "d", "e"]
        report = merge_edits(
            document,
            edits,
            lambda conflict: {"decision": "merge", "lines": list(merged)},
        )
        block = report["final_blocks"][0]

        self.assertEqual(block["lines"], merged)
        self.assertEqual(block["version"], 3)
        self.assertEqual(report["resolved_conflicts"][0]["decision"], "merge")

    def test_resolver_retry_after_failure_and_exception(self):
        document = make_document()
        attempts = {"count": 0}

        def resolver(conflict):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise RuntimeError("temporary failure")
            return {"decision": "accept_current"}

        edits = [
            {
                "edit_id": "e1",
                "editor": "a",
                "block_id": "b1",
                "base_version": 1,
                "start": 1,
                "end": 3,
                "lines": ["B", "C"],
            },
            {
                "edit_id": "e2",
                "editor": "b",
                "block_id": "b1",
                "base_version": 1,
                "start": 2,
                "end": 4,
                "lines": ["X"],
            },
        ]

        report = merge_edits(document, edits, resolver)
        self.assertEqual(attempts["count"], 2)
        self.assertEqual(report["resolved_conflicts"][0]["resolver_attempts"], 2)
        self.assertEqual(report["unresolved_conflicts"], [])

    def test_two_resolver_failures_do_not_block_later_edits(self):
        document = make_document()
        calls = {"count": 0}

        def failing_resolver(conflict):
            calls["count"] += 1
            return {"status": "failed", "error": "offline"}

        edits = [
            {
                "edit_id": "e1",
                "editor": "a",
                "block_id": "b1",
                "base_version": 1,
                "start": 1,
                "end": 3,
                "lines": ["B", "C"],
            },
            {
                "edit_id": "e2",
                "editor": "b",
                "block_id": "b1",
                "base_version": 1,
                "start": 2,
                "end": 4,
                "lines": ["X"],
            },
            {
                "edit_id": "e3",
                "editor": "c",
                "block_id": "b1",
                "base_version": 2,
                "start": 0,
                "end": 1,
                "lines": ["Z"],
            },
        ]

        report = merge_edits(document, edits, failing_resolver)
        block = report["final_blocks"][0]

        self.assertEqual(calls["count"], 2)
        self.assertEqual(block["version"], 3)
        self.assertEqual(block["lines"][0], "Z")
        self.assertEqual(block["lines"][3], "l3")
        self.assertEqual(len(report["unresolved_conflicts"]), 1)
        self.assertEqual(len(report["manual_resolution_tasks"]), 1)
        self.assertEqual(report["unresolved_conflicts"][0]["edit_id"], "e2")
        self.assertEqual(report["manual_resolution_tasks"][0]["edit_id"], "e2")

    def test_duplicate_delivery_and_payload_mismatch(self):
        document = make_document()
        first = {
            "edit_id": "e1",
            "editor": "a",
            "block_id": "b1",
            "base_version": 1,
            "start": 0,
            "end": 1,
            "lines": ["A"],
        }
        duplicate = copy.deepcopy(first)
        mismatched = copy.deepcopy(first)
        mismatched["lines"] = ["DIFFERENT"]

        report = merge_edits(
            document,
            [first, duplicate, mismatched],
            no_conflict_resolver,
        )

        block = report["final_blocks"][0]
        self.assertEqual(block["lines"][0], "A")
        self.assertEqual(block["version"], 2)
        self.assertEqual(len(report["applied"]), 1)
        self.assertEqual(len(report["duplicates_ignored"]), 1)
        self.assertEqual(len(report["rejected_conflicts"]), 1)
        self.assertEqual(report["rejected_conflicts"][0]["edit_id"], "e1")

    def test_missing_base_conflict_immutability_and_stable_order(self):
        document = {
            "doc_id": "doc-2",
            "blocks": [
                {"id": "b2", "version": 1, "lines": ["u"]},
                {"id": "b1", "version": 1, "lines": ["v"]},
            ],
        }
        edits = [
            {
                "edit_id": "e1",
                "editor": "a",
                "block_id": "b1",
                "base_version": 0,
                "start": 0,
                "end": 1,
                "lines": ["changed"],
            }
        ]
        original_document = copy.deepcopy(document)
        original_edits = copy.deepcopy(edits)

        report = merge_edits(
            document,
            edits,
            lambda conflict: {"status": "failed", "error": "no resolver"},
        )

        self.assertEqual(document, original_document)
        self.assertEqual(edits, original_edits)
        self.assertEqual(
            [item["id"] for item in report["final_blocks"]],
            ["b1", "b2"],
        )
        self.assertEqual(report["final_blocks"][0]["version"], 1)
        self.assertEqual(report["final_blocks"][0]["lines"], ["v"])
        self.assertEqual(len(report["unresolved_conflicts"]), 1)
        self.assertEqual(len(report["manual_resolution_tasks"]), 1)


if __name__ == "__main__":
    unittest.main()
