#!/usr/bin/env python3
"""Preflight audit for L5-L9 candidate tasks."""
from __future__ import annotations

import collections
import json
from pathlib import Path
from common import HERE, REPO, load_candidates, now_iso

OUT = HERE / "preflight.json"


def main() -> None:
    rows = load_candidates(("L5", "L6", "L7", "L8"))
    tasks = []
    for r in rows:
        lvl = r["level"]
        prompt = r["prompt"]
        if lvl == "L5":
            status, reason = "runnable_with_synthesized_tests", "project spec; acceptance contains concrete CLI/API assertions"
            if r["id"] in {f"L5-{i:03d}" for i in range(21, 31)}:
                reason += ("; prompt says project directory already provides data/fixtures/mock/tests, but candidates/l5.jsonl "
                           "ships text only; trial checks inject minimal sample fixtures in a temp workspace copy")
            elif r["id"] == "L5-042":
                reason += ("; prompt says workspace already has legacy_users.py / legacy_inventory.py / legacy_orders.py, "
                           "but those files are not shipped; trial check injects prompt-derived legacy modules in the temp copy")
        elif lvl == "L6":
            status, reason = "runnable_with_synthesized_tests", "long-lived project spec; acceptance contains concrete milestone assertions"
            if r["id"] in {"L6-019", "L6-020", "L6-021", "L6-022", "L6-023", "L6-024"}:
                reason += ("; prompt refers to a repo-attached v1 fixture/state but candidates/l6.jsonl ships no fixture; "
                           "deliverables also require a v1 fixture, so checks look for solver-delivered fixture artifacts")
        elif lvl == "L7":
            status = "blocked_missing_workspace"
            reason = ("prompt requires a pre-existing repository/workspace (baseline tag, source, tests, fixtures, reports) "
                      "that is not included in candidates/ or tasks/l7/")
        elif lvl == "L8":
            status = "blocked_manual_review"
            reason = "research task requires original proof/experiment and expert review; no automated verifier or reference solution provided"
        else:
            status, reason = "unknown", ""
        tasks.append({
            "id": r["id"],
            "level": lvl,
            "capabilities": r.get("capabilities"),
            "title": r.get("title"),
            "answer_format": r.get("answer_format"),
            "prompt_chars": len(prompt),
            "acceptance_chars": len(r.get("acceptance", "")),
            "status": status,
            "reason": reason,
            "prompt_mentions_existing_repo": any(k in prompt for k in ("仓库", "工作区", "已有", "现有", "接手", "baseline", "当前运行")),
            "prompt_mentions_baseline": "baseline" in prompt,
            "requires_unshipped_workspace_files": (
                (r["id"] in {f"L5-{i:03d}" for i in range(21, 31)})
                or r["id"] == "L5-042"
                or r["id"] in {"L6-019", "L6-020", "L6-021", "L6-022", "L6-023", "L6-024"}
                or lvl == "L7"
            ),
            "unshipped_workspace_note": (
                "prompt says data/fixtures/tests/mock_providers are pre-provided; candidate JSONL contains prompt text only"
                if r["id"] in {f"L5-{i:03d}" for i in range(21, 31)} else
                "prompt says legacy_users.py/legacy_inventory.py/legacy_orders.py already exist; candidate JSONL ships no files"
                if r["id"] == "L5-042" else
                "prompt references a repo-attached v1 fixture/state; candidate JSONL ships no fixture; deliverables also require a v1 fixture"
                if r["id"] in {"L6-019", "L6-020", "L6-021", "L6-022", "L6-023", "L6-024"} else
                "prompt requires a pre-existing repository/workspace; candidate JSONL ships no workspace"
                if lvl == "L7" else
                ""
            ),
        })
    # L5/L6 detailed environment assumption scan
    summary = {}
    for lvl in ("L5", "L6", "L7", "L8"):
        lr = [t for t in tasks if t["level"] == lvl]
        summary[lvl] = {
            "count": len(lr),
            "statuses": dict(collections.Counter(t["status"] for t in lr)),
            "capabilities": dict(collections.Counter(c for t in lr for c in (t["capabilities"] or []))),
        }
    summary["L9"] = {
        "count": 0,
        "statuses": {"reserved_no_dataset": 1},
        "note": "RFC-0002 reserves L9; candidates/l9.jsonl and tasks/l9 tests do not exist; not evaluated",
    }
    out = {
        "generated_at": now_iso(),
        "repo": str(REPO),
        "notes": [
            "Preflight only checks candidate metadata and task prompt self-containedness.",
            "L5/L6 get LLM-synthesized acceptance checks in this trial; results are candidate-stage estimates, not official scores.",
            "Candidate package defect found during trial: L5-021..L5-030 reference pre-provided data/fixtures/mock_providers/tests and L5-042 references pre-existing legacy modules, but candidates/ ships prompt text only. Trial checks synthesized minimal fixtures in a temp workspace copy where needed.",
            "Candidate package gap found during trial: L6-019..L6-024 refer to a repo-attached v1 fixture/state that candidates/ does not ship; their deliverables also require a v1 fixture, so trial checks accept solver-delivered fixture artifacts.",
            "L7 cannot be executed because all 20 prompts assume a pre-existing workspace/repo that is not shipped with the candidate.",
            "L8 has no automated verifier; requires expert review of original proof/experiment.",
            "L9 is reserved by RFC-0002 and has no dataset.",
        ],
        "summary": summary,
        "tasks": tasks,
    }
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
