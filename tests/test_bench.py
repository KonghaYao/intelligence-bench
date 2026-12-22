"""Offline contract tests. These fixtures never call a live model."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

import bench


def completion(content, reason="stop"):
    return {"model": "fixture", "choices": [{"message": {"content": content,
            "reasoning_content": "private reasoning"}, "finish_reason": reason}]}


def reply(content, reason="stop"):
    return io.BytesIO(json.dumps(completion(content, reason)).encode())


class GradingTests(unittest.TestCase):
    def test_final_formats(self):
        cases = [("boolean", "TRUE", "true"), ("yesno", "Yes", "yes"),
                 ("choice", "(b)", "B"), ("integer", "-001", "-1"),
                 ("sequence", "] ) > }", "])>}"), ("sequence", "])>}", "])>}")]
        for kind, answer, expected in cases:
            with self.subTest(kind=kind):
                raw = "<think>\nFINAL: wrong\n</think>\nAnalysis\nFINAL: " + answer
                result = bench.decode_completion(completion(raw), kind)
                self.assertEqual(result["status"], "ok")
                self.assertEqual(bench.normalize(result["answer"], kind), expected)
                self.assertNotIn("private reasoning", str(result))

    def test_fail_closed(self):
        for text in ("", "answer is 3", "FINAL: 3\nFINAL: 4", "FINAL: 4\nmaybe",
                     "<think>thinking\nFINAL: 4", "4 or 5", "FINAL:"):
            self.assertEqual(bench.decode_completion(completion(text), "integer")["status"],
                             "format_error")
        self.assertIsNone(bench.normalize("(C) or B", "choice"))
        self.assertIsNone(bench.normalize("> ( )", "sequence"))
        self.assertEqual(bench.decode_completion(completion("4", "length"), "integer")["status"],
                         "truncated")
        self.assertEqual(bench.decode_completion(completion("4", None), "integer")["status"],
                         "protocol_error")


class OfflineRunTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "results.jsonl"
        self.dataset = Path(folder.name) / "fixture.jsonl"
        items = [{"id": str(i), "source": f"task{i % 2}", "tier": "T1",
                  "prompt": f"Compute example {i}.", "format": "integer",
                  "answer": "794631", "pilot": i < 2} for i in range(3)]
        self.dataset.write_text("".join(json.dumps(x) + "\n" for x in items))
        patcher = patch.object(bench, "DATA", self.dataset)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.run_args = ["run", "--model", "demo", "--out", str(self.file)]

    def invoke(self, args, expected=0):
        buff = io.StringIO()
        with contextlib.redirect_stdout(buff), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(bench.main(args), expected)
        return json.loads(buff.getvalue())

    @patch("bench.urllib.request.urlopen")
    def test_resume_and_rescore(self, request):
        request.side_effect = [reply("FINAL: 794631"), reply("1"), reply("0", "length")]
        self.invoke(self.run_args + ["--limit", "1"])
        self.invoke(self.run_args)
        self.invoke(self.run_args)
        self.invoke(self.run_args + ["--split", "full"])
        report = self.invoke(["score", "--out", str(self.file), "--split", "full"])
        self.assertEqual(len(self.file.read_text().splitlines()), 3)
        self.assertEqual(request.call_count, 3)
        payload = json.loads(request.call_args_list[0].args[0].data)
        self.assertEqual([m["role"] for m in payload["messages"]], ["user"])
        self.assertNotIn("794631", str(payload))
        self.assertEqual(report["overall"]["counts"], {"correct": 1, "wrong": 1, "truncated": 1})
        self.assertEqual(report["by_source"]["task0"]["total"], 2)
        self.assertEqual(report["by_tier"]["T1"]["accuracy"], 1 / 3)
        with self.assertRaises(ValueError):
            self.invoke(self.run_args + ["--tag", "other-revision"])
        self.dataset.write_text(self.dataset.read_text().replace("794631", "21"))
        with self.assertRaises(ValueError):
            self.invoke(self.run_args)

    @patch("bench.urllib.request.urlopen")
    def test_transport_stop_then_resume(self, request):
        request.side_effect = [TimeoutError(), reply("1"), reply("bad answer")]
        failed = self.invoke(self.run_args + ["--retries", "0"], 1)
        self.assertEqual(failed["overall"]["counts"], {"transport_error": 1, "missing": 1})
        report = self.invoke(self.run_args)
        self.assertEqual(report["overall"]["counts"], {"wrong": 1, "format_error": 1})
        self.assertEqual(len(self.file.read_text().splitlines()), 2)
        self.assertEqual(request.call_count, 3)

    @patch("bench.time.sleep")
    @patch("bench.urllib.request.urlopen")
    def test_retries_only_transient(self, request, sleep):
        request.side_effect = [urllib.error.HTTPError("mock", 429, "slow", {}, None),
                               reply("bad"), urllib.error.HTTPError("mock", 401, "auth", {}, None)]
        self.invoke(self.run_args, 1)
        self.assertEqual(request.call_count, 3)
        self.assertEqual(sleep.call_count, 1)

    @patch("bench.urllib.request.urlopen")
    def test_corrupt_tail_preserved(self, request):
        self.file.write_bytes(b'{"id":')
        with self.assertRaises(ValueError):
            self.invoke(self.run_args)
        self.assertFalse(request.called)
        self.assertEqual(self.file.read_bytes(), b'{"id":')


if __name__ == "__main__":
    unittest.main()
