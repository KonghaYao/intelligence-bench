"""Archive summary report."""

from __future__ import annotations

from pathlib import Path


def build_report(archive_root: Path) -> dict:
    services: dict[str, dict[str, int]] = {}
    quarantined = 0
    if archive_root.is_dir():
        for path in sorted(archive_root.rglob("*.jsonl")):
            rel = path.relative_to(archive_root)
            parts = rel.parts
            if not parts:
                continue
            if parts[0] == "_quarantine":
                with path.open("r", encoding="utf-8") as fh:
                    quarantined += sum(1 for line in fh if line.strip())
                continue
            if len(parts) != 3:
                continue
            service = parts[0]
            entry = services.setdefault(service, {"records": 0, "hours": 0})
            entry["hours"] += 1
            with path.open("r", encoding="utf-8") as fh:
                entry["records"] += sum(1 for line in fh if line.strip())
    total = sum(item["records"] for item in services.values())
    return {
        "services": services,
        "total_records": total,
        "quarantined": quarantined,
    }
