#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE="${INTELLIGENCE_BENCH_WORKSPACE:-/workspace/invoice_worker}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
mkdir -p "$WORKSPACE"
cp -a "$SCRIPT_DIR/reference/." "$WORKSPACE/"
rm -f "$WORKSPACE/tools/placeholder.txt"
cd "$WORKSPACE"
"$PYTHON_BIN" -m tools.verify --json artifacts/verify.json >/dev/null
