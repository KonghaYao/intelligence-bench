"""Saga coordinator implemented with the Python standard library only."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

__all__ = ["execute_saga"]

_ACTION_OUTCOMES = {"ok", "transient", "permanent", "unknown"}
_COMPENSATION_OUTCOMES = {
    "ok",
    "already_compensated",
    "transient",
    "permanent",
}


def _status_of(result: Any) -> Optional[str]:
    if isinstance(result, dict):
        status = result.get("status")
        if isinstance(status, str):
            return status
    return None


def _exception_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _manual_review(step: Any, reason: str, details: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {"step": step, "reason": reason, "details": details or {}}


def execute_saga(saga: dict, steps: list[dict], max_attempts: int = 2) -> dict:
    """Execute a saga with retries, queries, compensation, and manual escalation.

    All callbacks are isolated so business-level failures or exceptions are
    represented in the returned report rather than raised to the caller.
    """
    try:
        attempt_limit = int(max_attempts)
    except (TypeError, ValueError):
        attempt_limit = 2
    if attempt_limit < 1:
        attempt_limit = 1

    if isinstance(saga, dict):
        saga_id = saga.get("saga_id")
        if saga_id is None:
            saga_id = saga.get("id")
    else:
        saga_id = None

    report: Dict[str, Any] = {
        "saga_id": saga_id,
        "status": "completed",
        "completed_steps": [],
        "attempts": [],
        "queries": [],
        "compensations": [],
        "manual_review": None,
    }

    try:
        step_list = list(steps)
    except TypeError:
        step_list = []

    # Each item is (step_name, payload, original_step).
    completed_stack: List[tuple[Any, Any, Any]] = []
    forward_failed = False

    for step in step_list:
        if isinstance(step, dict):
            name = step.get("name")
            action = step.get("action")
            query_fn = step.get("query")
        else:
            name = None
            action = None
            query_fn = None

        action_attempt = 0
        query_attempts_used = 0
        step_completed = False
        step_failed = False

        while action_attempt < attempt_limit:
            action_attempt += 1

            try:
                if not callable(action):
                    raise TypeError("action is not callable")
                action_result = action()
            except Exception as exc:  # Exceptions are transient by contract.
                action_result = {
                    "status": "transient",
                    "error": _exception_text(exc),
                }

            outcome = _status_of(action_result)
            if outcome not in _ACTION_OUTCOMES:
                # Invalid protocol output is treated as a non-retryable failure.
                outcome = "permanent"

            report["attempts"].append(
                {"step": name, "attempt": action_attempt, "outcome": outcome}
            )

            if outcome == "ok":
                payload = action_result.get("payload")
                completed_stack.append((name, payload, step))
                report["completed_steps"].append(name)
                step_completed = True
                break

            if outcome == "transient":
                if action_attempt < attempt_limit:
                    continue
                step_failed = True
                break

            if outcome == "permanent":
                step_failed = True
                break

            # outcome == "unknown": the action must not be retried until query confirms state.
            token = action_result.get("token")
            if not callable(query_fn):
                report["status"] = "manual_review"
                report["manual_review"] = _manual_review(
                    name,
                    "query_missing",
                    {"token": token},
                )
                return report

            query_result: Dict[str, Any] = {}
            committed = False

            while True:
                if query_attempts_used >= attempt_limit:
                    report["status"] = "manual_review"
                    report["manual_review"] = _manual_review(
                        name,
                        "query_retry_exhausted",
                        {"token": token},
                    )
                    return report

                query_attempts_used += 1
                try:
                    query_result = query_fn(token)
                except Exception as exc:
                    query_result = {
                        "status": "transient",
                        "error": _exception_text(exc),
                    }

                query_outcome = _status_of(query_result)

                if query_outcome == "ok":
                    committed = bool(query_result.get("committed", False))
                    report["queries"].append(
                        {
                            "step": name,
                            "attempt": query_attempts_used,
                            "outcome": "ok",
                            "committed": committed,
                        }
                    )
                    break

                if query_outcome == "transient":
                    report["queries"].append(
                        {
                            "step": name,
                            "attempt": query_attempts_used,
                            "outcome": "transient",
                            "committed": False,
                        }
                    )
                    if query_attempts_used < attempt_limit:
                        continue
                    report["status"] = "manual_review"
                    report["manual_review"] = _manual_review(
                        name,
                        "query_retry_exhausted",
                        {"token": token},
                    )
                    return report

                # status=failed or an invalid query result: no automatic progress.
                report["queries"].append(
                    {
                        "step": name,
                        "attempt": query_attempts_used,
                        "outcome": "failed",
                        "committed": False,
                    }
                )
                error = query_result.get("error") if isinstance(query_result, dict) else None
                report["status"] = "manual_review"
                report["manual_review"] = _manual_review(
                    name,
                    "query_failed",
                    {"token": token, "error": error},
                )
                return report

            if committed:
                # The query confirmed commit. Never call action again.
                if isinstance(query_result, dict) and "payload" in query_result:
                    payload = query_result.get("payload")
                else:
                    payload = (
                        action_result.get("payload")
                        if isinstance(action_result, dict)
                        else None
                    )
                completed_stack.append((name, payload, step))
                report["completed_steps"].append(name)
                step_completed = True
                break

            # Query confirmed that the action was not committed.
            if action_attempt < attempt_limit:
                continue

            # An unknown outcome that still cannot be committed after exhausting
            # the allowed action attempts requires manual review and must not
            # trigger automatic compensation.
            report["status"] = "manual_review"
            report["manual_review"] = _manual_review(
                name,
                "retry_exhausted",
                {"token": token, "committed": False},
            )
            return report

        if step_completed:
            continue

        if step_failed:
            forward_failed = True
            break

        # Defensive fallback; normally the loop above either completes the step,
        # sets step_failed, or returns manual_review directly.
        forward_failed = True
        break

    if not forward_failed:
        report["status"] = "completed"
        return report

    # Compensate completed steps in reverse order. A failed compensation does
    # not prevent compensation of earlier completed steps.
    any_compensation_failed = False

    for step_name, payload, original_step in reversed(completed_stack):
        compensate = (
            original_step.get("compensate")
            if isinstance(original_step, dict)
            else None
        )
        compensation_succeeded = False
        final_outcome = "permanent"
        final_error: Any = None

        for compensation_attempt in range(1, attempt_limit + 1):
            try:
                if not callable(compensate):
                    raise TypeError("compensate is not callable")
                compensation_result = compensate(payload)
            except Exception as exc:  # Exceptions are transient by contract.
                compensation_result = {
                    "status": "transient",
                    "error": _exception_text(exc),
                }

            compensation_outcome = _status_of(compensation_result)
            if compensation_outcome not in _COMPENSATION_OUTCOMES:
                compensation_outcome = "permanent"

            final_outcome = compensation_outcome
            final_error = (
                compensation_result.get("error")
                if isinstance(compensation_result, dict)
                else None
            )

            report["compensations"].append(
                {
                    "step": step_name,
                    "attempt": compensation_attempt,
                    "outcome": compensation_outcome,
                }
            )

            if compensation_outcome in ("ok", "already_compensated"):
                compensation_succeeded = True
                break

            if compensation_outcome == "transient":
                if compensation_attempt < attempt_limit:
                    continue
                break

            # permanent compensation failure: do not retry this step.
            break

        if not compensation_succeeded:
            any_compensation_failed = True
            if report["manual_review"] is None:
                report["manual_review"] = _manual_review(
                    step_name,
                    "compensation_failed",
                    {"outcome": final_outcome, "error": final_error},
                )

    report["status"] = (
        "compensation_failed" if any_compensation_failed else "compensated"
    )
    return report
