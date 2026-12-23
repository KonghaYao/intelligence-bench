from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Record:
    """A source record with a stable primary key and JSON-compatible value."""

    key: str
    value: Any
    raw: Any = None
