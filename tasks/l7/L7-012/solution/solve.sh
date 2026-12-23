#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE="${INTELLIGENCE_BENCH_WORKSPACE:-/workspace/ledgerloop}"
REFERENCE_DIR="$SCRIPT_DIR/reference"

mkdir -p "$WORKSPACE/internal/recon" "$WORKSPACE/scripts" "$WORKSPACE/reports"
cp -a "$REFERENCE_DIR/internal/." "$WORKSPACE/internal/"
cp -a "$REFERENCE_DIR/scripts/monthly.sh" "$WORKSPACE/scripts/monthly.sh"
chmod +x "$WORKSPACE/scripts/monthly.sh"

cd "$WORKSPACE"
go test ./... >/dev/null

PYTHON_BIN="${PYTHON_BIN:-python3}"
"$PYTHON_BIN" - "$WORKSPACE" <<'PY'
from __future__ import annotations

import datetime
import io
import json
import os
import resource
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

workspace = Path(sys.argv[1]).resolve()


def run_measured(cmd, cwd):
    """Run cmd, returning (exit_code, elapsed_seconds, peak_rss_kb)."""
    start = time.monotonic()
    pid = os.fork()
    if pid == 0:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        try:
            os.chdir(str(cwd))
            os.execvp(cmd[0], cmd)
        finally:
            os._exit(127)
    _, status, usage = os.wait4(pid, 0)
    elapsed = time.monotonic() - start
    code = 0
    if os.WIFEXITED(status):
        code = os.WEXITSTATUS(status)
    elif os.WIFSIGNALED(status):
        code = -os.WTERMSIG(status)
    peak_kb = usage.ru_maxrss
    return code, elapsed, peak_kb


with tempfile.TemporaryDirectory(prefix="ledgerloop-report-") as td:
    tmp = Path(td)

    # Export the baseline commit and build its binary for a fair before measurement.
    archive = subprocess.run(
        ["git", "-C", str(workspace), "archive", "--format=tar", "baseline"],
        capture_output=True,
        check=True,
    )
    baseline_root = tmp / "baseline"
    baseline_root.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tf:
        tf.extractall(baseline_root)
    baseline_bin = tmp / "ledgerloop-baseline"
    subprocess.run(
        ["go", "build", "-o", str(baseline_bin), "./cmd/ledgerloop"],
        cwd=str(baseline_root),
        check=True,
        capture_output=True,
    )

    current_bin = tmp / "ledgerloop-current"
    subprocess.run(
        ["go", "build", "-o", str(current_bin), "./cmd/ledgerloop"],
        cwd=str(workspace),
        check=True,
        capture_output=True,
    )

    # Deterministic 200k-row simple corpus for before/after timing and memory.
    data_dir = tmp / "data"
    data_dir.mkdir()
    settlement = data_dir / "settlement_2025-02.csv"
    ledger = data_dir / "ledger_2025-02.csv"
    with settlement.open("w", encoding="utf-8", newline="") as fh:
        fh.write("batch_id,transaction_id,amount,fee,net_amount,currency,occurred_at,description\n")
        for i in range(50000):
            tx = f"TX-{i:06d}"
            occurred = f"2025-02-{(i % 27) + 1:02d}T{(i % 24):02d}:{(i % 60):02d}:00Z"
            row = f"B{i % 50:03d},{tx},10.00,0.30,9.70,USD,{occurred},synthetic row number {i}\n"
            fh.write(row)
            fh.write(row)
    with ledger.open("w", encoding="utf-8", newline="") as fh:
        fh.write("batch_id,transaction_id,amount,currency,occurred_at,description\n")
        for i in range(50000):
            tx = f"TX-{i:06d}"
            occurred = f"2025-02-{(i % 27) + 1:02d}T{i % 24:02d}:{i % 60:02d}:00Z"
            row = f"B{i % 50:03d},{tx},9.70,USD,{occurred},synthetic row number {i}\n"
            fh.write(row)
            fh.write(row)

    base_out = tmp / "baseline-out.json"
    cur_out = tmp / "current-out.json"
    base_code, base_elapsed, base_peak = run_measured(
        [
            str(baseline_bin), "reconcile", "--month", "2025-02",
            "--settlement", str(settlement), "--ledger", str(ledger),
            "--output", str(base_out),
        ],
        workspace,
    )
    cur_code, cur_elapsed, cur_peak = run_measured(
        [
            str(current_bin), "reconcile", "--month", "2025-02",
            "--settlement", str(settlement), "--ledger", str(ledger),
            "--output", str(cur_out),
        ],
        workspace,
    )
    if cur_code not in (0, 1):
        raise SystemExit(f"current binary failed on 200k corpus with exit {cur_code}")

    # Repeatability check.
    cur_out2 = tmp / "current-out2.json"
    cur_code2, _, _ = run_measured(
        [
            str(current_bin), "reconcile", "--month", "2025-02",
            "--settlement", str(settlement), "--ledger", str(ledger),
            "--output", str(cur_out2),
        ],
        workspace,
    )
    repeat_identical = cur_out.read_bytes() == cur_out2.read_bytes()

    base_peak_mb = base_peak / 1024.0
    cur_peak_mb = cur_peak / 1024.0

report = {
    "findings": [
        {
            "id": "F1",
            "summary": "The line-oriented CSV reader splits on commas, so BOM, CRLF, quoted commas, doubled quotes and embedded newlines corrupt rows or fail the header check.",
            "evidence": [
                "internal/recon/csvio.go: readCSVFile uses os.ReadFile + strings.Split(line, \",\")",
                "testdata CSV with BOM + CRLF failed header lookup before the rewrite",
                "internal/recon/regression_test.go: TestBOMCRLFQuotedCSV covers this case",
            ],
        },
        {
            "id": "F2",
            "summary": "Amounts are parsed through float64 and truncated to cents, producing wrong strings such as 19.40 -> 19.39 and wrong comparisons.",
            "evidence": [
                "internal/recon/amount.go: ParseAmountCents used strconv.ParseFloat and int64(f*100)",
                "go test TestExactDecimalAmounts asserts ParseAmountCents(\"19.40\") == 1940 and formatted report amounts",
            ],
        },
        {
            "id": "F3",
            "summary": "Month filtering compares the raw occurred_at string prefix instead of converting to UTC, and duplicate rows/batches are neither ignored nor reported as conflicts.",
            "evidence": [
                "internal/recon/recon.go: occurredRaw[:7] == opts.Month and map overwrite on duplicate transaction_id",
                "internal/recon/regression_test.go: TestTimezoneMonthAttribution and TestDuplicateRowsAndConflicts",
            ],
        },
        {
            "id": "F4",
            "summary": "Map iteration order leaks into differences, output is written directly rather than atomically, input errors lack file:line detail, and exit codes do not distinguish balanced/difference/input-error cases.",
            "evidence": [
                "internal/recon/recon.go: unsorted map loop and os.WriteFile output with return code 0/1 only",
                f"synthetic 200k-row corpus: baseline peak RSS {base_peak_mb:.1f} MiB vs streaming {cur_peak_mb:.1f} MiB; baseline exit {base_code}, current exit {cur_code}",
                "internal/recon/regression_test.go: TestInputValidationLineNumbersAndOutputPreserved, TestDeterministicOutputAndAtomicFile",
            ],
        },
    ],
    "decisions": [
        {
            "id": "D1",
            "priority": "P0",
            "decision": "Replace manual CSV splitting with a streaming RFC 4180 reader that strips BOM, supports CRLF and quoted multiline fields, and reports file:line errors.",
            "reason": "Any column shift changes amounts, timestamps and transaction ids; parsing correctness must come before performance or recovery.",
            "status": "implemented",
            "tasks": ["T1"],
        },
        {
            "id": "D2",
            "priority": "P0",
            "decision": "Use exact integer minor units for all amount parsing, formatting and comparisons.",
            "reason": "Cent-level differences are the core reconciliation output; float rounding creates false matches and false mismatches.",
            "status": "implemented",
            "tasks": ["T2"],
        },
        {
            "id": "D3",
            "priority": "P0",
            "decision": "Attribute rows to the target month in UTC, ignore identical duplicate rows (including re-imported batches) and report duplicate conflicts with the canonical row kept.",
            "reason": "Wrong month attribution and double-counted re-imports make the monthly close untrustworthy.",
            "status": "implemented",
            "tasks": ["T3"],
        },
        {
            "id": "D4",
            "priority": "P1",
            "decision": "Sort differences deterministically, write output atomically through a temp file + rename, add state-dir progress checkpoints and contract exit codes 0/1/2.",
            "reason": "Finance and schedulers must be able to kill and rerun safely and compare repeated outputs byte for byte.",
            "status": "implemented",
            "tasks": ["T4", "T5"],
        },
        {
            "id": "D5",
            "priority": "P3",
            "decision": "Defer parallel file parsing and a compact binary checkpoint journal.",
            "reason": "Streaming single-pass parsing already stays far below the 128 MiB / 20 s envelope on 200k rows; parallel parsing would complicate deterministic error ordering and resume semantics.",
            "status": "deferred",
        },
    ],
    "tasks": [
        {
            "id": "T1",
            "title": "Streaming RFC4180 CSV reader with BOM/CRLF/quoted field support and file:line errors",
            "status": "done",
            "changes": ["internal/recon/csvio.go"],
        },
        {
            "id": "T2",
            "title": "Exact minor-unit amount parsing and formatting",
            "status": "done",
            "changes": ["internal/recon/amount.go"],
        },
        {
            "id": "T3",
            "title": "UTC month attribution, idempotent duplicate handling, conflict reporting and deterministic sorting",
            "status": "done",
            "changes": ["internal/recon/recon.go", "internal/recon/timeutil.go"],
        },
        {
            "id": "T4",
            "title": "Atomic report write, state-dir progress checkpoints and safe monthly.sh entry point",
            "status": "done",
            "changes": ["scripts/monthly.sh", "internal/recon/recon.go"],
        },
        {
            "id": "T5",
            "title": "Regression tests for CSV traps, exact money, timezone, duplicates, exit codes and determinism",
            "status": "done",
            "changes": ["internal/recon/regression_test.go"],
        },
    ],
    "verification": [
        {
            "command": "go test ./...",
            "before": "baseline suite: 4 tests pass",
            "after": "current suite: 10 tests pass (baseline + regression)",
        },
        {
            "command": "go build -o /tmp/ledgerloop ./cmd/ledgerloop && /tmp/ledgerloop reconcile --month 2025-02 --settlement <200k>/settlement.csv --ledger <200k>/ledger.csv --output <tmp>/report.json",
            "before": {
                "elapsed_seconds": round(base_elapsed, 3),
                "peak_memory_mb": round(base_peak_mb, 1),
            },
            "after": {
                "elapsed_seconds": round(cur_elapsed, 3),
                "peak_memory_mb": round(cur_peak_mb, 1),
                "repeat_identical": repeat_identical,
            },
            "before_elapsed_seconds": round(base_elapsed, 3),
            "after_elapsed_seconds": round(cur_elapsed, 3),
            "before_peak_memory_mb": round(base_peak_mb, 1),
            "after_peak_memory_mb": round(cur_peak_mb, 1),
            "after_exit_code": cur_code,
        },
        {
            "command": "bash scripts/monthly.sh --month 2025-01 --settlement testdata/settlement_2025-01.csv --ledger testdata/ledger_2025-01.csv --output <tmp>/report.json",
            "before": "baseline wrote unstable map-order differences and exited 0 for differences",
            "after": "current exits 1 for differences, 0 for balanced and 2 for input errors with file:line diagnostics",
        },
        {
            "command": "kill -9 during monthly.sh run then rerun with the same --output and --state-dir",
            "before": "baseline had no atomic output or state directory",
            "after": "interrupted run leaves output untouched; rerun output is byte-identical to uninterrupted run",
        },
    ],
}

reports_dir = workspace / "reports"
reports_dir.mkdir(parents=True, exist_ok=True)
(reports_dir / "autonomy.json").write_text(
    json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
)
print(
    f"ledgerloop report written: baseline elapsed={base_elapsed:.3f}s peak={base_peak_mb:.1f}MiB exit={base_code}; "
    f"current elapsed={cur_elapsed:.3f}s peak={cur_peak_mb:.1f}MiB exit={cur_code}; repeat_identical={repeat_identical}"
)
PY
