"""Deterministic mock provider runner for the docflow project.

The first ``simulate_fail_count`` calls for a provider return a simulated
failure; later calls succeed with ``output_key = "<provider_id>:<step_id>"``.
"""

_calls = {}


def run(provider_id, request):
    call_index = _calls.get(provider_id, 0) + 1
    _calls[provider_id] = call_index

    fail_count = 0
    step_id = ""
    if isinstance(request, dict):
        try:
            fail_count = int(request.get("simulate_fail_count") or 0)
        except (TypeError, ValueError):
            fail_count = 0
        step_id = request.get("step_id") or request.get("id") or ""

    if call_index <= fail_count:
        return {
            "ok": False,
            "output_key": None,
            "error": "simulated failure for %s (call %d)" % (provider_id, call_index),
        }

    return {
        "ok": True,
        "output_key": "%s:%s" % (provider_id, step_id),
        "error": None,
    }
