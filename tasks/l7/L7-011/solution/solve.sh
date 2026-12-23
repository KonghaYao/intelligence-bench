#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE="${INTELLIGENCE_BENCH_WORKSPACE:-/workspace/tidepool}"
mkdir -p "$WORKSPACE"
cp -a "$SCRIPT_DIR/reference/." "$WORKSPACE/"
chmod +x "$WORKSPACE/scripts/replay.py" "$WORKSPACE/scripts/verify_autonomy.py" 2>/dev/null || true
