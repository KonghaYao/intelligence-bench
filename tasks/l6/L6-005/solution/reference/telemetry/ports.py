"""Port definitions used by the core orchestrator."""

from typing import Any, Dict, Optional, Protocol


class LoggerPort(Protocol):
    def info(self, message: str, **fields: Any) -> None:
        ...

    def warn(self, message: str, **fields: Any) -> None:
        ...

    def error(self, message: str, **fields: Any) -> None:
        ...


class QueuePort(Protocol):
    @property
    def limit(self) -> int:
        ...

    def set_limit(self, value: int) -> None:
        ...

    def enqueue(self, message: Dict[str, Any]) -> bool:
        ...

    def peek(self) -> Optional[Dict[str, Any]]:
        ...

    def ack(self, message_id: str) -> bool:
        ...

    def size(self) -> int:
        ...


class PluginHostPort(Protocol):
    pid: Optional[int]

    @property
    def alive(self) -> bool:
        ...

    def request(self, message: Dict[str, Any], timeout: Optional[float] = None) -> Dict[str, Any]:
        ...

    def close(self) -> Dict[str, Any]:
        ...


class PluginManagerPort(Protocol):
    def start_instance(
        self,
        manifest: Dict[str, Any],
        role: str,
        instance: str,
        config: Dict[str, Any],
        timeout: float,
    ) -> PluginHostPort:
        ...


class StatePort(Protocol):
    def update(self, **fields: Any) -> Dict[str, Any]:
        ...

    def load_status(self) -> Dict[str, Any]:
        ...

    def record_backpressure(self, active: bool, size: int, limit: int) -> None:
        ...

    def load_checkpoint(self) -> Dict[str, Any]:
        ...

    def write_checkpoint(self, message_id: str, exporters: Any) -> Dict[str, Any]:
        ...

    def fault_marker_exists(self, key: str) -> bool:
        ...

    def mark_fault_marker(self, key: str) -> None:
        ...
