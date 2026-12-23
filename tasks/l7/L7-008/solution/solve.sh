#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE="${INTELLIGENCE_BENCH_WORKSPACE:-/workspace/rolloutctl}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
export PYTHONDONTWRITEBYTECODE=1
mkdir -p "$WORKSPACE"
cp -a "$SCRIPT_DIR/reference/." "$WORKSPACE/"
cd "$WORKSPACE"
mkdir -p evidence
for scenario in tampered_sha invalid_signature threshold_low threshold_high threshold_boundary duplicate_receipts clock_skew crash_resume; do
  "$PYTHON_BIN" -m rolloutctl simulate --scenario "$scenario" --out "evidence/${scenario}.json" >/dev/null
done
