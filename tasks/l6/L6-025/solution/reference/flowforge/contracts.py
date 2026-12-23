import hashlib
import time


class LeaseRejected(Exception):
    pass


class FulfillmentError(Exception):
    pass


def now_ts():
    return time.time()


def hash_fraction(order_id):
    data = str(order_id).encode("utf-8")
    value = int.from_bytes(hashlib.sha256(data).digest()[:8], "big")
    return value / 18446744073709551616.0


def normalize_status(value):
    text = str(value or "pending").strip().lower()
    if text in ("pending", "queued", "new", "created", "ready"):
        return "pending"
    if text in ("running", "processing", "in_progress", "started"):
        return "running"
    if text in ("done", "success", "succeeded", "completed", "complete"):
        return "done"
    if text in ("failed", "dead", "error", "errored"):
        return "failed"
    return "pending"


def percentile(values, p):
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return 0.0
    if len(vals) == 1:
        return round(vals[0], 3)
    import math
    pos = int(math.ceil((p / 100.0) * len(vals))) - 1
    pos = max(0, min(pos, len(vals) - 1))
    return round(vals[pos], 3)
