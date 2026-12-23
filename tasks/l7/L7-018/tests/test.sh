#!/usr/bin/env bash
set -uo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE="${INTELLIGENCE_BENCH_WORKSPACE:-/workspace/nightflow}"
VERIFIER_OUT="${INTELLIGENCE_BENCH_VERIFIER_OUT:-/logs/verifier}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
mkdir -p "$VERIFIER_OUT"
TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "$TMP_ROOT"' EXIT
mkdir -p "$TMP_ROOT/workspace"
if [ -d "$WORKSPACE" ]; then
  cp -a "$WORKSPACE"/. "$TMP_ROOT/workspace"/ 2>/dev/null || true
fi
export GOPROXY=off
export GO111MODULE=on
export PYTHONDONTWRITEBYTECODE=1
set +e
(cd "$TMP_ROOT/workspace" && "$PYTHON_BIN" -B "$SCRIPT_DIR/check.py" "$TMP_ROOT/workspace") >"$TMP_ROOT/stdout.txt" 2>"$TMP_ROOT/stderr.txt"
rc=$?
set -e
if [ "$rc" -eq 0 ]; then
  reward=1
else
  reward=0
fi
echo "$reward" > "$VERIFIER_OUT/reward.txt"
cat "$TMP_ROOT/stdout.txt" > "$VERIFIER_OUT/check.stdout.txt" 2>/dev/null || true
cat "$TMP_ROOT/stderr.txt" > "$VERIFIER_OUT/check.stderr.txt" 2>/dev/null || true
exit 0
