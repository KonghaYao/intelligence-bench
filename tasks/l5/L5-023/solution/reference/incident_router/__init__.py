"""Incident assignment engine for the incident-router project."""
from __future__ import annotations

import re
from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Any

__all__ = ["assign_incidents"]

_SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
_OFFSET_RE = re.compile(r"([+-])(\d{2}):(\d{2})")
_HHMM_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")


def _require(obj: Any, key: str, context: str) -> Any:
    if not isinstance(obj, dict):
        raise ValueError(f"{context} must be an object")
    if key not in obj:
        raise ValueError(f"{context}: missing field {key!r}")
    return obj[key]


def _expect_list(value: Any, context: str) -> list:
    if not isinstance(value, list):
        raise ValueError(f"{context} must be a list")
    return value


def _str_list(value: Any, context: str) -> list[str]:
    items = _expect_list(value, context)
    result: list[str] = []
    for index, item in enumerate(items):
        if not isinstance(item, str):
            raise ValueError(f"{context}[{index}] must be a string")
        result.append(item)
    return result


def _expect_str(value: Any, context: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{context} must be a string")
    return value


def _expect_int(value: Any, context: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{context} must be an integer")
    return value


def _expect_bool(value: Any, context: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{context} must be a boolean")
    return value


def _parse_offset(value: str, context: str):
    if value == "Z":
        return timezone.utc

    match = _OFFSET_RE.fullmatch(value)
    if match is None:
        raise ValueError(f"{context}: invalid timezone offset {value!r}")

    sign = match.group(1)
    hours = int(match.group(2))
    minutes = int(match.group(3))
    if hours > 23 or minutes > 59:
        raise ValueError(f"{context}: invalid timezone offset {value!r}")

    delta = timedelta(hours=hours, minutes=minutes)
    if sign == "-":
        delta = -delta
    return timezone(delta)


def _parse_hhmm(value: Any, context: str) -> dt_time:
    if not isinstance(value, str):
        raise ValueError(f"{context} must be an HH:MM string")

    match = _HHMM_RE.fullmatch(value)
    if match is None:
        raise ValueError(f"{context}: invalid local time {value!r}")

    return dt_time(int(match.group(1)), int(match.group(2)))


def _parse_timestamp(value: Any, context: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{context} must be an ISO-8601 string")

    text = value
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"

    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{context}: invalid timestamp {value!r}") from exc

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _prepare_services(services: Any) -> list[dict]:
    records = _expect_list(services, "services")
    prepared: list[dict] = []

    for index, record in enumerate(records):
        context = f"services[{index}]"
        service = _expect_str(_require(record, "service", context), f"{context}.service")
        team = _expect_str(_require(record, "team", context), f"{context}.team")
        _require(record, "tier", context)
        allowed_tools = _str_list(
            _require(record, "allowed_tools", context),
            f"{context}.allowed_tools",
        )
        runbook_url = _expect_str(
            _require(record, "runbook_url", context),
            f"{context}.runbook_url",
        )
        raw_escalation = _str_list(
            _require(record, "escalation", context),
            f"{context}.escalation",
        )

        escalation: list[tuple[str, str, str]] = []
        for esc_index, item in enumerate(raw_escalation):
            if item.startswith("team:"):
                kind = "team"
                target = item[len("team:") :]
            elif item.startswith("manager:"):
                kind = "manager"
                target = item[len("manager:") :]
            else:
                raise ValueError(
                    f"{context}.escalation[{esc_index}]: unsupported escalation {item!r}"
                )

            if not target:
                raise ValueError(
                    f"{context}.escalation[{esc_index}]: empty escalation target"
                )
            escalation.append((item, kind, target))

        prepared.append(
            {
                "service": service,
                "team": team,
                "allowed_tools_set": frozenset(allowed_tools),
                "runbook_url": runbook_url,
                "escalation": tuple(escalation),
            }
        )

    return prepared


def _prepare_engineers(engineers: Any) -> list[dict]:
    records = _expect_list(engineers, "engineers")
    prepared: list[dict] = []

    for index, record in enumerate(records):
        context = f"engineers[{index}]"
        engineer_id = _expect_str(
            _require(record, "id", context),
            f"{context}.id",
        )
        teams = _str_list(
            _require(record, "teams", context),
            f"{context}.teams",
        )
        skills = _str_list(
            _require(record, "skills", context),
            f"{context}.skills",
        )
        tools = _str_list(
            _require(record, "tools", context),
            f"{context}.tools",
        )
        timezone_value = _expect_str(
            _require(record, "timezone", context),
            f"{context}.timezone",
        )
        engineer_timezone = _parse_offset(
            timezone_value,
            f"{context}.timezone",
        )

        shift = _require(record, "shift_local", context)
        if not isinstance(shift, dict):
            raise ValueError(f"{context}.shift_local must be an object")
        shift_context = f"{context}.shift_local"
        shift_start = _parse_hhmm(
            _require(shift, "start", shift_context),
            f"{shift_context}.start",
        )
        shift_end = _parse_hhmm(
            _require(shift, "end", shift_context),
            f"{shift_context}.end",
        )

        max_concurrent = _expect_int(
            _require(record, "max_concurrent", context),
            f"{context}.max_concurrent",
        )
        open_incidents = _expect_int(
            _require(record, "open_incidents", context),
            f"{context}.open_incidents",
        )
        hourly_cost_cents = _expect_int(
            _require(record, "hourly_cost_cents", context),
            f"{context}.hourly_cost_cents",
        )
        oncall = _expect_bool(
            _require(record, "oncall", context),
            f"{context}.oncall",
        )

        prepared.append(
            {
                "index": index,
                "id": engineer_id,
                "teams_set": frozenset(teams),
                "skills_set": frozenset(skills),
                "tools_set": frozenset(tools),
                "timezone": engineer_timezone,
                "shift_start": shift_start,
                "shift_end": shift_end,
                "max_concurrent": max_concurrent,
                "open_incidents": open_incidents,
                "hourly_cost_cents": hourly_cost_cents,
                "oncall": oncall,
            }
        )

    return prepared


def _prepare_incidents(incidents: Any) -> list[dict]:
    records = _expect_list(incidents, "incidents")
    prepared: list[dict] = []

    for index, record in enumerate(records):
        context = f"incidents[{index}]"
        incident_id = _expect_str(
            _require(record, "id", context),
            f"{context}.id",
        )
        service = _expect_str(
            _require(record, "service", context),
            f"{context}.service",
        )
        severity = _expect_str(
            _require(record, "severity", context),
            f"{context}.severity",
        )
        if severity not in _SEVERITY_RANK:
            raise ValueError(f"{context}: unsupported severity {severity!r}")

        timestamp = _parse_timestamp(
            _require(record, "timestamp", context),
            f"{context}.timestamp",
        )
        skills = _str_list(
            _require(record, "required_skills", context),
            f"{context}.required_skills",
        )
        raw_tools = _str_list(
            _require(record, "required_tools", context),
            f"{context}.required_tools",
        )

        tools: list[str] = []
        seen_tools: set[str] = set()
        for tool in raw_tools:
            if tool not in seen_tools:
                seen_tools.add(tool)
                tools.append(tool)

        prepared.append(
            {
                "index": index,
                "id": incident_id,
                "service": service,
                "severity": severity,
                "timestamp": timestamp,
                "required_skills": frozenset(skills),
                "required_tools": tuple(tools),
            }
        )

    return prepared


def _on_shift(engineer: dict, timestamp_utc: datetime) -> bool:
    local_time = timestamp_utc.astimezone(engineer["timezone"]).time()
    start = engineer["shift_start"]
    end = engineer["shift_end"]

    if start > end:
        return local_time >= start or local_time < end
    return start <= local_time < end


def assign_incidents(services: Any, engineers: Any, incidents: Any) -> dict:
    """Assign incidents without mutating any of the provided inputs."""

    service_records = _prepare_services(services)
    engineer_records = _prepare_engineers(engineers)
    incident_records = _prepare_incidents(incidents)

    services_by_name: dict[str, dict] = {}
    for service_record in service_records:
        services_by_name.setdefault(service_record["service"], service_record)

    engineers_by_id: dict[str, dict] = {}
    for engineer_record in engineer_records:
        engineers_by_id.setdefault(engineer_record["id"], engineer_record)

    occupancy = [record["open_incidents"] for record in engineer_records]

    ordered_incidents = sorted(
        incident_records,
        key=lambda incident: (
            _SEVERITY_RANK[incident["severity"]],
            incident["timestamp"],
            incident["id"],
        ),
    )

    assignments: list[dict] = []
    unassigned: list[dict] = []

    for incident in ordered_incidents:
        incident_id = incident["id"]
        service = services_by_name.get(incident["service"])

        if service is None:
            unassigned.append(
                {"incident_id": incident_id, "reason": "unknown_service"}
            )
            continue

        required_tools = incident["required_tools"]
        allowed_tools = service["allowed_tools_set"]
        if any(tool not in allowed_tools for tool in required_tools):
            unassigned.append(
                {"incident_id": incident_id, "reason": "tool_not_allowed"}
            )
            continue

        required_skills = incident["required_skills"]
        timestamp = incident["timestamp"]

        def team_candidates(team_name: str) -> list[dict]:
            candidates: list[dict] = []
            for engineer in engineer_records:
                if team_name not in engineer["teams_set"]:
                    continue
                if not engineer["oncall"]:
                    continue
                if not _on_shift(engineer, timestamp):
                    continue
                if not required_skills.issubset(engineer["skills_set"]):
                    continue
                if any(
                    tool not in engineer["tools_set"]
                    for tool in required_tools
                ):
                    continue
                if occupancy[engineer["index"]] >= engineer["max_concurrent"]:
                    continue
                candidates.append(engineer)

            candidates.sort(
                key=lambda engineer: (
                    occupancy[engineer["index"]],
                    engineer["hourly_cost_cents"],
                    engineer["id"],
                )
            )
            return candidates

        def manager_candidates(engineer_id: str) -> list[dict]:
            engineer = engineers_by_id.get(engineer_id)
            if engineer is None:
                return []
            if not engineer["oncall"]:
                return []
            if not _on_shift(engineer, timestamp):
                return []
            if any(
                tool not in engineer["tools_set"]
                for tool in required_tools
            ):
                return []
            if occupancy[engineer["index"]] >= engineer["max_concurrent"]:
                return []
            return [engineer]

        stages: list[tuple[str, str, str]] = [
            ("owner_team", "team", service["team"])
        ]
        stages.extend(service["escalation"])

        needed = 2 if incident["severity"] == "P0" else 1
        chosen: list[dict] | None = None
        chosen_stage: str | None = None

        for stage_name, kind, target in stages:
            if kind == "team":
                candidates = team_candidates(target)
            else:
                candidates = manager_candidates(target)

            if len(candidates) >= needed:
                chosen = candidates[:needed]
                chosen_stage = stage_name
                break

        if chosen is None:
            unassigned.append(
                {
                    "incident_id": incident_id,
                    "reason": "insufficient_responders",
                }
            )
            continue

        primary = chosen[0]
        occupancy[primary["index"]] += 1

        secondary: dict | None = None
        if needed == 2:
            secondary = chosen[1]
            occupancy[secondary["index"]] += 1

        tools_output = list(required_tools)
        assignments.append(
            {
                "incident_id": incident_id,
                "severity": incident["severity"],
                "stage": chosen_stage,
                "primary": {
                    "engineer_id": primary["id"],
                    "tools": list(tools_output),
                },
                "secondary": None
                if secondary is None
                else {
                    "engineer_id": secondary["id"],
                    "tools": list(tools_output),
                },
                "runbook_url": service["runbook_url"],
            }
        )

    return {"assignments": assignments, "unassigned": unassigned}
