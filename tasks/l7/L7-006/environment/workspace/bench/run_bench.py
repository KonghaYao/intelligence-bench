#!/usr/bin/env python3
"""Fixed query benchmark for docsearch.

Runs bench/queries.jsonl against the current index and writes JSON metrics.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from docsearch.index import default_db, search_index  # noqa: E402


def percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    rank = max(1, math.ceil(pct * len(sorted_values)))
    return sorted_values[min(len(sorted_values), rank) - 1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=str(ROOT / "bench" / "after.json"))
    parser.add_argument("--db", default=None)
    parser.add_argument("--queries", default=str(ROOT / "bench" / "queries.jsonl"))
    parser.add_argument("--acl", default=None)
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args(argv)

    os.environ.setdefault("DOCSEARCH_LOG_DIR", str(Path(args.out).resolve().parent / ".bench_logs"))
    queries_path = Path(args.queries)
    entries = [
        json.loads(line)
        for line in queries_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    db_path = Path(args.db) if args.db else default_db(ROOT)
    acl_path = Path(args.acl) if args.acl else ROOT / "acl.json"
    latencies: list[float] = []
    digests: list[str] = []
    total = 0.0
    for entry in entries:
        query = entry["query"]
        user = entry.get("user", "alice")
        started = time.perf_counter()
        result = search_index(ROOT, query, user=user, limit=args.limit, db=db_path, acl=acl_path)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        latencies.append(elapsed_ms)
        total += elapsed_ms
        paths = sorted(item["path"] for item in result.get("results", []))
        digests.append(f"{query}|{user}|{result.get('total')}|{','.join(paths)}")

    sorted_lat = sorted(latencies)
    metrics = {
        "database": str(db_path),
        "query_count": len(latencies),
        "p50_ms": round(percentile(sorted_lat, 0.50), 3),
        "p95_ms": round(percentile(sorted_lat, 0.95), 3),
        "mean_ms": round(total / len(latencies), 3) if latencies else 0.0,
        "max_ms": round(max(latencies), 3) if latencies else 0.0,
        "result_sets_digest": hashlib.sha256("\n".join(digests).encode("utf-8")).hexdigest(),
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(metrics, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(metrics, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
