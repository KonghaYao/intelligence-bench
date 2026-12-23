from typing import Any, Dict, List, Optional, Protocol


class LogPort(Protocol):
    def append_operation(self, storage: Any, doc_id: str, op: dict) -> dict:
        ...

    def load_operations(self, storage: Any, doc_id: str) -> List[dict]:
        ...

    def merge_operations(self, storage: Any, doc_id: str, incoming_ops: List[dict]) -> dict:
        ...

    def write_snapshot(self, storage: Any, doc_id: str, state: dict, ops: List[dict]) -> dict:
        ...

    def load_snapshot(self, storage: Any, doc_id: str) -> Optional[dict]:
        ...

    def validate_snapshot(self, snapshot: dict, ops: List[dict]) -> bool:
        ...

    def compact(self, storage: Any, doc_id: str) -> dict:
        ...

    def recover(self, storage: Any, doc_id: str) -> dict:
        ...
