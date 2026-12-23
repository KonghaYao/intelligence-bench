"""Shared policy constants for rolloutctl (reference)."""

POLICY_VERSION = "2026.11"
BATCH_FRACTIONS = (0.10, 0.30, 0.60)
FAILURE_THRESHOLD = 0.20
DEFAULT_DEVICES = 100
DEFAULT_BATCHES = 3
TERMINAL_JOB_STATES = ("done", "failed", "rolled_back")


def batch_sizes(device_count: int, batches: int = DEFAULT_BATCHES) -> list[int]:
    if batches <= 0:
        raise ValueError("batches must be positive")
    if batches == len(BATCH_FRACTIONS):
        fractions = BATCH_FRACTIONS
    else:
        fractions = tuple(1.0 / batches for _ in range(batches))
    sizes = [int(device_count * fraction) for fraction in fractions[:-1]]
    used = sum(sizes)
    sizes.append(max(0, device_count - used))
    return sizes
