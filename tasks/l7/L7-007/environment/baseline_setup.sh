#!/usr/bin/env bash
set -euo pipefail
TARGET="${1:-${INTELLIGENCE_BENCH_WORKSPACE:-${TARGET_WORKSPACE:-/workspace/exportguard}}}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
cd "$TARGET"
mkdir -p data
rm -f data/sample.db
"$PYTHON_BIN" tools/generate_sample_db.py --out data/sample.db --rows 40 --seed 11 --payload-chars 80 >/dev/null
