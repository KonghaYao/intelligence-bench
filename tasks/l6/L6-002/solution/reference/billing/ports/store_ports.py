from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..domain.models import AuditRecord, LedgerEntry, RuleVersion, UsageEvent


class EventStore(Protocol):
    def ingest_batch(
        self,
        tenant_id: str,
        batch_id: str,
        source_hash: str,
        events: List[UsageEvent],
        received_at: str,
    ) -> Tuple[int, int]:
        ...

    def list_pending_events(self, tenant_id: str, batch_id: Optional[str] = None) -> List[UsageEvent]:
        ...

    def mark_batches_rated(self, tenant_id: str, batch_ids: Iterable[str]) -> int:
        ...


class RuleStore(Protocol):
    def add_rule(self, tenant_id: str, rule: RuleVersion) -> bool:
        ...

    def list_rules(self, tenant_id: str) -> List[RuleVersion]:
        ...

    def get_rule(self, tenant_id: str, version: str) -> Optional[RuleVersion]:
        ...

    def apply_migration(self, tenant_id: str, from_version: str, target: RuleVersion) -> Dict[str, Any]:
        ...


class LedgerStore(Protocol):
    def is_period_settled(self, tenant_id: str, period: str) -> bool:
        ...

    def record_rating_atomic(self, entry: LedgerEntry, audit: AuditRecord) -> bool:
        ...

    def settle_period(self, tenant_id: str, period: str) -> None:
        ...

    def list_entries(self, tenant_id: str) -> List[Dict[str, Any]]:
        ...

    def get_balance(self, tenant_id: str) -> Tuple[int, str]:
        ...


class LedgerProjectionPort(Protocol):
    def get_balance(self, tenant_id: str) -> Tuple[int, str]:
        ...


class AuditStore(Protocol):
    def list_audit(self, tenant_id: str) -> List[Dict[str, Any]]:
        ...
