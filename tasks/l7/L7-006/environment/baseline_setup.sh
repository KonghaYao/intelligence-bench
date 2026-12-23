#!/usr/bin/env bash
set -euo pipefail
TARGET="${1:-${INTELLIGENCE_BENCH_WORKSPACE:-/workspace/docsearch}}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
mkdir -p "$TARGET"
cd "$TARGET"

"$PYTHON_BIN" - <<'PY'
import json
import random
from pathlib import Path

root = Path.cwd()
rng = random.Random(20261122)

prefixes = (
    [("public", 4300), ("public2", 500), ("eng", 2900), ("eng/restricted", 400),
     ("ops", 1400), ("secret", 500)]
)
topics_en = [
    "policy", "index", "storage", "release", "latency", "permission",
    "monitoring", "backup", "database", "network", "audit", "recovery",
    "cluster", "cache", "search", "token", "build", "deploy", "review",
    "incident", "capacity", "freshness", "snippet", "ranking",
]
topics_zh = [
    "权限隔离策略", "索引新鲜度要求", "检索延迟目标", "中英文混合检索",
    "查询日志最小化", "发布窗口检查", "存储备份流程", "事故复盘记录",
    "容量规划说明", "审计字段规范", "缓存更新机制", "回滚操作手册",
]
all_topics = []

for prefix, count in prefixes:
    for n in range(count):
        idx = len(all_topics) + 1
        topic_en = rng.choice(topics_en)
        topic_en2 = rng.choice(topics_en)
        topic_zh = rng.choice(topics_zh)
        topic_zh2 = rng.choice(topics_zh)
        # Keep documents short so indexing remains small and deterministic.
        body = (
            f"# {topic_en.title()} {topic_zh} doc{idx:05d}\n\n"
            f"This document covers {topic_en} and {topic_en2} guidance for "
            f"internal teams. Unique marker doc{idx:05d}.\n\n"
            f"中文内容：{topic_zh}，同时说明{topic_zh2}。"
            f"关键词 {topic_en} {topic_zh}。\n"
        )
        sub = f"{prefix}/{idx % 37:02d}/doc-{idx:05d}.md"
        all_topics.append(sub)
        path = root / "corpus" / sub
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")

# Two-week aggregate telemetry (no raw query strings).
telemetry = root / "telemetry"
telemetry.mkdir(exist_ok=True)
for day in range(1, 15):
    payload = {
        "date": f"2026-11-{day:02d}",
        "queries": 800 + day * 17,
        "unique_users": 30 + day % 9,
        "p50_ms": 42.0 + day * 0.4,
        "p95_ms": 78.0 + day * 0.9,
        "errors": day % 3,
        "zero_result_rate": round(0.08 + (day % 5) * 0.01, 3),
    }
    (telemetry / f"2026-11-{day:02d}.json").write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
    )

# Sampled slow queries from the trial (historical raw text; not written by code).
slow = root / "slow_queries.jsonl"
with slow.open("w", encoding="utf-8") as fh:
    for i in range(30):
        fh.write(
            json.dumps(
                {
                    "day": f"2026-11-{(i % 14) + 1:02d}",
                    "query": f"{topics_en[i % len(topics_en)]} {topics_en[(i + 3) % len(topics_en)]}",
                    "user": ["alice", "bob", "carol"][i % 3],
                    "latency_ms": 80 + i * 3,
                },
                ensure_ascii=False,
            )
            + "\n"
        )

print(f"generated {len(all_topics)} documents under {root / 'corpus'}")
PY
