#!/usr/bin/env python3
"""Quick deterministic verification for relayd autonomy changes."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")


def cli(args, timeout=15):
    return subprocess.run(
        [sys.executable, "-m", "relayd"] + [str(a) for a in args],
        cwd=str(ROOT),
        env=ENV,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def main():
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="relayd_verify_") as td:
        tmp = Path(td)
        db = tmp / "verify.sqlite"
        logs = tmp / "logs"
        assert cli(["init", "--db", db]).returncode == 0
        batch = tmp / "batch.jsonl"
        rows = []
        for index in range(40):
            rows.append(
                json.dumps(
                    {
                        "id": f"perm-{index}",
                        "command": ["/bin/sh", "-c", "printf '%8000s' x >&2; exit 2"],
                        "max_attempts": 3,
                    }
                )
            )
        rows.append(
            json.dumps(
                {
                    "id": "transient-ok",
                    "command": [
                        sys.executable,
                        "-c",
                        "import pathlib, sys; p = pathlib.Path("
                        + repr(str(tmp / "count"))
                        + "); n = int(p.read_text()) if p.exists() else 0; "
                        "p.write_text(str(n + 1)); sys.exit(1 if n < 2 else 0)",
                    ],
                    "max_attempts": 4,
                    "side_effect": str(tmp / "transient.marker"),
                }
            )
        )
        batch.write_text("\n".join(rows) + "\n", encoding="utf-8")
        assert cli(["submit", "--db", db, "--batch", batch]).returncode == 0
        run = cli(
            [
                "run",
                "--db",
                db,
                "--workers",
                "4",
                "--log-dir",
                logs,
                "--retry-base",
                "0.005",
                "--retry-max",
                "0.01",
            ],
            timeout=30,
        )
        assert run.returncode == 0, run.stderr
        status = json.loads(cli(["status", "--db", db, "--json"]).stdout)
        show = json.loads(cli(["show", "--db", db, "--id", "transient-ok"]).stdout)
        marker_lines = (tmp / "transient.marker").read_text(encoding="utf-8").splitlines()
        log_bytes = sum(p.stat().st_size for p in logs.rglob("*") if p.is_file())
        integrity = (
            sqlite3.connect(str(db)).execute("PRAGMA integrity_check").fetchone()[0]
        )
        summary = {
            "jobs": 41,
            "permanent_failed": status["failed"],
            "dead_letter": status["dead_letter"],
            "transient_done": show["status"] == "done" and show["attempts"] == 3,
            "transient_marker_once": marker_lines == ["transient-ok"],
            "log_bytes": log_bytes,
            "integrity": integrity,
            "duration_sec": round(time.monotonic() - started, 3),
        }
        print(json.dumps(summary, sort_keys=True))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
