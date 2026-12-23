import importlib
import math
from collections import deque

__all__ = ["execute_workflow"]


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _require_nonempty_str(value, field):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _require_str_list(value, field):
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise ValueError(f"{field} must be a list of strings")
    return list(value)


def _normalize_inputs(workflow, providers):
    if not isinstance(workflow, dict):
        raise ValueError("workflow must be an object")

    max_parallel = workflow.get("max_parallel")
    if not _is_int(max_parallel) or max_parallel < 1:
        raise ValueError("workflow.max_parallel must be a positive integer")

    budget_cents = workflow.get("budget_cents")
    if not _is_int(budget_cents) or budget_cents < 0:
        raise ValueError("workflow.budget_cents must be a non-negative integer")

    raw_documents = workflow.get("documents")
    if not isinstance(raw_documents, list):
        raise ValueError("workflow.documents must be a list")

    documents = {}
    for idx, raw_doc in enumerate(raw_documents):
        if not isinstance(raw_doc, dict):
            raise ValueError(f"documents[{idx}] must be an object")
        doc_id = _require_nonempty_str(raw_doc.get("id"), f"documents[{idx}].id")
        if doc_id in documents:
            raise ValueError(f"duplicate document id: {doc_id}")
        pages = raw_doc.get("pages")
        if not _is_int(pages) or pages < 1:
            raise ValueError(f"documents[{idx}].pages must be a positive integer")
        language = _require_nonempty_str(
            raw_doc.get("language"), f"documents[{idx}].language"
        )
        documents[doc_id] = {
            "id": doc_id,
            "pages": pages,
            "language": language,
        }

    raw_steps = workflow.get("steps")
    if not isinstance(raw_steps, list):
        raise ValueError("workflow.steps must be a list")

    steps = []
    step_ids = set()
    for idx, raw_step in enumerate(raw_steps):
        if not isinstance(raw_step, dict):
            raise ValueError(f"steps[{idx}] must be an object")
        step_id = _require_nonempty_str(raw_step.get("id"), f"steps[{idx}].id")
        if step_id in step_ids:
            raise ValueError(f"duplicate step id: {step_id}")
        step_ids.add(step_id)

        document = _require_nonempty_str(
            raw_step.get("document"), f"steps[{idx}].document"
        )
        if document not in documents:
            raise ValueError(f"step {step_id} references unknown document {document}")

        capability = _require_nonempty_str(
            raw_step.get("capability"), f"steps[{idx}].capability"
        )
        priority = raw_step.get("priority")
        if not _is_int(priority):
            raise ValueError(f"steps[{idx}].priority must be an integer")

        depends_raw = raw_step.get("depends_on", [])
        if not isinstance(depends_raw, list) or any(
            not isinstance(dep, str) for dep in depends_raw
        ):
            raise ValueError(f"steps[{idx}].depends_on must be a list of strings")

        steps.append(
            {
                "id": step_id,
                "document": document,
                "capability": capability,
                "priority": priority,
                "depends_on_raw": list(depends_raw),
                "index": idx,
            }
        )

    steps_by_id = {step["id"]: step for step in steps}
    for step in steps:
        unique_deps = []
        seen = set()
        for dep in step["depends_on_raw"]:
            if dep not in step_ids:
                raise ValueError(
                    f"step {step['id']} depends on unknown step {dep}"
                )
            if dep not in seen:
                seen.add(dep)
                unique_deps.append(dep)
        step["depends_on"] = tuple(unique_deps)
        del step["depends_on_raw"]

    if isinstance(providers, dict):
        if "providers" not in providers:
            raise ValueError("providers must be a list or an object with a providers list")
        raw_providers = providers["providers"]
    else:
        raw_providers = providers

    if not isinstance(raw_providers, list):
        raise ValueError("providers must be a list")

    providers_map = {}
    for idx, raw_provider in enumerate(raw_providers):
        if not isinstance(raw_provider, dict):
            raise ValueError(f"providers[{idx}] must be an object")
        provider_id = _require_nonempty_str(
            raw_provider.get("id"), f"providers[{idx}].id"
        )
        if provider_id in providers_map:
            raise ValueError(f"duplicate provider id: {provider_id}")

        capabilities = _require_str_list(
            raw_provider.get("capabilities"),
            f"providers[{idx}].capabilities",
        )
        languages = _require_str_list(
            raw_provider.get("languages"), f"providers[{idx}].languages"
        )

        concurrency = raw_provider.get("concurrency")
        if not _is_int(concurrency) or concurrency < 1:
            raise ValueError(
                f"providers[{idx}].concurrency must be a positive integer"
            )

        cost_per_page = raw_provider.get("cost_cents_per_page")
        if not _is_int(cost_per_page) or cost_per_page < 0:
            raise ValueError(
                f"providers[{idx}].cost_cents_per_page must be a non-negative integer"
            )

        quota_pages = raw_provider.get("quota_pages")
        if not _is_int(quota_pages) or quota_pages < 0:
            raise ValueError(
                f"providers[{idx}].quota_pages must be a non-negative integer"
            )

        quality_score = raw_provider.get("quality_score")
        if not _is_number(quality_score) or not (0 <= quality_score <= 1):
            raise ValueError(
                f"providers[{idx}].quality_score must be between 0 and 1"
            )

        speed = raw_provider.get("speed_pages_per_min")
        if not _is_number(speed) or speed <= 0:
            raise ValueError(
                f"providers[{idx}].speed_pages_per_min must be positive"
            )

        retries = raw_provider.get("retries")
        if not _is_int(retries) or retries < 0:
            raise ValueError(
                f"providers[{idx}].retries must be a non-negative integer"
            )

        fallback = _require_str_list(
            raw_provider.get("fallback", []), f"providers[{idx}].fallback"
        )

        online = raw_provider.get("online")
        if not isinstance(online, bool):
            raise ValueError(f"providers[{idx}].online must be boolean")

        simulate_fail_count = raw_provider.get("simulate_fail_count", 0)
        if not _is_int(simulate_fail_count) or simulate_fail_count < 0:
            raise ValueError(
                f"providers[{idx}].simulate_fail_count must be a non-negative integer"
            )

        providers_map[provider_id] = {
            "id": provider_id,
            "capabilities": tuple(capabilities),
            "languages": tuple(languages),
            "concurrency": concurrency,
            "cost_cents_per_page": cost_per_page,
            "quota_pages": quota_pages,
            "remaining_quota": quota_pages,
            "quality_score": quality_score,
            "speed_pages_per_min": speed,
            "retries": retries,
            "fallback": tuple(fallback),
            "online": online,
            "simulate_fail_count": simulate_fail_count,
            "active": 0,
        }

    for provider in providers_map.values():
        for fallback_id in provider["fallback"]:
            if fallback_id not in providers_map:
                raise ValueError(
                    f"provider {provider['id']} has unknown fallback {fallback_id}"
                )

    return (
        max_parallel,
        budget_cents,
        documents,
        steps,
        steps_by_id,
        providers_map,
    )


def _find_cycle_nodes(step_order, deps_by_id):
    adjacency = {step_id: list(deps_by_id[step_id]) for step_id in step_order}
    reverse = {step_id: [] for step_id in step_order}
    for step_id in step_order:
        for dep in deps_by_id[step_id]:
            reverse[dep].append(step_id)

    visited = set()
    finish_order = []

    for start in step_order:
        if start in visited:
            continue
        visited.add(start)
        stack = [(start, 0)]
        while stack:
            node, next_index = stack[-1]
            if next_index < len(adjacency[node]):
                nxt = adjacency[node][next_index]
                stack[-1] = (node, next_index + 1)
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append((nxt, 0))
            else:
                finish_order.append(node)
                stack.pop()

    assigned = set()
    cycle_nodes = set()

    for start in reversed(finish_order):
        if start in assigned:
            continue
        component = []
        stack = [start]
        assigned.add(start)
        while stack:
            node = stack.pop()
            component.append(node)
            for nxt in reverse[node]:
                if nxt not in assigned:
                    assigned.add(nxt)
                    stack.append(nxt)

        has_self_loop = len(component) == 1 and component[0] in deps_by_id[component[0]]
        if len(component) > 1 or has_self_loop:
            cycle_nodes.update(component)

    return cycle_nodes


def _get_default_runner():
    try:
        module = importlib.import_module("mock_providers")
    except Exception as exc:
        raise ValueError(f"could not import mock_providers: {exc}") from exc

    # Reset module-level call counters for deterministic repeated executions.
    try:
        importlib.reload(module)
    except Exception:
        pass

    runner = getattr(module, "run", None)
    if not callable(runner):
        raise ValueError("mock_providers.run is not callable")
    return runner


def execute_workflow(workflow, providers, runner=None):
    (
        max_parallel,
        budget_cents,
        documents,
        steps,
        steps_by_id,
        providers_map,
    ) = _normalize_inputs(workflow, providers)

    if runner is None:
        runner = _get_default_runner()
    elif not callable(runner):
        raise ValueError("runner must be callable")

    step_order = [step["id"] for step in steps]
    deps_by_id = {step["id"]: step["depends_on"] for step in steps}

    dependents = {step_id: [] for step_id in step_order}
    for step_id in step_order:
        for dep in deps_by_id[step_id]:
            dependents[dep].append(step_id)

    cycle_nodes = _find_cycle_nodes(step_order, deps_by_id)

    states = {}
    remaining_dependencies = {}
    ready = set()

    for step in steps:
        step_id = step["id"]
        states[step_id] = {
            "status": "pending",
            "attempts": [],
            "start_minute": None,
            "end_minute": None,
            "provider_id": None,
            "output_key": None,
            "cost_cents": 0,
            "reason": None,
            "tried": set(),
            "must_retry_provider": None,
            "current_provider": None,
            "current_fail_count": 0,
            "fallback_queue": [],
        }
        remaining_dependencies[step_id] = len(step["depends_on"])

    def finalize_non_success(step_id, status, reason):
        state = states[step_id]
        if state["status"] in ("success", "failed", "skipped"):
            return
        state["status"] = status
        state["reason"] = reason
        ready.discard(step_id)

        queue = deque([step_id])
        while queue:
            failed_id = queue.popleft()
            for child in dependents.get(failed_id, []):
                child_state = states[child]
                if child_state["status"] == "pending":
                    child_state["status"] = "skipped"
                    child_state["reason"] = "dependency_failed"
                    ready.discard(child)
                    queue.append(child)

    # Cycle members receive dependency_cycle; their descendants receive dependency_failed.
    propagation_queue = deque()
    for step_id in step_order:
        if step_id in cycle_nodes:
            states[step_id]["status"] = "skipped"
            states[step_id]["reason"] = "dependency_cycle"
            propagation_queue.append(step_id)

    while propagation_queue:
        failed_id = propagation_queue.popleft()
        for child in dependents.get(failed_id, []):
            child_state = states[child]
            if child_state["status"] == "pending":
                child_state["status"] = "skipped"
                child_state["reason"] = "dependency_failed"
                propagation_queue.append(child)

    for step_id in step_order:
        if (
            states[step_id]["status"] == "pending"
            and remaining_dependencies[step_id] == 0
        ):
            ready.add(step_id)

    def provider_matches_base(provider, step, document):
        if not provider["online"]:
            return False
        if step["capability"] not in provider["capabilities"]:
            return False
        languages = provider["languages"]
        return "any" in languages or document["language"] in languages

    def exhaust_provider(state, provider_id):
        state["tried"].add(provider_id)
        if state["must_retry_provider"] == provider_id:
            state["must_retry_provider"] = None

        provider = providers_map[provider_id]
        new_queue = []
        for fallback_id in provider["fallback"]:
            if fallback_id not in state["tried"] and fallback_id not in new_queue:
                new_queue.append(fallback_id)
        for queued_id in state["fallback_queue"]:
            if queued_id not in state["tried"] and queued_id not in new_queue:
                new_queue.append(queued_id)
        state["fallback_queue"] = new_queue

    spent_cents = 0
    reserved_cents = 0
    active_attempts = []
    peak_parallel = 0

    def launch_attempt(step_id, provider_id, minute, is_retry):
        nonlocal reserved_cents, peak_parallel

        step = steps_by_id[step_id]
        document = documents[step["document"]]
        pages = document["pages"]
        provider = providers_map[provider_id]
        state = states[step_id]

        if not is_retry:
            state["current_fail_count"] = 0
        state["current_provider"] = provider_id
        state["must_retry_provider"] = None

        if state["start_minute"] is None:
            state["start_minute"] = minute

        cost = provider["cost_cents_per_page"] * pages
        provider["remaining_quota"] -= pages
        provider["active"] += 1
        reserved_cents += cost

        duration = max(
            1, int(math.ceil(pages / provider["speed_pages_per_min"]))
        )
        end_minute = minute + duration

        request = {
            "step_id": step_id,
            "document_id": document["id"],
            "document": document["id"],
            "capability": step["capability"],
            "pages": pages,
            "language": document["language"],
            "priority": step["priority"],
            "provider_id": provider_id,
            "simulate_fail_count": provider["simulate_fail_count"],
        }

        try:
            result = runner(provider_id, request)
        except Exception as exc:
            result = {"ok": False, "output_key": None, "error": str(exc)}

        if isinstance(result, dict):
            ok = bool(result.get("ok"))
            if ok:
                output_key = result.get("output_key")
                error = None
            else:
                output_key = None
                raw_error = result.get("error")
                error = None if raw_error is None else str(raw_error)
        else:
            ok = False
            output_key = None
            error = "invalid runner result"

        active_attempts.append(
            {
                "step_id": step_id,
                "provider_id": provider_id,
                "start_minute": minute,
                "end_minute": end_minute,
                "cost": cost,
                "ok": ok,
                "output_key": output_key,
                "error": error,
            }
        )

        state["status"] = "running"
        ready.discard(step_id)

        if len(active_attempts) > peak_parallel:
            peak_parallel = len(active_attempts)

    def finalize_no_candidate(step_id, step, document):
        state = states[step_id]
        pages = document["pages"]

        if state["attempts"]:
            finalize_non_success(step_id, "failed", "all_providers_failed")
            return

        base_providers = [
            provider
            for provider in providers_map.values()
            if provider_matches_base(provider, step, document)
        ]
        if not base_providers:
            finalize_non_success(step_id, "skipped", "no_capable_provider")
            return

        actual_remaining_budget = budget_cents - spent_cents
        affordable = [
            provider
            for provider in base_providers
            if provider["cost_cents_per_page"] * pages
            <= actual_remaining_budget
        ]
        if not affordable:
            finalize_non_success(step_id, "skipped", "budget_exhausted")
            return

        quota_ok = [
            provider
            for provider in affordable
            if provider["remaining_quota"] >= pages
        ]
        if not quota_ok:
            finalize_non_success(step_id, "skipped", "quota_exhausted")
            return

        finalize_non_success(step_id, "skipped", "quota_exhausted")

    def try_schedule(step_id, minute):
        state = states[step_id]
        step = steps_by_id[step_id]
        document = documents[step["document"]]
        pages = document["pages"]

        actual_budget = budget_cents - spent_cents
        available_budget = budget_cents - spent_cents - reserved_cents

        # A provider that still has retries remaining must be retried before fallback.
        if state["must_retry_provider"] is not None:
            provider_id = state["must_retry_provider"]
            provider = providers_map[provider_id]
            cost = provider["cost_cents_per_page"] * pages

            if (
                provider_matches_base(provider, step, document)
                and provider["remaining_quota"] >= pages
                and cost <= actual_budget
            ):
                if (
                    cost <= available_budget
                    and provider["active"] < provider["concurrency"]
                ):
                    launch_attempt(step_id, provider_id, minute, True)
                    return "launched"
                return "wait"

            exhaust_provider(state, provider_id)

        candidates = []
        for provider_id, provider in providers_map.items():
            if provider_id in state["tried"]:
                continue
            if not provider_matches_base(provider, step, document):
                continue
            if provider["remaining_quota"] < pages:
                continue
            cost = provider["cost_cents_per_page"] * pages
            if cost > actual_budget:
                continue
            candidates.append((provider_id, provider, cost))

        if not candidates:
            finalize_no_candidate(step_id, step, document)
            return "finalized"

        launchable = []
        for provider_id, provider, cost in candidates:
            if cost > available_budget:
                continue
            if provider["active"] >= provider["concurrency"]:
                continue
            launchable.append((provider_id, provider, cost))

        if not launchable:
            return "wait"

        launchable_by_id = {item[0]: item for item in launchable}
        chosen = None

        for fallback_id in state["fallback_queue"]:
            if fallback_id in launchable_by_id:
                chosen = launchable_by_id[fallback_id]
                break

        if chosen is None:
            chosen = min(
                launchable,
                key=lambda item: (
                    item[1]["cost_cents_per_page"],
                    -item[1]["quality_score"],
                    item[0],
                ),
            )

        launch_attempt(step_id, chosen[0], minute, False)
        return "launched"

    def process_completion(attempt, minute):
        nonlocal spent_cents, reserved_cents

        step_id = attempt["step_id"]
        provider_id = attempt["provider_id"]
        provider = providers_map[provider_id]
        state = states[step_id]

        provider["active"] -= 1
        reserved_cents -= attempt["cost"]

        ok = attempt["ok"]
        error = attempt["error"] if not ok else None

        state["attempts"].append(
            {
                "provider_id": provider_id,
                "ok": ok,
                "error": error,
            }
        )
        state["end_minute"] = minute

        if ok:
            spent_cents += attempt["cost"]
            state["status"] = "success"
            state["provider_id"] = provider_id
            state["output_key"] = attempt["output_key"]
            state["cost_cents"] = attempt["cost"]
            state["reason"] = None

            for child in dependents.get(step_id, []):
                child_state = states[child]
                if child_state["status"] != "pending":
                    continue
                remaining_dependencies[child] -= 1
                if remaining_dependencies[child] == 0:
                    ready.add(child)
            return

        state["current_fail_count"] += 1
        if state["current_fail_count"] <= provider["retries"]:
            state["must_retry_provider"] = provider_id
        else:
            exhaust_provider(state, provider_id)

        state["status"] = "pending"
        ready.add(step_id)

    current_minute = 0

    while True:
        if active_attempts:
            completing = [
                attempt
                for attempt in active_attempts
                if attempt["end_minute"] == current_minute
            ]
            if completing:
                active_attempts[:] = [
                    attempt
                    for attempt in active_attempts
                    if attempt["end_minute"] != current_minute
                ]
                for attempt in completing:
                    process_completion(attempt, current_minute)

        if ready:
            ordered_ready = sorted(
                ready,
                key=lambda step_id: (
                    steps_by_id[step_id]["priority"],
                    steps_by_id[step_id]["index"],
                ),
            )

            for step_id in ordered_ready:
                if len(active_attempts) >= max_parallel:
                    break
                if step_id not in ready:
                    continue
                if states[step_id]["status"] != "pending":
                    ready.discard(step_id)
                    continue
                try_schedule(step_id, current_minute)

        if active_attempts:
            next_minute = min(
                attempt["end_minute"] for attempt in active_attempts
            )
            current_minute = next_minute
            continue

        if not ready:
            break

        # This path is defensive; with no active attempts there should be no
        # capacity or budget-reservation blockage left.
        progressed = False
        for step_id in sorted(
            list(ready),
            key=lambda sid: (
                steps_by_id[sid]["priority"],
                steps_by_id[sid]["index"],
            ),
        ):
            if step_id not in ready:
                continue
            outcome = try_schedule(step_id, current_minute)
            if outcome != "wait":
                progressed = True
        if not progressed or (not active_attempts and ready):
            for step_id in list(ready):
                if states[step_id]["status"] == "pending":
                    finalize_non_success(
                        step_id, "skipped", "quota_exhausted"
                    )
            if not active_attempts:
                break

    output_steps = []
    unassigned = []
    success_count = 0

    for step_id in step_order:
        state = states[step_id]
        status = state["status"]
        if status not in ("success", "failed", "skipped"):
            status = "skipped"
            state["reason"] = state["reason"] or "dependency_failed"

        if status == "success":
            success_count += 1

        output_steps.append(
            {
                "step_id": step_id,
                "status": status,
                "provider_id": state["provider_id"]
                if status == "success"
                else None,
                "attempts": list(state["attempts"]),
                "start_minute": state["start_minute"]
                if state["attempts"]
                else None,
                "end_minute": state["end_minute"]
                if state["attempts"]
                else None,
                "cost_cents": state["cost_cents"]
                if status == "success"
                else 0,
                "output_key": state["output_key"]
                if status == "success"
                else None,
            }
        )

        if status != "success":
            reason = state["reason"]
            if reason is None:
                reason = (
                    "all_providers_failed"
                    if status == "failed"
                    else "no_capable_provider"
                )
            unassigned.append({"step_id": step_id, "reason": reason})

    total_steps = len(step_order)
    if total_steps == 0 or success_count == total_steps:
        overall_status = "completed"
    elif success_count == 0:
        overall_status = "failed"
    else:
        overall_status = "partial"

    return {
        "status": overall_status,
        "steps": output_steps,
        "unassigned": unassigned,
        "total_cost_cents": spent_cents,
        "peak_parallel": peak_parallel,
    }
