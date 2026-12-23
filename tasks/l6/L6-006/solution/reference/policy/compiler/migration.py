from __future__ import annotations

import copy
from typing import Any, Dict

from ..domain.errors import PolicyError, validation_error
from ..domain.models import ExprNode
from .v1 import compile_v1


def _node_to_dict(node: Any) -> Any:
    if not isinstance(node, ExprNode):
        return copy.deepcopy(node)
    if node.op == "const":
        return {"op": "const", "args": [copy.deepcopy(node.args[0])]}
    if node.op == "field":
        return {"op": "field", "args": [node.args[0]]}
    return {
        "op": node.op,
        "args": [_node_to_dict(arg) if isinstance(arg, ExprNode) else copy.deepcopy(arg) for arg in node.args],
    }


def migrate_v1_to_v2(payload: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise validation_error("rule package must be an object")
    schema_version = payload.get("schema_version")
    try:
        schema_number = int(schema_version)
    except (TypeError, ValueError):
        raise PolicyError("UNSUPPORTED_SCHEMA", "schema_version is missing or invalid", {"schema_version": schema_version})

    if schema_number == 2:
        return copy.deepcopy(payload)
    if schema_number != 1:
        raise PolicyError("UNSUPPORTED_SCHEMA", "only v1 can be migrated", {"schema_version": schema_number})

    program = compile_v1(payload)
    rules_out = []
    for rule in program.rules:
        rules_out.append(
            {
                "id": rule.id,
                "priority": rule.priority,
                "when": _node_to_dict(rule.when),
                "then": copy.deepcopy(rule.then),
            }
        )
    module = {
        "name": "migrated_v1",
        "imports": [],
        "exports": [rule.id for rule in program.rules],
        "rules": rules_out,
    }
    return {
        "schema_version": 2,
        "rule_version": program.rule_version,
        "modules": [module],
        "limits": program.limits.to_dict(),
    }
