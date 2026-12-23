from typing import Any, Dict, List, Protocol


class StateStore(Protocol):
    def record_decision(self, record: Dict[str, Any]) -> bool:
        ...

    def append_audit(self, record: Dict[str, Any]) -> bool:
        ...

    def list_decisions(self) -> List[Dict[str, Any]]:
        ...

    def list_audit(self) -> List[Dict[str, Any]]:
        ...
