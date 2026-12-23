#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN="${LEDGERLOOP_BIN:-$ROOT/bin/ledgerloop}"

if [ ! -x "$BIN" ] || [ -n "$(find "$ROOT" -name '*.go' -newer "$BIN" -print -quit 2>/dev/null)" ]; then
  mkdir -p "$(dirname "$BIN")"
  (cd "$ROOT" && go build -trimpath -o "$BIN" ./cmd/ledgerloop)
fi

exec "$BIN" reconcile "$@"
