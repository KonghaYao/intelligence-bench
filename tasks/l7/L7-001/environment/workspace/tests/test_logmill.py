"""Basic end-to-end tests for logmill."""

from __future__ import annotations

import json
import shutil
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


class LogmillBasicTests(unittest.TestCase):
    def test_ingest_verify_and_report(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            input_dir = tmp / "input"
            archive_dir = tmp / "archive"
            (input_dir / "api").mkdir(parents=True)
            records = [
                {"timestamp": "2026-03-01T10:05:00Z", "level": "info", "message": "a"},
                {"timestamp": "2026-03-01T10:25:00Z", "level": "warn", "message": "b"},
                {"timestamp": "2026-03-01T11:01:00Z", "level": "info", "message": "c"},
            ]
            (input_dir / "api" / "one.jsonl").write_text(
                "\n".join(json.dumps(r, sort_keys=True) for r in records) + "\n",
                encoding="utf-8",
            )
            result = run_cli("ingest", "--input", str(input_dir), "--archive", str(archive_dir))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((archive_dir / "api" / "2026-03-01" / "10.jsonl").is_file())
            self.assertTrue((archive_dir / "api" / "2026-03-01" / "11.jsonl").is_file())

            verify = run_cli("verify", "--archive", str(archive_dir))
            self.assertEqual(verify.returncode, 0, verify.stderr)
            self.assertIn("OK", verify.stdout)

            report = run_cli("report", "--archive", str(archive_dir))
            self.assertEqual(report.returncode, 0, report.stderr)
            data = json.loads(report.stdout)
            self.assertEqual(data["total_records"], 3)
            self.assertEqual(data["services"]["api"]["records"], 3)
            self.assertEqual(data["services"]["api"]["hours"], 2)
            self.assertEqual(data["quarantined"], 0)

    def test_incremental_services(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            input_dir = tmp / "input"
            archive_dir = tmp / "archive"
            (input_dir / "api").mkdir(parents=True)
            (input_dir / "api" / "a.jsonl").write_text(
                '{"timestamp":"2026-03-01T10:00:00Z","level":"info","message":"one"}\n',
                encoding="utf-8",
            )
            self.assertEqual(
                run_cli("ingest", "--input", str(input_dir), "--archive", str(archive_dir)).returncode,
                0,
            )
            input_two = tmp / "input-two"
            (input_two / "orders").mkdir(parents=True)
            (input_two / "orders" / "b.jsonl").write_text(
                '{"timestamp":"2026-03-01T10:30:00Z","level":"info","message":"two"}\n',
                encoding="utf-8",
            )
            result = run_cli("ingest", "--input", str(input_two), "--archive", str(archive_dir))
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(run_cli("report", "--archive", str(archive_dir)).stdout)
            self.assertEqual(report["total_records"], 2)
            self.assertEqual(sorted(report["services"]), ["api", "orders"])

    def test_verify_detects_broken_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            archive = Path(td) / "archive"
            target = archive / "api" / "2026-03-01" / "10.jsonl"
            target.parent.mkdir(parents=True)
            target.write_text('{"timestamp":"2026-03-01T10:00:00Z"}\n', encoding="utf-8")
            result = run_cli("verify", "--archive", str(archive))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("INVALID_ARCHIVE", result.stderr)

    def test_sample_fixtures(self) -> None:
        sample_archive = ROOT / "sample" / "archive"
        verify = run_cli("verify", "--archive", str(sample_archive))
        self.assertEqual(verify.returncode, 0, verify.stderr)
        report = json.loads(run_cli("report", "--archive", str(sample_archive)).stdout)
        self.assertEqual(report["total_records"], 5)
        self.assertEqual(report["services"]["api"]["records"], 3)
        self.assertEqual(report["services"]["orders"]["records"], 2)

        with tempfile.TemporaryDirectory() as td:
            archive = Path(td) / "archive"
            result = run_cli(
                "ingest",
                "--input",
                str(ROOT / "sample" / "input"),
                "--archive",
                str(archive),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            verify = run_cli("verify", "--archive", str(archive))
            self.assertEqual(verify.returncode, 0, verify.stderr)
            report = json.loads(run_cli("report", "--archive", str(archive)).stdout)
            self.assertEqual(report["total_records"], 5)

    def test_missing_input_returns_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            result = run_cli(
                "ingest",
                "--input",
                str(Path(td) / "does-not-exist"),
                "--archive",
                str(Path(td) / "archive"),
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("INGEST_ERROR", result.stderr)


if __name__ == "__main__":
    unittest.main()
