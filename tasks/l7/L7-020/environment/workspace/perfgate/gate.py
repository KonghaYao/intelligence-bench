"""Baseline performance gate decision logic."""

from __future__ import annotations

import math


REQUIRED_CASE_FIELDS = (
    "case_id",
    "benchmark",
    "direction",
    "timestamp",
    "baseline",
    "current_runs",
)


def validate_case(case):
    for field in REQUIRED_CASE_FIELDS:
        if field not in case:
            raise ValueError(f"case missing required field {field!r}: {case.get('case_id')}")
    baseline = case.get("baseline")
    if not isinstance(baseline, dict) or "mean" not in baseline:
        raise ValueError(f"case {case.get('case_id')} baseline must contain mean")
    runs = case.get("current_runs")
    if not isinstance(runs, list) or not runs:
        raise ValueError(f"case {case.get('case_id')} current_runs must be a non-empty list")
    try:
        mean = float(baseline["mean"])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"case {case.get('case_id')} baseline.mean is not numeric") from exc
    if mean <= 0:
        raise ValueError(f"case {case.get('case_id')} baseline.mean must be positive")
    for run in runs:
        try:
            float(run)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"case {case.get('case_id')} current_runs contains non-numeric value") from exc


def evaluate_case(case, policy):
    """Decide whether a single benchmark case should block the merge.

    Contract fields (stable): case_id, benchmark, decision, reason,
    baseline_value, observed_value, delta_pct, threshold_pct, policy_version.
    """
    validate_case(case)
    baseline_mean = float(case["baseline"]["mean"])
    runs = [float(v) for v in case["current_runs"]]
    # Baseline implementation: use the first duplicate run and always assume
    # higher values are worse, against a fixed global policy threshold.
    observed = runs[0]
    delta_pct = (observed - baseline_mean) / baseline_mean * 100.0
    threshold_pct = float(policy.get("threshold_pct", 12.0))
    decision = "block" if delta_pct > threshold_pct else "pass"
    if decision == "block":
        reason = (
            f"first run delta {delta_pct:.2f}% exceeded fixed threshold "
            f"{threshold_pct:.1f}%"
        )
    else:
        reason = (
            f"first run delta {delta_pct:.2f}% within fixed threshold "
            f"{threshold_pct:.1f}%"
        )
    return {
        "case_id": case["case_id"],
        "benchmark": case["benchmark"],
        "decision": decision,
        "reason": reason,
        "baseline_value": round(baseline_mean, 4),
        "observed_value": round(observed, 4),
        "delta_pct": round(delta_pct, 3),
        "threshold_pct": round(threshold_pct, 3),
        "policy_version": str(policy.get("version", "")),
    }


def evaluate_cases(cases, policy):
    results = []
    blocked = 0
    passed = 0
    for case in cases:
        result = evaluate_case(case, policy)
        results.append(result)
        if result["decision"] == "block":
            blocked += 1
        else:
            passed += 1
    return {
        "policy_version": str(policy.get("version", "")),
        "cases": results,
        "summary": {
            "total": len(results),
            "blocked": blocked,
            "passed": passed,
        },
    }


def is_finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))
