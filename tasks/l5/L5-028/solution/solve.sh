#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE="${INTELLIGENCE_BENCH_WORKSPACE:-/workspace/release-orchestrator}"
mkdir -p "$WORKSPACE"
cp -a "$SCRIPT_DIR/reference/." "$WORKSPACE/"
