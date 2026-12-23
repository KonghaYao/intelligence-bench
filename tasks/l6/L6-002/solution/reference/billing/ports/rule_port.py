from typing import List, Optional, Protocol

from ..domain.models import RuleVersion


class RulePort(Protocol):
    def list_rules(self, tenant_id: str) -> List[RuleVersion]:
        ...

    def get_rule(self, tenant_id: str, version: str) -> Optional[RuleVersion]:
        ...
