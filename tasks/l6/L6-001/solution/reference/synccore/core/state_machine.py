from synccore.contracts.errors import StateTransitionError

PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"

ALLOWED_TRANSITIONS = {
    PENDING: {RUNNING, FAILED},
    RUNNING: {RUNNING, DONE, FAILED},
    FAILED: {RUNNING, FAILED},
    DONE: set(),
}


def ensure_transition(current: str, new: str) -> None:
    allowed = ALLOWED_TRANSITIONS.get(current, set())
    if new not in allowed:
        raise StateTransitionError(
            "invalid task state transition: %s -> %s" % (current, new)
        )
