"""Deterministic annotation and QA dispatch engine."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext
from typing import Any

__all__ = ["dispatch"]


@dataclass(frozen=True, slots=True)
class _Policy:
    budget_cents: int
    qa_budget_cents: int
    min_quality_score: float
    fairness_max_share: float
    qa_sample_rate: float
    qa_required_domains: frozenset[str]
    qa_min_per_batch: int


@dataclass(frozen=True, slots=True)
class _Annotator:
    id: str
    languages: frozenset[str]
    domains: frozenset[str]
    quality_score: float
    cost_cents_per_task: int
    max_tasks: int
    open_tasks: int
    active: bool


@dataclass(frozen=True, slots=True)
class _Reviewer:
    id: str
    languages: frozenset[str]
    domains: frozenset[str]
    quality_score: float
    cost_cents_per_review: int
    max_reviews: int
    open_reviews: int
    active: bool


@dataclass(frozen=True, slots=True)
class _Task:
    id: str
    language: str
    domain: str
    priority: int
    requires_qa: bool
    original_index: int


def _require_mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _require_list(value: Any, name: str) -> list[Any] | tuple[Any, ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be a list")
    return value


def _field(mapping: dict[str, Any], key: str, context: str) -> Any:
    if key not in mapping:
        raise ValueError(f"missing field '{key}' in {context}")
    return mapping[key]


def _require_string(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _require_int(
    value: Any,
    name: str,
    *,
    minimum: int | None = None,
    positive: bool = False,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if positive and value <= 0:
        raise ValueError(f"{name} must be positive")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _require_quality_score(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    result = float(value)
    if not math.isfinite(result) or result < 0.0 or result > 1.0:
        raise ValueError(f"{name} must be between 0 and 1")
    return result


def _require_ratio(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    result = float(value)
    if not math.isfinite(result) or result <= 0.0 or result > 1.0:
        raise ValueError(f"{name} must be greater than 0 and at most 1")
    return result


def _require_string_set(value: Any, name: str) -> frozenset[str]:
    items = _require_list(value, name)
    result: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            raise ValueError(f"{name} must contain only strings")
        result.add(item)
    return frozenset(result)


def _parse_policy(raw: Any) -> _Policy:
    obj = _require_mapping(raw, "policy")
    return _Policy(
        budget_cents=_require_int(
            _field(obj, "budget_cents", "policy"),
            "policy.budget_cents",
            minimum=0,
        ),
        qa_budget_cents=_require_int(
            _field(obj, "qa_budget_cents", "policy"),
            "policy.qa_budget_cents",
            minimum=0,
        ),
        min_quality_score=_require_quality_score(
            _field(obj, "min_quality_score", "policy"),
            "policy.min_quality_score",
        ),
        fairness_max_share=_require_ratio(
            _field(obj, "fairness_max_share", "policy"),
            "policy.fairness_max_share",
        ),
        qa_sample_rate=_require_ratio(
            _field(obj, "qa_sample_rate", "policy"),
            "policy.qa_sample_rate",
        ),
        qa_required_domains=_require_string_set(
            _field(obj, "qa_required_domains", "policy"),
            "policy.qa_required_domains",
        ),
        qa_min_per_batch=_require_int(
            _field(obj, "qa_min_per_batch", "policy"),
            "policy.qa_min_per_batch",
            minimum=0,
        ),
    )


def _parse_annotator(raw: Any, index: int) -> _Annotator:
    context = f"annotators[{index}]"
    obj = _require_mapping(raw, context)
    return _Annotator(
        id=_require_string(_field(obj, "id", context), f"{context}.id"),
        languages=_require_string_set(
            _field(obj, "languages", context), f"{context}.languages"
        ),
        domains=_require_string_set(
            _field(obj, "domains", context), f"{context}.domains"
        ),
        quality_score=_require_quality_score(
            _field(obj, "quality_score", context), f"{context}.quality_score"
        ),
        cost_cents_per_task=_require_int(
            _field(obj, "cost_cents_per_task", context),
            f"{context}.cost_cents_per_task",
            minimum=0,
        ),
        max_tasks=_require_int(
            _field(obj, "max_tasks", context),
            f"{context}.max_tasks",
            positive=True,
        ),
        open_tasks=_require_int(
            _field(obj, "open_tasks", context),
            f"{context}.open_tasks",
            minimum=0,
        ),
        active=_require_bool(
            _field(obj, "active", context), f"{context}.active"
        ),
    )


def _parse_reviewer(raw: Any, index: int) -> _Reviewer:
    context = f"qa_reviewers[{index}]"
    obj = _require_mapping(raw, context)
    return _Reviewer(
        id=_require_string(_field(obj, "id", context), f"{context}.id"),
        languages=_require_string_set(
            _field(obj, "languages", context), f"{context}.languages"
        ),
        domains=_require_string_set(
            _field(obj, "domains", context), f"{context}.domains"
        ),
        quality_score=_require_quality_score(
            _field(obj, "quality_score", context), f"{context}.quality_score"
        ),
        cost_cents_per_review=_require_int(
            _field(obj, "cost_cents_per_review", context),
            f"{context}.cost_cents_per_review",
            minimum=0,
        ),
        max_reviews=_require_int(
            _field(obj, "max_reviews", context),
            f"{context}.max_reviews",
            positive=True,
        ),
        open_reviews=_require_int(
            _field(obj, "open_reviews", context),
            f"{context}.open_reviews",
            minimum=0,
        ),
        active=_require_bool(
            _field(obj, "active", context), f"{context}.active"
        ),
    )


def _parse_task(raw: Any, index: int) -> _Task:
    context = f"tasks[{index}]"
    obj = _require_mapping(raw, context)
    return _Task(
        id=_require_string(_field(obj, "id", context), f"{context}.id"),
        language=_require_string(
            _field(obj, "language", context), f"{context}.language"
        ),
        domain=_require_string(
            _field(obj, "domain", context), f"{context}.domain"
        ),
        priority=_require_int(
            _field(obj, "priority", context), f"{context}.priority"
        ),
        requires_qa=_require_bool(
            _field(obj, "requires_qa", context), f"{context}.requires_qa"
        ),
        original_index=index,
    )


def dispatch(
    annotators: list[dict[str, Any]],
    qa_reviewers: list[dict[str, Any]],
    tasks: list[dict[str, Any]],
    policy: dict[str, Any],
) -> dict[str, Any]:
    """Assign tasks and QA reviewers without mutating any input object."""

    parsed_policy = _parse_policy(policy)

    raw_annotators = _require_list(annotators, "annotators")
    raw_reviewers = _require_list(qa_reviewers, "qa_reviewers")
    raw_tasks = _require_list(tasks, "tasks")

    parsed_annotators = [
        _parse_annotator(item, index) for index, item in enumerate(raw_annotators)
    ]
    parsed_reviewers = [
        _parse_reviewer(item, index) for index, item in enumerate(raw_reviewers)
    ]
    parsed_tasks = [
        _parse_task(item, index) for index, item in enumerate(raw_tasks)
    ]

    with localcontext() as context:
        context.prec = 50
        cap_decimal = (
            Decimal(str(parsed_policy.fairness_max_share))
            * Decimal(len(parsed_tasks))
        ).to_integral_value(rounding=ROUND_FLOOR)
        fairness_cap = max(1, int(cap_decimal))

        sample_step_decimal = (
            Decimal(1) / Decimal(str(parsed_policy.qa_sample_rate))
        ).to_integral_value(rounding=ROUND_CEILING)
        sample_step = max(1, int(sample_step_decimal))

    ordered_tasks = sorted(
        parsed_tasks,
        key=lambda task: (task.priority, task.original_index),
    )

    annotator_batch_counts = [0] * len(parsed_annotators)
    remaining_annotation_budget = parsed_policy.budget_cents
    total_annotation_cost = 0

    assignments: list[dict[str, Any]] = []
    unassigned: list[dict[str, Any]] = []

    for task in ordered_tasks:
        eligible: list[int] = []
        for index, annotator in enumerate(parsed_annotators):
            if (
                annotator.active
                and task.language in annotator.languages
                and task.domain in annotator.domains
                and annotator.quality_score >= parsed_policy.min_quality_score
                and annotator.open_tasks + annotator_batch_counts[index]
                < annotator.max_tasks
            ):
                eligible.append(index)

        if not eligible:
            unassigned.append(
                {"task_id": task.id, "reason": "no_eligible_annotator"}
            )
            continue

        affordable = [
            index
            for index in eligible
            if parsed_annotators[index].cost_cents_per_task
            <= remaining_annotation_budget
        ]

        if not affordable:
            unassigned.append(
                {"task_id": task.id, "reason": "budget_exhausted"}
            )
            continue

        candidates = [
            index
            for index in affordable
            if annotator_batch_counts[index] < fairness_cap
        ]

        if not candidates:
            unassigned.append(
                {"task_id": task.id, "reason": "fairness_limit"}
            )
            continue

        chosen = min(
            candidates,
            key=lambda index: (
                parsed_annotators[index].open_tasks
                + annotator_batch_counts[index],
                -parsed_annotators[index].quality_score,
                parsed_annotators[index].cost_cents_per_task,
                parsed_annotators[index].id,
                index,
            ),
        )

        annotator = parsed_annotators[chosen]
        cost = annotator.cost_cents_per_task
        annotator_batch_counts[chosen] += 1
        remaining_annotation_budget -= cost
        total_annotation_cost += cost

        assignments.append(
            {
                "_task": task,
                "annotator_id": annotator.id,
                "cost_cents": cost,
                "qa": {
                    "required": False,
                    "status": "not_required",
                    "reviewer_id": None,
                    "cost_cents": None,
                    "reason": None,
                },
            }
        )

    assignment_count = len(assignments)
    qa_required_flags = [False] * assignment_count

    assigned_by_original_index = sorted(
        range(assignment_count),
        key=lambda index: assignments[index]["_task"].original_index,
    )

    for ordinal, assignment_index in enumerate(
        assigned_by_original_index, start=1
    ):
        task = assignments[assignment_index]["_task"]
        if (
            task.requires_qa
            or task.domain in parsed_policy.qa_required_domains
            or ordinal % sample_step == 0
        ):
            qa_required_flags[assignment_index] = True

    if assignment_count > 0:
        required_count = sum(1 for flag in qa_required_flags if flag)
        if required_count < parsed_policy.qa_min_per_batch:
            for assignment_index in assigned_by_original_index:
                if required_count >= parsed_policy.qa_min_per_batch:
                    break
                if not qa_required_flags[assignment_index]:
                    qa_required_flags[assignment_index] = True
                    required_count += 1

    reviewer_batch_counts = [0] * len(parsed_reviewers)
    remaining_qa_budget = parsed_policy.qa_budget_cents
    total_qa_cost = 0

    for assignment_index, record in enumerate(assignments):
        if not qa_required_flags[assignment_index]:
            continue

        task = record["_task"]
        qa = record["qa"]
        qa["required"] = True

        eligible_reviewers: list[int] = []
        for index, reviewer in enumerate(parsed_reviewers):
            if (
                reviewer.active
                and task.language in reviewer.languages
                and (
                    task.domain in reviewer.domains
                    or "*" in reviewer.domains
                )
                and reviewer.quality_score >= parsed_policy.min_quality_score
                and reviewer.open_reviews + reviewer_batch_counts[index]
                < reviewer.max_reviews
            ):
                eligible_reviewers.append(index)

        if not eligible_reviewers:
            qa.update(
                status="unavailable",
                reviewer_id=None,
                cost_cents=None,
                reason="no_qa_reviewer",
            )
            continue

        affordable_reviewers = [
            index
            for index in eligible_reviewers
            if parsed_reviewers[index].cost_cents_per_review
            <= remaining_qa_budget
        ]

        if not affordable_reviewers:
            qa.update(
                status="unavailable",
                reviewer_id=None,
                cost_cents=None,
                reason="qa_budget_exhausted",
            )
            continue

        chosen_reviewer = min(
            affordable_reviewers,
            key=lambda index: (
                parsed_reviewers[index].open_reviews
                + reviewer_batch_counts[index],
                parsed_reviewers[index].cost_cents_per_review,
                parsed_reviewers[index].id,
                index,
            ),
        )

        reviewer = parsed_reviewers[chosen_reviewer]
        review_cost = reviewer.cost_cents_per_review
        reviewer_batch_counts[chosen_reviewer] += 1
        remaining_qa_budget -= review_cost
        total_qa_cost += review_cost

        qa.update(
            status="assigned",
            reviewer_id=reviewer.id,
            cost_cents=review_cost,
            reason=None,
        )

    annotator_counter = Counter(
        record["annotator_id"] for record in assignments
    )
    qa_counter = Counter(
        record["qa"]["reviewer_id"]
        for record in assignments
        if record["qa"]["status"] == "assigned"
    )

    annotator_counts: dict[str, int] = {}
    for annotator in parsed_annotators:
        count = annotator_counter.get(annotator.id, 0)
        if count > 0:
            annotator_counts[annotator.id] = count

    qa_counts: dict[str, int] = {}
    for reviewer in parsed_reviewers:
        count = qa_counter.get(reviewer.id, 0)
        if count > 0:
            qa_counts[reviewer.id] = count

    qa_assigned_count = sum(
        1
        for record in assignments
        if record["qa"]["status"] == "assigned"
    )

    output_assignments = [
        {
            "task_id": record["_task"].id,
            "annotator_id": record["annotator_id"],
            "cost_cents": record["cost_cents"],
            "qa": record["qa"],
        }
        for record in assignments
    ]

    return {
        "assignments": output_assignments,
        "unassigned": unassigned,
        "summary": {
            "total_assignment_cost_cents": total_annotation_cost,
            "total_qa_cost_cents": total_qa_cost,
            "annotator_counts": annotator_counts,
            "qa_counts": qa_counts,
            "qa_assigned_count": qa_assigned_count,
        },
    }
