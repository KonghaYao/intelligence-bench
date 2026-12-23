#!/usr/bin/env python3
"""Re-runnable soak driver for relayd."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def build_jobs(jobs, marker_dir, fail_permanent, stderr_bytes):
    lines = []
    for index in range(jobs):
        job_id = f"soak-{index:04d}"
        if index < fail_permanent:
            payload = "x" * max(1, stderr_bytes)
            command = [
                "/bin/sh",
                "-c",
                f"printf '%s' '{payload[:64]}' >&2; printf '%{stderr_bytes}s' x >&2; exit 2",
            ]
        else:
            command = ["/bin/sh", "-c", "sleep 0.005"]
        lines.append(
            json.dumps(
                {
                    "id": job_id,
                    "command": command,
                    "max_attempts": 3,
                    "timeout_sec": 15,
                    "side_effect": str(Path(marker_dir) / f"{job_id}.marker"),
                }
            )
        )
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=60)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--fail-permanent", type=int, default=0)
    parser.add_argument("--stderr-bytes", type=int, default=0)
    parser.add_argument("--db", default="")
    parser.add_argument("--log-dir", default="")
    parser.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args()

    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="relayd_soak_") as td:
        tmp = Path(td)
        db = Path(args.db) if args.db else tmp / "soak.sqlite"
        log_dir = Path(args.log_dir) if args.log_dir else tmp / "logs"
        marker_dir = tmp / "markers"
        marker_dir.mkdir(parents=True, exist_ok=True)
        batch = tmp / "batch.jsonl"
        batch.write_text(
            build_jobs(args.jobs, marker_dir, args.fail_permanent, args.stderr_bytes),
            encoding="utf-8",
        )

        def cli(argv, timeout=args.timeout):
            return subprocess.run(
                [sys.executable, "-m", "relayd"] + [str(a) for a in argv],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )

        assert cli(["init", "--db", db]).returncode == 0
        submitted = cli(["submit", "--db", db, "--batch", batch])
        if submitted.returncode != 0:
            print(submitted.stderr, file=sys.stderr)
            return 1
        run = cli(
            [
                "run",
                "--db",
                db,
                "--workers",
                args.workers,
                "--log-dir",
                log_dir,
                "--retry-base",
                "0.01",
                "--retry-max",
                "0.05",
            ]
        )
        status = cli(["status", "--db", db, "--json"])
        counts = json.loads(status.stdout) if status.returncode == 0 else {}
        markers = list(marker_dir.glob("*.marker"))
        duplicate_effects = 0
        for marker in markers:
            lines = [line for line in marker.read_text(encoding="utf-8").splitlines() if line]
            if len(lines) > 1:
                duplicate_effects += len(lines) - 1
        log_bytes = sum(p.stat().st_size for p in log_dir.rglob("*") if p.is_file())
        summary = {
            "jobs": args.jobs,
            "workers": args.workers,
            "run_exit": run.returncode,
            "status": counts,
            "markers": len(markers),
            "duplicate_effects": duplicate_effects,
            "log_bytes": log_bytes,
            "duration_sec": round(time.monotonic() - started, 3),
        }
        print(json.dumps(summary, sort_keys=True))
        return 0 if run.returncode == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
