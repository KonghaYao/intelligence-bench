from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path


class SystemClock:
    def now(self) -> float:
        return time.time()


class FileClock:
    def __init__(self, path: str) -> None:
        self.path = Path(path)

    def _write(self, value: float) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".clock-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(repr(float(value)))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def now(self) -> float:
        if not self.path.exists():
            value = time.time()
            self._write(value)
            return value
        return float(self.path.read_text(encoding="utf-8").strip())

    def set(self, value: float) -> float:
        self._write(value)
        return float(value)

    def advance(self, seconds: float) -> float:
        value = self.now() + float(seconds)
        self._write(value)
        return value


class FixedClock:
    def __init__(self, value: float) -> None:
        self.value = float(value)

    def now(self) -> float:
        return self.value
