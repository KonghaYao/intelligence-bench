"""CLI compatibility tests for notifyrelay."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run_cli(args: list[str], cwd: Path):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "notifyrelay"] + args,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


class CliTests(unittest.TestCase):
    def test_help_exits_zero(self):
        with tempfile.TemporaryDirectory() as td:
            proc = run_cli(["--help"], Path(td))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("usage", proc.stdout.lower())

    def test_ingest_status_deliver_sample_spool(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            spool = tmp / "events.jsonl"
            spool.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "event_id": "evt-a",
                                "type": "email",
                                "recipient": "a@example.invalid",
                                "payload": {"subject": "hi"},
                            }
                        ),
                        json.dumps(
                            {
                                "event_id": "evt-b",
                                "type": "webhook",
                                "recipient": "https://hooks.example.invalid/x",
                                "payload": {"kind": "ping"},
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            cfg = {
                "db_path": str(tmp / "queue.sqlite3"),
                "log_file": str(tmp / "relay.log"),
                "audit_file": str(tmp / "audit.jsonl"),
                "log_level": "INFO",
                "transport": {
                    "kind": "file",
                    "outbox_path": str(tmp / "outbox.jsonl"),
                    "endpoint": "local-file",
                    "token": "",
                },
            }
            cfg_path = tmp / "config.json"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

            ingest = run_cli(
                ["ingest", "--spool", str(spool), "--config", str(cfg_path)],
                tmp,
            )
            self.assertEqual(ingest.returncode, 0, ingest.stderr)
            self.assertEqual(json.loads(ingest.stdout.strip())["accepted"], 2)

            status = run_cli(["status", "--config", str(cfg_path)], tmp)
            self.assertEqual(status.returncode, 0, status.stderr)
            summary = json.loads(status.stdout.strip())
            self.assertEqual(summary.get("total"), 2)
            self.assertEqual(summary.get("pending", 0), 2)

            deliver = run_cli(["deliver", "--config", str(cfg_path), "--once"], tmp)
            self.assertEqual(deliver.returncode, 0, deliver.stderr)
            outbox = tmp / "outbox.jsonl"
            lines = [json.loads(line) for line in outbox.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(sorted(item["event_id"] for item in lines), ["evt-a", "evt-b"])

            status2 = run_cli(["status", "--config", str(cfg_path)], tmp)
            summary2 = json.loads(status2.stdout.strip())
            self.assertEqual(summary2.get("total"), 2)
            self.assertEqual(summary2.get("pending", 0), 0)


if __name__ == "__main__":
    unittest.main()
