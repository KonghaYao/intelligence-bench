from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Tuple

DEFAULT_MAX_STEPS = 10000
DEFAULT_MAX_DEPTH = 64
DEFAULT_MAX_OUTPUT_SIZE = 4096

HARD_MAX_STEPS = 1000000
HARD_MAX_DEPTH = 200
HARD_MAX_OUTPUT_SIZE = 10000000


@dataclass(frozen=True)
class ExprNode:
    op: str
    args: Tuple[Any, ...] = ()


@dataclass(frozen=True)
class Rule:
    id: str
    priority: Any
    when: ExprNode
    then: Dict[str, Any]
    module: str = ""


@dataclass(frozen=True)
class Limits:
    max_steps: int = DEFAULT_MAX_STEPS
    max_depth: int = DEFAULT_MAX_DEPTH
    max_output_size: int = DEFAULT_MAX_OUTPUT_SIZE

    def to_dict(self) -> Dict[str, int]:
        return {
            "max_steps": self.max_steps,
            "max_depth": self.max_depth,
            "max_output_size": self.max_output_size,
        }


@dataclass(frozen=True)
class RuleProgram:
    schema_version: int
    rule_version: Any
    rules: Tuple[Rule, ...]
    modules: Tuple[Dict[str, Any], ...] = field(default_factory=tuple)
    limits: Limits = field(default_factory=Limits)

    def summary(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "rule_version": self.rule_version,
            "rule_count": len(self.rules),
            "rule_ids": [r.id for r in self.rules],
            "modules": [m.get("name") for m in self.modules if isinstance(m, dict)],
            "limits": self.limits.to_dict(),
        }
