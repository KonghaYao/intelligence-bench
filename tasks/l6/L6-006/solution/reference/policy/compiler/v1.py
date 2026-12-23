from __future__ import annotations

from typing import Any, Dict, Tuple

from ..domain.errors import limit_exceeded, validation_error
from ..domain.models import ExprNode, Rule, RuleProgram
from .common import MAX_PARSE_DEPTH, parse_limits

_V1_OP_MAP = {
    "=": "eq",
    "==": "eq",
    "eq": "eq",
    "!=": "ne",
    "<>": "ne",
    "ne": "ne",
    ">": "gt",
    "gt": "gt",
    ">=": "ge",
    "ge": "ge",
    "<": "lt",
    "lt": "lt",
    "<=": "le",
    "le": "le",
    "in": "in",
}


def _check_priority(value: Any, rule_id: str) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise validation_error("rule priority must be numeric", {"rule_id": rule_id})
    return value


def v1_when_to_node(obj: Any, depth: int = 0) -> ExprNode:
    if depth > MAX_PARSE_DEPTH:
        raise limit_exceeded("maximum expression parse depth exceeded", {"max_depth": MAX_PARSE_DEPTH})
    if not isinstance(obj, dict):
        raise validation_error("v1 condition must be an object")

    if "all" in obj:
        items = obj.get("all")
        if not isinstance(items, list):
            raise validation_error("v1 'all' must be an array")
        return ExprNode("and", tuple(v1_when_to_node(item, depth + 1) for item in items))

    if "any" in obj:
        items = obj.get("any")
        if not isinstance(items, list):
            raise validation_error("v1 'any' must be an array")
        return ExprNode("or", tuple(v1_when_to_node(item, depth + 1) for item in items))

    if "not" in obj:
        item = obj.get("not")
        if isinstance(item, list):
            if len(item) != 1:
                raise validation_error("v1 'not' array must contain exactly one condition")
            item = item[0]
        return ExprNode("not", (v1_when_to_node(item, depth + 1),))

    if "field" in obj and "op" in obj:
        field = obj.get("field")
        if not isinstance(field, str) or not field:
            raise validation_error("v1 condition field must be a non-empty string")
        if "value" not in obj:
            raise validation_error("v1 condition requires 'value'", {"field": field})
        op_name = str(obj.get("op")).strip().lower()
        left = ExprNode("field", (field,))
        right = ExprNode("const", (obj.get("value"),))
        if op_name in _V1_OP_MAP:
            return ExprNode(_V1_OP_MAP[op_name], (left, right))
        if op_name in ("not_in", "nin", "!in"):
            return ExprNode("not", (ExprNode("in", (left, right)),))
        raise validation_error("unsupported v1 comparison op", {"op": obj.get("op")})

    raise validation_error("unrecognized v1 condition object")


def compile_v1(payload: Dict[str, Any]) -> RuleProgram:
    if not isinstance(payload, dict):
        raise validation_error("rule package must be an object")
    limits = parse_limits(payload)
    raw_rules = payload.get("rules")
    if not isinstance(raw_rules, list):
        raise validation_error("v1 package requires a rules array")

    rules = []
    seen_ids = set()
    for index, raw in enumerate(raw_rules):
        if not isinstance(raw, dict):
            raise validation_error("rule must be an object", {"index": index})
        rule_id = raw.get("id")
        if not isinstance(rule_id, str) or not rule_id:
            raise validation_error("rule id must be a non-empty string", {"index": index})
        if rule_id in seen_ids:
            raise validation_error("duplicate rule id", {"rule_id": rule_id})
        seen_ids.add(rule_id)
        priority = _check_priority(raw.get("priority"), rule_id)
        if "when" not in raw:
            raise validation_error("rule requires when", {"rule_id": rule_id})
        then = raw.get("then")
        if not isinstance(then, dict) or "decision" not in then:
            raise validation_error("rule then must be an object containing decision", {"rule_id": rule_id})
        when_node = v1_when_to_node(raw.get("when"))
        rules.append(Rule(rule_id, priority, when_node, dict(then), module="v1"))

    return RuleProgram(
        schema_version=1,
        rule_version=payload.get("rule_version", "1") or "1",
        rules=tuple(rules),
        modules=(({"name": "v1", "imports": [], "exports": [r.id for r in rules]}),),
        limits=limits,
    )
