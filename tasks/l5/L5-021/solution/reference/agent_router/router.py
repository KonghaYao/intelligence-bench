"""Core task routing implementation."""

from __future__ import annotations

from typing import Any


def route_tasks(agents: list[dict], tasks: list[dict]) -> dict:
    """Assign tasks to agents without modifying the input objects.

    Tasks are processed by ascending priority and original input order.
    Results are emitted in the original task input order.
    """
    remaining = [agent["max_tasks"] for agent in agents]
    agent_skills = [set(agent["skills"]) for agent in agents]
    agent_tools = [set(agent["tools"]) for agent in agents]

    outcomes: list[tuple[str, dict[str, Any]] | None] = [None] * len(tasks)

    processing_order = sorted(
        range(len(tasks)),
        key=lambda index: (tasks[index]["priority"], index),
    )

    for task_index in processing_order:
        task = tasks[task_index]
        required_skills = set(task["required_skills"])
        required_tools = set(task["required_tools"])

        capable_agents: list[int] = []
        for agent_index, agent in enumerate(agents):
            if agent["online"] is not True:
                continue
            if not required_skills.issubset(agent_skills[agent_index]):
                continue
            if not required_tools.issubset(agent_tools[agent_index]):
                continue
            if agent["cost_per_task"] > task["max_cost"]:
                continue
            if agent["latency_ms"] > task["max_latency_ms"]:
                continue
            capable_agents.append(agent_index)

        if not capable_agents:
            outcomes[task_index] = (
                "unassigned",
                {
                    "task_id": task["id"],
                    "reason": "no_capable_agent",
                },
            )
            continue

        available_agents = [
            agent_index
            for agent_index in capable_agents
            if remaining[agent_index] > 0
        ]

        if not available_agents:
            outcomes[task_index] = (
                "unassigned",
                {
                    "task_id": task["id"],
                    "reason": "capacity_exhausted",
                },
            )
            continue

        selected_index = min(
            available_agents,
            key=lambda index: (
                agents[index]["cost_per_task"],
                agents[index]["latency_ms"],
                agents[index]["id"],
            ),
        )
        selected_agent = agents[selected_index]
        remaining[selected_index] -= 1

        outcomes[task_index] = (
            "assigned",
            {
                "task_id": task["id"],
                "agent_id": selected_agent["id"],
                "tools": list(task["required_tools"]),
                "estimated_cost": selected_agent["cost_per_task"],
                "estimated_latency_ms": selected_agent["latency_ms"],
            },
        )

    assignments: list[dict[str, Any]] = []
    unassigned: list[dict[str, Any]] = []

    for outcome in outcomes:
        if outcome is None:
            continue
        kind, entry = outcome
        if kind == "assigned":
            assignments.append(entry)
        else:
            unassigned.append(entry)

    return {
        "assignments": assignments,
        "unassigned": unassigned,
    }
