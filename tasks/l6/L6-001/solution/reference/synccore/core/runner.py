from synccore.contracts.errors import FaultInjected, PluginError
from synccore.core.config import extract_fault_index
from synccore.core.state_machine import DONE, FAILED, RUNNING, ensure_transition


def run_once(config, source, target, state_store) -> int:
    """Execute one synchronization pass for the configured task."""

    task_id = str(config["task_id"])
    task_state = state_store.get_task(task_id)
    status = task_state.get("status", "pending")
    if status == DONE:
        return 0

    try:
        ensure_transition(status, RUNNING)
        state_store.transition(task_id, RUNNING, error=None)

        task_state = state_store.get_task(task_id)
        checkpoint = task_state.get("checkpoint") or {}
        start_position = int(checkpoint.get("position") or 0)

        fault_after = extract_fault_index(config.get("options") or {})
        if fault_after is None:
            fault_after = extract_fault_index(config)

        records = source.read()
        for index, record in enumerate(records):
            if index < start_position:
                continue
            if not hasattr(record, "key") or not hasattr(record, "value"):
                raise PluginError("source plugin returned an invalid record")
            key = str(record.key)
            written = bool(target.write(task_id, record))
            if fault_after is not None and (index + 1) == fault_after and written:
                raise FaultInjected(
                    "fault injected after record %d before checkpoint commit"
                    % (index + 1)
                )
            idempotency_key = "%s:%s" % (task_id, key)
            state_store.commit_record(
                task_id, index + 1, key, idempotency_key
            )

        ensure_transition(RUNNING, DONE)
        state_store.transition(task_id, DONE, error=None)
        return 0
    except FaultInjected as exc:
        try:
            state_store.transition(task_id, FAILED, error="%s: %s" % (exc.code, exc))
        except Exception:
            pass
        return 2
    except Exception as exc:
        try:
            state_store.transition(
                task_id, FAILED, error="%s: %s" % (type(exc).__name__, exc)
            )
        except Exception:
            pass
        return 1
