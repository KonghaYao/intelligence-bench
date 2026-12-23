"""Report rendering helpers for perfgate."""

from __future__ import annotations


def render_text(report):
    lines = []
    summary = report["summary"]
    lines.append(
        f"policy={report.get('policy_version', '')} total={summary['total']} "
        f"blocked={summary['blocked']} passed={summary['passed']}"
    )
    for item in report["cases"]:
        lines.append(
            f"{item['case_id']} {item['decision']} "
            f"baseline={item['baseline_value']} observed={item['observed_value']} "
            f"delta={item['delta_pct']}% threshold={item['threshold_pct']}% :: {item['reason']}"
        )
    return "\n".join(lines)
