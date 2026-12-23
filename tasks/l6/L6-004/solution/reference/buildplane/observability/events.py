from __future__ import annotations

import json
import sys
import time
from typing import Any


class EventLogger:
    def __init__(self, enabled: bool = False) -> None:
        self.enabled = enabled

    def emit(self, event: str, **fields: Any) -> None:
        if not self.enabled:
            return
        payload = {"event": event, "time": time.time()}
        payload.update(fields)
        print(json.dumps(payload, sort_keys=True, default=str), file=sys.stderr)
