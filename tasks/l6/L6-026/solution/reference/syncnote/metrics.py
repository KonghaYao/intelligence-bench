import math
import threading
import time
from collections import defaultdict
from .util import append_jsonl


class Telemetry:
    def __init__(self, root):
        self.root = root
        self.events_path = root / "telemetry" / "events.jsonl"
        self._lock = threading.Lock()
        self.latencies = defaultdict(list)
        self.lock_waits = []
        self.transfer_bytes = 0
        self.compactions = 0
        self.gc_removed_ops = 0

    def event(self, obj):
        try:
            append_jsonl(self.events_path, obj)
        except Exception:
            pass

    def record_latency(self, doc_id, ms):
        with self._lock:
            lst = self.latencies[doc_id]
            if len(lst) < 20000:
                lst.append(float(ms))

    def record_lock_wait(self, doc_id, ms):
        with self._lock:
            if len(self.lock_waits) < 20000:
                self.lock_waits.append({"doc": doc_id, "ms": float(ms)})

    def p95(self, doc_id=None):
        with self._lock:
            if doc_id is None:
                vals = []
                for v in self.latencies.values():
                    vals.extend(v)
            else:
                vals = list(self.latencies.get(doc_id, []))
        if not vals:
            return 0.0
        vals.sort()
        idx = max(0, min(len(vals) - 1, int(math.ceil(0.95 * len(vals))) - 1))
        return vals[idx]

    def snapshot(self):
        with self._lock:
            return {
                "transfer_bytes": self.transfer_bytes,
                "compactions": self.compactions,
                "gc_removed_ops": self.gc_removed_ops,
                "latency_docs": {k: len(v) for k, v in self.latencies.items()}
            }
