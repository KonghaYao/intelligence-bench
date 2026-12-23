"""Recalibrated performance gate decision logic.

Changes relative to baseline:
- aggregates duplicate runs with a robust median instead of trusting the first run
- estimates noise from baseline variability and repeat dispersion
- derives an adaptive threshold from noise and documented FP/FN cost weights
- respects metric direction (higher_is_worse / lower_is_worse)
- requires majority consistency across repeats before blocking
"""

from __future__ import annotations

import math
import statistics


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


def _is_lower_worse(direction):
    text = str(direction or "higher_is_worse").strip().lower()
    return text in (
        "lower_is_worse",
        "lower",
        "down_is_worse",
        "decrease_is_worse",
        "lower_better",
    )


def evaluate_case(case, policy):
    """Decide whether a single benchmark case should block the merge.

    Contract fields (stable): case_id, benchmark, decision, reason,
    baseline_value, observed_value, delta_pct, threshold_pct, policy_version.
    """
    validate_case(case)
    baseline = case["baseline"]
    baseline_mean = float(baseline["mean"])
    try:
        baseline_stdev = abs(float(baseline.get("stdev", 0.0) or 0.0))
    except (TypeError, ValueError):
        baseline_stdev = 0.0

    runs = [float(v) for v in case["current_runs"]]
    sorted_runs = sorted(runs)
    n = len(sorted_runs)
    agg = statistics.median(sorted_runs)
    lower_worse = _is_lower_worse(case.get("direction"))

    def worse_delta(value):
        if lower_worse:
            return (baseline_mean - value) / baseline_mean * 100.0
        return (value - baseline_mean) / baseline_mean * 100.0

    delta_pct = worse_delta(agg)
    worse_count = sum(1 for value in runs if worse_delta(value) > 0.0)
    worse_fraction = worse_count / float(n)

    base_cv = baseline_stdev / baseline_mean * 100.0 if baseline_mean > 0 else 0.0
    if n >= 2 and agg > 0:
        deviations = [abs(value - agg) for value in runs]
        robust_sigma = statistics.median(deviations) * 1.4826
        robust_cv = robust_sigma / agg * 100.0
        raw_cv = statistics.pstdev(runs) / agg * 100.0
        repeat_cv = max(robust_cv, raw_cv * 0.5)
    else:
        repeat_cv = 0.0
    noise_cv = math.sqrt(base_cv * base_cv + repeat_cv * repeat_cv)

    weights = policy.get("cost_weights") or {}
    try:
        fp_weight = float(weights.get("false_positive", 3.0))
        fn_weight = float(weights.get("false_negative", 4.0))
    except (TypeError, ValueError):
        fp_weight, fn_weight = 3.0, 4.0
    if fp_weight <= 0:
        fp_weight = 1.0
    cost_ratio = fn_weight / fp_weight
    cost_ratio = max(0.5, min(cost_ratio, 4.0))
    noise_factor = 2.0 + 0.25 * cost_ratio
    try:
        min_effect = float(policy.get("min_effect_pct", 3.0))
    except (TypeError, ValueError):
        min_effect = 3.0
    threshold_pct = max(min_effect, min(60.0, noise_factor * noise_cv + 0.5))

    consistent = n == 1 or worse_fraction >= 0.6
    decision = "block" if (delta_pct > threshold_pct and consistent) else "pass"
    direction_label = "lower_is_worse" if lower_worse else "higher_is_worse"
    if decision == "block":
        reason = (
            f"median delta {delta_pct:.2f}% ({worse_count}/{n} repeats worse, "
            f"{direction_label}) exceeded adaptive bound {threshold_pct:.2f}% "
            f"(baseline noise {base_cv:.2f}%, repeat noise {repeat_cv:.2f}%)"
        )
    else:
        if consistent:
            reason = (
                f"median delta {delta_pct:.2f}% ({worse_count}/{n} repeats worse, "
                f"{direction_label}) within adaptive bound {threshold_pct:.2f}% "
                f"(baseline noise {base_cv:.2f}%, repeat noise {repeat_cv:.2f}%)"
            )
        else:
            reason = (
                f"median delta {delta_pct:.2f}% but only {worse_count}/{n} repeats worse "
                f"({direction_label}); below 60% consistency bound "
                f"{threshold_pct:.2f}% (baseline noise {base_cv:.2f}%, repeat noise {repeat_cv:.2f}%)"
            )
    return {
        "case_id": case["case_id"],
        "benchmark": case["benchmark"],
        "decision": decision,
        "reason": reason,
        "baseline_value": round(baseline_mean, 4),
        "observed_value": round(agg, 4),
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
