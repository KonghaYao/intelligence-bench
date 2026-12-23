from __future__ import annotations

from typing import Any, Dict, List, Tuple

from ..domain.errors import limit_exceeded, validation_error
from ..domain.models import ExprNode, Rule, RuleProgram
from .common import MAX_PARSE_DEPTH, parse_limits

_ALLOWED_OPS = {
    "and",
    "or",
    "not",
    "eq",
    "ne",
    "gt",
    "ge",
    "lt",
    "le",
    "in",
    "add",
    "sub",
    "field",
    "const",
    "call",
}

_BINARY_OPS = {"eq", "ne", "gt", "ge", "lt", "le", "in", "add", "sub"}


def _as_name_list(value: Any, label: str) -> List[str]:
    if value is None:
        return []
    if isinstance(value, dict):
        value = value.get("rules", value.get("names", value.get("modules", [])))
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list):
        raise validation_error(f"{label} must be an array", {label: value})
    result = []
    for item in value:
        if isinstance(item, str) and item:
            result.append(item)
        elif isinstance(item, dict):
            name = item.get("name") or item.get("id") or item.get("module")
            if isinstance(name, str) and name:
                result.append(name)
            else:
                raise validation_error(f"{label} item is missing a name")
        else:
            raise validation_error(f"{label} item must be a string or object")
    return result


def _parse_arg(obj: Any, path: str, depth: int) -> ExprNode:
    if isinstance(obj, dict) and "op" in obj:
        return _parse_node(obj, path, depth + 1)
    return ExprNode("const", (obj,))


def _parse_node(obj: Any, path: str, depth: int = 0) -> ExprNode:
    if depth > MAX_PARSE_DEPTH:
        raise limit_exceeded("maximum expression parse depth exceeded", {"max_depth": MAX_PARSE_DEPTH})
    if not isinstance(obj, dict):
        raise validation_error("expression node must be an object", {"path": path})
    op = obj.get("op")
    if not isinstance(op, str) or op not in _ALLOWED_OPS:
        raise validation_error("unsupported expression op", {"path": path, "op": op})

    raw_args = obj.get("args")
    if raw_args is None:
        if op == "const" and "value" in obj:
            raw_args = [obj.get("value")]
        else:
            raw_args = []
    elif not isinstance(raw_args, list):
        raw_args = [raw_args]

    if op == "const":
        if len(raw_args) != 1:
            raise validation_error("const node requires exactly one argument", {"path": path})
        return ExprNode("const", (raw_args[0],))

    if op == "field":
        if len(raw_args) != 1 or not isinstance(raw_args[0], str) or not raw_args[0]:
            raise validation_error("field node requires a non-empty string argument", {"path": path})
        return ExprNode("field", (raw_args[0],))

    if op == "call":
        if "name" in obj and obj.get("name") is not None:
            raw_args = [{"op": "const", "args": [obj.get("name")]}] + list(raw_args)
        parsed = [_parse_arg(item, path + ".args[]", depth) for item in raw_args]
        if not parsed:
            raise validation_error("call node requires a function name", {"path": path})
        first = parsed[0]
        if first.op != "const" or not isinstance(first.args[0], str) or not first.args[0]:
            raise validation_error("call function name must be a const string", {"path": path})
        return ExprNode("call", tuple(parsed))

    parsed_args = [_parse_arg(item, path + ".args[]", depth) for item in raw_args]
    if op in ("and", "or"):
        return ExprNode(op, tuple(parsed_args))
    if op == "not":
        if len(parsed_args) != 1:
            raise validation_error("not node requires exactly one argument", {"path": path})
        return ExprNode(op, tuple(parsed_args))
    if op in _BINARY_OPS:
        if len(parsed_args) != 2:
            raise validation_error(f"{op} node requires exactly two arguments", {"path": path})
        return ExprNode(op, tuple(parsed_args))
    raise validation_error("unsupported expression op", {"path": path, "op": op})


def _check_priority(value: Any, rule_id: str) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise validation_error("rule priority must be numeric", {"rule_id": rule_id})
    return value


def compile_v2(payload: Dict[str, Any]) -> RuleProgram:
    if not isinstance(payload, dict):
        raise validation_error("rule package must be an object")
    limits = parse_limits(payload)
    raw_modules = payload.get("modules")
    if not isinstance(raw_modules, list):
        raise validation_error("v2 package requires a modules array")

    module_specs: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for index, raw in enumerate(raw_modules):
        if not isinstance(raw, dict):
            raise validation_error("module must be an object", {"index": index})
        name = raw.get("name")
        if not isinstance(name, str) or not name:
            raise validation_error("module name must be a non-empty string", {"index": index})
        if name in module_specs:
            raise validation_error("duplicate module name", {"module": name})
        imports = _as_name_list(raw.get("imports", []), "imports")
        exports = _as_name_list(raw.get("exports", []), "exports")
        rules = raw.get("rules", [])
        if not isinstance(rules, list):
            raise validation_error("module rules must be an array", {"module": name})
        module_specs[name] = {
            "name": name,
            "imports": imports,
            "exports": exports,
            "rules": rules,
        }
        order.append(name)

    for name in order:
        for dep in module_specs[name]["imports"]:
            if dep not in module_specs:
                raise validation_error("imported module does not exist", {"module": name, "import": dep})

    state: Dict[str, int] = {}
    topo: List[str] = []

    def visit(name: str, stack: List[str]) -> None:
        mark = state.get(name, 0)
        if mark == 2:
            return
        if mark == 1:
            start = stack.index(name) if name in stack else 0
            cycle = stack[start:] + [name]
            raise validation_error("module import cycle detected", {"cycle": cycle})
        state[name] = 1
        stack.append(name)
        for dep in module_specs[name]["imports"]:
            visit(dep, stack)
        stack.pop()
        state[name] = 2
        topo.append(name)

    for name in order:
        visit(name, [])

    compiled_rules: List[Rule] = []
    seen_rule_ids = set()
    modules_meta: List[Dict[str, Any]] = []
    for name in topo:
        spec = module_specs[name]
        modules_meta.append(
            {
                "name": name,
                "imports": list(spec["imports"]),
                "exports": list(spec["exports"]),
            }
        )
        for index, raw_rule in enumerate(spec["rules"]):
            path = f"module[{name}].rules[{index}]"
            if not isinstance(raw_rule, dict):
                raise validation_error("rule must be an object", {"path": path})
            rule_id = raw_rule.get("id")
            if not isinstance(rule_id, str) or not rule_id:
                raise validation_error("rule id must be a non-empty string", {"path": path})
            if rule_id in seen_rule_ids:
                raise validation_error("duplicate rule id", {"rule_id": rule_id})
            seen_rule_ids.add(rule_id)
            priority = _check_priority(raw_rule.get("priority"), rule_id)
            if "when" not in raw_rule:
                raise validation_error("rule requires when", {"rule_id": rule_id})
            then = raw_rule.get("then")
            if not isinstance(then, dict) or "decision" not in then:
                raise validation_error("rule then must be an object containing decision", {"rule_id": rule_id})
            when_node = _parse_node(raw_rule.get("when"), path + ".when")
            compiled_rules.append(Rule(rule_id, priority, when_node, dict(then), module=name))

    return RuleProgram(
        schema_version=2,
        rule_version=payload.get("rule_version", "1") or "1",
        rules=tuple(compiled_rules),
        modules=tuple(modules_meta),
        limits=limits,
    )
