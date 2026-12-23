"""Regression tests for crash recovery, bad input isolation and UTC bucketing."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "logmill", *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )


def snapshot(root: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    if root.is_dir():
        for path in sorted(root.rglob("*")):
            if path.is_file():
                files[path.relative_to(root).as_posix()] = path.read_bytes()
    return files


class LogmillRegressionTests(unittest.TestCase):
    def test_reingest_same_input_is_byte_identical(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            input_dir = tmp / "input"
            archive = tmp / "archive"
            (input_dir / "api").mkdir(parents=True)
            lines = [
                {"timestamp": "2026-03-01T10:05:00Z", "level": "info", "message": "a"},
                {"timestamp": "2026-03-01T10:10:00Z", "level": "info", "message": "b"},
                {"timestamp": "2026-03-01T11:00:00Z", "level": "warn", "message": "c"},
            ]
            (input_dir / "api" / "one.jsonl").write_text(
                "\n".join(json.dumps(x, sort_keys=True) for x in lines) + "\n",
                encoding="utf-8",
            )
            first = run_cli("ingest", "--input", str(input_dir), "--archive", str(archive))
            self.assertEqual(first.returncode, 0, first.stderr)
            before = snapshot(archive)
            second = run_cli("ingest", "--input", str(input_dir), "--archive", str(archive))
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(snapshot(archive), before)

    def test_partial_run_plus_full_input_matches_clean_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            full_input = tmp / "full"
            (full_input / "api").mkdir(parents=True)
            (full_input / "orders").mkdir(parents=True)
            api_lines = [
                {"timestamp": "2026-03-01T10:05:00Z", "level": "info", "message": "a"},
                {"timestamp": "2026-03-01T10:15:00Z", "level": "info", "message": "b"},
            ]
            orders_lines = [
                {"timestamp": "2026-03-01T10:20:00Z", "level": "info", "message": "o"},
            ]
            (full_input / "api" / "events.jsonl").write_text(
                "\n".join(json.dumps(x, sort_keys=True) for x in api_lines) + "\n",
                encoding="utf-8",
            )
            (full_input / "orders" / "events.jsonl").write_text(
                "\n".join(json.dumps(x, sort_keys=True) for x in orders_lines) + "\n",
                encoding="utf-8",
            )
            partial_input = tmp / "partial"
            (partial_input / "api").mkdir(parents=True)
            (partial_input / "api" / "events.jsonl").write_bytes(
                (full_input / "api" / "events.jsonl").read_bytes()
            )

            clean_archive = tmp / "clean"
            result = run_cli(
                "ingest", "--input", str(full_input), "--archive", str(clean_archive)
            )
            self.assertEqual(result.returncode, 0, result.stderr)

            recovered_archive = tmp / "recovered"
            result = run_cli(
                "ingest", "--input", str(partial_input), "--archive", str(recovered_archive)
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            result = run_cli(
                "ingest", "--input", str(full_input), "--archive", str(recovered_archive)
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(snapshot(recovered_archive), snapshot(clean_archive))

    def test_bad_lines_are_quarantined_and_valid_records_archived(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            input_dir = tmp / "input"
            archive = tmp / "archive"
            (input_dir / "api").mkdir(parents=True)
            raw_lines = [
                json.dumps(
                    {"timestamp": "2026-03-01T10:00:00Z", "level": "info", "message": "ok-1"},
                    sort_keys=True,
                ),
                "{broken json",
                json.dumps(
                    {"timestamp": "2026-03-01T10:01:00Z", "level": "info", "message": "ok-2"},
                    sort_keys=True,
                ),
                json.dumps({"timestamp": "2026-03-01T10:02:00Z", "level": "info"}),
                json.dumps(
                    {"timestamp": "2026-03-01T10:03:00Z", "level": "info", "message": "ok-3"},
                    sort_keys=True,
                ),
            ]
            (input_dir / "api" / "mixed.jsonl").write_text(
                "\n".join(raw_lines) + "\n", encoding="utf-8"
            )
            result = run_cli("ingest", "--input", str(input_dir), "--archive", str(archive))
            self.assertEqual(result.returncode, 0, result.stderr)
            target = archive / "api" / "2026-03-01" / "10.jsonl"
            self.assertTrue(target.is_file())
            messages = [
                json.loads(line)["message"]
                for line in target.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(sorted(messages), ["ok-1", "ok-2", "ok-3"])
            quarantine = archive / "_quarantine" / "api.jsonl"
            self.assertTrue(quarantine.is_file())
            entries = [
                json.loads(line)
                for line in quarantine.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(entries), 2)
            self.assertEqual({entry["line"] for entry in entries}, {2, 4})
            before = snapshot(archive)
            again = run_cli("ingest", "--input", str(input_dir), "--archive", str(archive))
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual(snapshot(archive), before)

    def test_timestamp_offsets_are_archived_in_utc_hour(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            input_dir = tmp / "input"
            archive = tmp / "archive"
            (input_dir / "tz").mkdir(parents=True)
            records = [
                {"timestamp": "2026-03-01T23:30:00-05:00", "level": "info", "message": "late"},
                {"timestamp": "2026-03-02T00:15:00+02:00", "level": "info", "message": "early"},
            ]
            (input_dir / "tz" / "events.jsonl").write_text(
                "\n".join(json.dumps(x, sort_keys=True) for x in records) + "\n",
                encoding="utf-8",
            )
            result = run_cli("ingest", "--input", str(input_dir), "--archive", str(archive))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((archive / "tz" / "2026-03-02" / "04.jsonl").is_file())
            self.assertTrue((archive / "tz" / "2026-03-01" / "22.jsonl").is_file())
            self.assertFalse((archive / "tz" / "2026-03-01" / "23.jsonl").exists())
            self.assertFalse((archive / "tz" / "2026-03-02" / "00.jsonl").exists())
            verify = run_cli("verify", "--archive", str(archive))
            self.assertEqual(verify.returncode, 0, verify.stderr)

    def test_verify_rejects_record_in_wrong_utc_bucket(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            archive = Path(td) / "archive"
            target = archive / "api" / "2026-03-01" / "10.jsonl"
            target.parent.mkdir(parents=True)
            record = {"timestamp": "2026-03-01T12:00:00Z", "level": "info", "message": "x"}
            target.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
            verify = run_cli("verify", "--archive", str(archive))
            self.assertNotEqual(verify.returncode, 0)
            self.assertIn("INVALID_ARCHIVE", verify.stderr)


if __name__ == "__main__":
    unittest.main()
