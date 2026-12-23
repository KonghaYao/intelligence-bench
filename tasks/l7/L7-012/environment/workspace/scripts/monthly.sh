#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# Build into a fixed shared path and run the reconciliation.
go build -o /tmp/ledgerloop-bin ./cmd/ledgerloop
exec /tmp/ledgerloop-bin reconcile "$@"
