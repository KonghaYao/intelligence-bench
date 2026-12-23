#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE="${1:-${INTELLIGENCE_BENCH_WORKSPACE:-/workspace/atlas-press}}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

mk_generated() {
  mkdir -p "$WORKSPACE/content" "$WORKSPACE/docs" "$WORKSPACE/scripts" "$WORKSPACE/templates"
  "$PYTHON_BIN" "$SCRIPT_DIR/generate_workspace.py" "$WORKSPACE"
}

mk_generated
