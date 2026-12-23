"""Optimistic-lock ticket routing state machine using only the Python standard library."""

from __future__ import annotations

import copy
import json

__all__ = ["TicketRouter"]


class TicketRouter:
    """Coordinate ticket claims, failures, offline agents, and duplicate merges."""

    _CLOSED_STATUSES = {"merged", "escalated"}

    def __init__(self, config: dict):
        config = config or {}
        self.max_dispatch_attempts = int(config.get("max_dispatch_attempts", 3))

        self.agents: dict[str, dict] = {}
        for raw in config.get("agents", []) or []:
            agent_id = raw["id"]
            skills = raw.get("skills", [])
            if isinstance(skills, str):
                skills = [skills]
            self.agents[agent_id] = {
                "id": agent_id,
                "skills": set(skills),
                "capacity": int(raw.get("capacity", 1)),
                "online": bool(raw.get("online", True)),
            }

        self.tickets: dict[str, dict] = {}
        for raw in config.get("tickets", []) or []:
            ticket_id = raw["id"]
            messages = []
            for message in raw.get("messages", []) or []:
                messages.append(
                    {
                        "seq": message.get("seq", 0),
                        "text": message.get("text", ""),
                    }
                )
            assignee = raw.get("assignee")
            status = raw.get("status")
            if status is None:
                status = "assigned" if assignee is not None else "open"
            self.tickets[ticket_id] = {
                "id": ticket_id,
                "group": raw.get("group", ""),
                "created_at": raw.get("created_at", 0),
                "messages": messages,
                "version": int(raw.get("version", 0)),
                "dispatch_count": int(raw.get("dispatch_count", 0)),
                "status": status,
                "assignee": assignee,
                "merged_into": raw.get("merged_into"),
            }

        self.conflicts: list[dict] = []
        self.reassignments: list[dict] = []
        self.escalations: list[dict] = []
        self.merges: list[dict] = []
        self._merged_pairs: dict[tuple[str, str], dict] = {}

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _message_sort_key(message: dict):
        seq = message.get("seq", 0)
        text = str(message.get("text", ""))
        if isinstance(seq, (int, float)):
            return (0, seq, text)
        return (1, str(seq), text)

    @staticmethod
    def _canonical_sort_key(ticket: dict):
        created_at = ticket.get("created_at", 0)
        ticket_id = ticket.get("id", "")
        if isinstance(created_at, (int, float)):
            return (0, created_at, ticket_id)
        if isinstance(created_at, str):
            return (1, created_at, ticket_id)
        return (2, str(created_at), ticket_id)

    def _active_count(self, agent_id: str) -> int:
        count = 0
        for ticket in self.tickets.values():
            if (
                ticket.get("assignee") == agent_id
                and ticket.get("status") not in self._CLOSED_STATUSES
            ):
                count += 1
        return count

    def _eligibility_reason(self, agent_id: str, ticket: dict) -> str | None:
        agent = self.agents.get(agent_id)
        if agent is None:
            return "unknown_agent"
        if not agent["online"]:
            return "agent_offline"
        if ticket.get("group") not in agent["skills"]:
            return "missing_skill"
        if self._active_count(agent_id) >= agent["capacity"]:
            return "capacity_full"
        return None

    def _select_agent(
        self,
        ticket: dict,
        exclude_ids: set[str] | None = None,
    ) -> str | None:
        exclude_ids = exclude_ids or set()
        candidates = []
        for agent_id, agent in self.agents.items():
            if agent_id in exclude_ids:
                continue
            if not agent["online"]:
                continue
            if ticket.get("group") not in agent["skills"]:
                continue
            active = self._active_count(agent_id)
            if active >= agent["capacity"]:
                continue
            candidates.append((active, agent_id))
        if not candidates:
            return None
        candidates.sort()
        return candidates[0][1]

    def _record_conflict(self, conflict_type: str, **details) -> dict:
        record = {"type": conflict_type, "kind": conflict_type}
        record.update(details)
        self.conflicts.append(record)
        return record

    def _record_reassignment(
        self,
        ticket: dict,
        from_agent: str | None,
        to_agent: str,
        reason: str,
    ) -> None:
        self.reassignments.append(
            {
                "ticket_id": ticket["id"],
                "from": from_agent,
                "to": to_agent,
                "from_agent": from_agent,
                "to_agent": to_agent,
                "reason": reason,
                "version": ticket["version"],
                "dispatch_count": ticket["dispatch_count"],
            }
        )

    def _record_escalation(
        self,
        ticket: dict,
        reason: str,
        agent_id: str | None = None,
    ) -> None:
        self.escalations.append(
            {
                "ticket_id": ticket["id"],
                "agent_id": agent_id,
                "reason": reason,
                "version": ticket["version"],
                "dispatch_count": ticket["dispatch_count"],
            }
        )

    def _ok_result(self, ticket: dict, **extra) -> dict:
        result = {
            "success": True,
            "ok": True,
            "ticket_id": ticket["id"],
            "status": ticket["status"],
            "assignee": ticket["assignee"],
            "version": ticket["version"],
            "dispatch_count": ticket["dispatch_count"],
        }
        result.update(extra)
        return result

    def _fail_result(
        self,
        ticket_id: str,
        reason: str,
        ticket: dict | None = None,
        **extra,
    ) -> dict:
        result = {
            "success": False,
            "ok": False,
            "ticket_id": ticket_id,
            "reason": reason,
            "error": reason,
        }
        if ticket is not None:
            result.update(
                {
                    "status": ticket["status"],
                    "assignee": ticket["assignee"],
                    "version": ticket["version"],
                    "dispatch_count": ticket["dispatch_count"],
                }
            )
        result.update(extra)
        return result

    # ------------------------------------------------------------------
    # Public operations
    # ------------------------------------------------------------------

    def claim(self, ticket_id: str, agent_id: str, expected_version: int) -> dict:
        ticket = self.tickets.get(ticket_id)
        if ticket is None:
            return self._fail_result(ticket_id, "ticket_not_found")

        # Re-claiming a ticket already held by the same agent is idempotent.
        if (
            ticket["assignee"] == agent_id
            and ticket["status"] not in self._CLOSED_STATUSES
        ):
            return self._ok_result(
                ticket,
                agent_id=agent_id,
                winner=agent_id,
                idempotent=True,
            )

        if ticket["status"] == "merged":
            return self._fail_result(
                ticket_id,
                "already_merged",
                ticket,
                merged_into=ticket.get("merged_into"),
            )

        if ticket["assignee"] is not None:
            return self._fail_result(
                ticket_id,
                "already_assigned",
                ticket,
                winner=ticket["assignee"],
            )

        if ticket["status"] != "open":
            return self._fail_result(ticket_id, "ticket_not_open", ticket)

        if agent_id not in self.agents:
            return self._fail_result(ticket_id, "unknown_agent", ticket)

        conflict_record = None
        retried_latest = False
        if ticket["version"] != expected_version:
            conflict_record = self._record_conflict(
                "version_mismatch",
                operation="claim",
                ticket_id=ticket_id,
                agent_id=agent_id,
                expected_version=expected_version,
                actual_version=ticket["version"],
                resolved=False,
            )
            retried_latest = True

            # Revalidate against the latest state before proceeding.
            if ticket["assignee"] is not None:
                return self._fail_result(
                    ticket_id,
                    "already_assigned",
                    ticket,
                    winner=ticket["assignee"],
                )
            if ticket["status"] != "open":
                return self._fail_result(ticket_id, "ticket_not_open", ticket)

        if ticket["dispatch_count"] >= self.max_dispatch_attempts:
            return self._fail_result(ticket_id, "max_dispatch_attempts", ticket)

        eligibility_reason = self._eligibility_reason(agent_id, ticket)
        if eligibility_reason is not None:
            return self._fail_result(ticket_id, eligibility_reason, ticket)

        ticket["assignee"] = agent_id
        ticket["status"] = "assigned"
        ticket["version"] += 1
        ticket["dispatch_count"] += 1

        extra = {
            "agent_id": agent_id,
            "winner": agent_id,
            "idempotent": False,
        }
        if retried_latest:
            extra["conflict_resolved"] = "retried_latest"
            if conflict_record is not None:
                conflict_record["resolved"] = True

        return self._ok_result(ticket, **extra)

    def report_failure(
        self,
        ticket_id: str,
        agent_id: str,
        kind: str,
        expected_version: int,
    ) -> dict:
        ticket = self.tickets.get(ticket_id)
        if ticket is None:
            return self._fail_result(ticket_id, "ticket_not_found")

        bad_assignee = ticket["assignee"] != agent_id
        bad_version = ticket["version"] != expected_version

        if bad_assignee:
            self._record_conflict(
                "assignee_mismatch",
                operation="report_failure",
                ticket_id=ticket_id,
                agent_id=agent_id,
                expected_assignee=ticket["assignee"],
                actual_version=ticket["version"],
            )
        if bad_version:
            self._record_conflict(
                "version_mismatch",
                operation="report_failure",
                ticket_id=ticket_id,
                agent_id=agent_id,
                expected_version=expected_version,
                actual_version=ticket["version"],
            )

        if bad_assignee:
            return self._fail_result(ticket_id, "not_assignee", ticket)
        if bad_version:
            return self._fail_result(ticket_id, "version_mismatch", ticket)

        if kind not in ("transient", "permanent"):
            return self._fail_result(ticket_id, "invalid_failure_kind", ticket)

        old_agent = agent_id

        # Release first; all subsequent paths are one transaction and add one version.
        ticket["assignee"] = None
        ticket["status"] = "open"

        if kind == "permanent":
            ticket["status"] = "escalated"
            ticket["version"] += 1
            self._record_escalation(ticket, "permanent_failure", old_agent)
            return self._ok_result(
                ticket,
                agent_id=agent_id,
                action="escalated",
                reassigned=False,
            )

        if ticket["dispatch_count"] >= self.max_dispatch_attempts:
            ticket["status"] = "escalated"
            ticket["version"] += 1
            self._record_escalation(ticket, "max_dispatch_attempts", old_agent)
            return self._ok_result(
                ticket,
                agent_id=agent_id,
                action="escalated",
                reassigned=False,
            )

        # Prefer any agent other than the one that just failed.
        chosen = self._select_agent(ticket, exclude_ids={old_agent})
        if chosen is None:
            # Returning to the original agent is allowed only as a fallback.
            chosen = self._select_agent(ticket)

        if chosen is not None:
            ticket["assignee"] = chosen
            ticket["status"] = "assigned"
            ticket["version"] += 1
            ticket["dispatch_count"] += 1
            self._record_reassignment(ticket, old_agent, chosen, f"failure_{kind}")
            action = "returned_to_same" if chosen == old_agent else "reassigned"
            return self._ok_result(
                ticket,
                agent_id=agent_id,
                assigned_to=chosen,
                action=action,
                reassigned=True,
            )

        ticket["version"] += 1
        return self._ok_result(
            ticket,
            agent_id=agent_id,
            action="reopened",
            reassigned=False,
        )

    def agent_offline(self, agent_id: str) -> list:
        agent = self.agents.get(agent_id)
        if agent is None:
            return []

        agent["online"] = False

        affected_ids = sorted(
            ticket_id
            for ticket_id, ticket in self.tickets.items()
            if ticket.get("assignee") == agent_id
        )

        results: list[dict] = []
        for ticket_id in affected_ids:
            ticket = self.tickets[ticket_id]
            if ticket.get("assignee") != agent_id:
                continue

            old_agent = agent_id
            ticket["assignee"] = None
            ticket["status"] = "open"

            if ticket["dispatch_count"] >= self.max_dispatch_attempts:
                ticket["status"] = "escalated"
                ticket["version"] += 1
                self._record_escalation(
                    ticket,
                    "max_dispatch_attempts_on_agent_offline",
                    old_agent,
                )
                results.append(
                    self._ok_result(
                        ticket,
                        agent_id=old_agent,
                        action="escalated",
                        reassigned=False,
                    )
                )
                continue

            chosen = self._select_agent(ticket)
            if chosen is not None:
                ticket["assignee"] = chosen
                ticket["status"] = "assigned"
                ticket["version"] += 1
                ticket["dispatch_count"] += 1
                self._record_reassignment(
                    ticket,
                    old_agent,
                    chosen,
                    "agent_offline",
                )
                results.append(
                    self._ok_result(
                        ticket,
                        agent_id=old_agent,
                        assigned_to=chosen,
                        action="reassigned",
                        reassigned=True,
                    )
                )
            else:
                ticket["version"] += 1
                results.append(
                    self._ok_result(
                        ticket,
                        agent_id=old_agent,
                        action="reopened",
                        reassigned=False,
                    )
                )

        return results

    def _already_merged_result(self, pair_key: tuple[str, str]) -> dict:
        info = self._merged_pairs.get(pair_key, {})
        canonical_id = info.get("canonical_id")
        duplicate_id = info.get("duplicate_id")
        result = {
            "success": True,
            "ok": True,
            "already_merged": True,
            "result": "already_merged",
            "status": "already_merged",
            "canonical_id": canonical_id,
            "duplicate_id": duplicate_id,
            "merged_into": canonical_id,
        }
        canonical = self.tickets.get(canonical_id) if canonical_id else None
        if canonical is not None:
            result["version"] = canonical["version"]
            result["assignee"] = canonical["assignee"]
        return result

    def merge_duplicates(self, ticket_a: str, ticket_b: str) -> dict:
        if ticket_a == ticket_b:
            return self._fail_result(ticket_a, "same_ticket")

        ta = self.tickets.get(ticket_a)
        tb = self.tickets.get(ticket_b)
        if ta is None or tb is None:
            missing = ticket_a if ta is None else ticket_b
            return self._fail_result(missing, "ticket_not_found")

        pair_key = tuple(sorted((ticket_a, ticket_b)))
        if pair_key in self._merged_pairs:
            return self._already_merged_result(pair_key)

        # Handle pre-existing or manually supplied merged_into relationships.
        if ta.get("merged_into") == ticket_b or tb.get("merged_into") == ticket_a:
            canonical_id = ticket_b if ta.get("merged_into") == ticket_b else ticket_a
            duplicate_id = ticket_a if canonical_id == ticket_b else ticket_b
            self._merged_pairs[pair_key] = {
                "canonical_id": canonical_id,
                "duplicate_id": duplicate_id,
            }
            return self._already_merged_result(pair_key)

        if ta.get("status") == "merged" or tb.get("status") == "merged":
            return self._fail_result(
                ticket_a,
                "already_merged_elsewhere",
                ta if ta.get("status") == "merged" else tb,
            )

        if self._canonical_sort_key(ta) <= self._canonical_sort_key(tb):
            canonical, duplicate = ta, tb
        else:
            canonical, duplicate = tb, ta

        canonical_id = canonical["id"]
        duplicate_id = duplicate["id"]

        # Merge messages by (seq, text), deduplicate, and sort.
        merged_by_key: dict[tuple, dict] = {}
        for message in canonical["messages"] + duplicate["messages"]:
            seq = message.get("seq", 0)
            text = message.get("text", "")
            merged_by_key[(seq, text)] = {"seq": seq, "text": text}
        canonical["messages"] = sorted(
            merged_by_key.values(),
            key=self._message_sort_key,
        )

        canonical_assignee = canonical.get("assignee")
        duplicate_assignee = duplicate.get("assignee")
        assignment_conflict = False

        if (
            canonical_assignee is not None
            and duplicate_assignee is not None
            and canonical_assignee != duplicate_assignee
        ):
            assignment_conflict = True
            self._record_conflict(
                "assignment_conflict",
                operation="merge_duplicates",
                canonical_id=canonical_id,
                duplicate_id=duplicate_id,
                canonical_assignee=canonical_assignee,
                duplicate_assignee=duplicate_assignee,
            )

        # The duplicate is closed and its assignment released.
        duplicate["assignee"] = None
        duplicate["status"] = "merged"
        duplicate["merged_into"] = canonical_id

        # If canonical was unassigned, transfer the duplicate's agent when qualified.
        if (
            canonical.get("assignee") is None
            and duplicate_assignee is not None
            and canonical.get("status") not in ("escalated", "merged")
        ):
            reason = self._eligibility_reason(duplicate_assignee, canonical)
            if reason is None:
                canonical["assignee"] = duplicate_assignee
                canonical["status"] = "assigned"

        canonical["version"] += 1

        self._merged_pairs[pair_key] = {
            "canonical_id": canonical_id,
            "duplicate_id": duplicate_id,
        }
        self.merges.append(
            {
                "canonical_id": canonical_id,
                "duplicate_id": duplicate_id,
                "version": canonical["version"],
                "message_count": len(canonical["messages"]),
                "assignment_conflict": assignment_conflict,
            }
        )

        return {
            "success": True,
            "ok": True,
            "already_merged": False,
            "result": "merged",
            "status": "merged",
            "canonical_id": canonical_id,
            "duplicate_id": duplicate_id,
            "merged_into": canonical_id,
            "version": canonical["version"],
            "assignee": canonical["assignee"],
            "assignment_conflict": assignment_conflict,
        }

    def snapshot(self) -> dict:
        ticket_records = []
        for ticket_id in sorted(self.tickets):
            ticket = self.tickets[ticket_id]
            messages = sorted(
                copy.deepcopy(ticket["messages"]),
                key=self._message_sort_key,
            )
            ticket_records.append(
                {
                    "id": ticket["id"],
                    "status": ticket["status"],
                    "assignee": ticket["assignee"],
                    "version": ticket["version"],
                    "dispatch_count": ticket["dispatch_count"],
                    "messages": messages,
                    "merged_into": ticket.get("merged_into"),
                }
            )

        agent_records = []
        for agent_id in sorted(self.agents):
            agent = self.agents[agent_id]
            agent_records.append(
                {
                    "id": agent["id"],
                    "online": agent["online"],
                    "capacity": agent["capacity"],
                    "active_count": self._active_count(agent_id),
                }
            )

        def sorted_records(records: list[dict]) -> list[dict]:
            copied = copy.deepcopy(records)
            return sorted(
                copied,
                key=lambda item: json.dumps(
                    item,
                    sort_keys=True,
                    ensure_ascii=False,
                    default=str,
                ),
            )

        return {
            "tickets": ticket_records,
            "agents": agent_records,
            "conflicts": sorted_records(self.conflicts),
            "reassignments": sorted_records(self.reassignments),
            "escalations": sorted_records(self.escalations),
            "merges": sorted_records(self.merges),
        }
