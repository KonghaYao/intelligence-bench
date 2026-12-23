#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE="${INTELLIGENCE_BENCH_WORKSPACE:-/workspace/cache_service}"
mkdir -p "$WORKSPACE"
cp -a "$SCRIPT_DIR/reference/." "$WORKSPACE/"
