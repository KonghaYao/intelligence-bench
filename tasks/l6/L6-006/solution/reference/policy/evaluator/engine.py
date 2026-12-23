from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence

from ..domain.errors import PolicyError, limit_exceeded
from ..domain.models import (
    HARD_MAX_DEPTH,
    HARD_MAX_OUTPUT_SIZE,
    HARD_MAX_STEPS,
    Limits,
    RuleProgram,
)
from ..domain.values import MISSING, estimate_size, is_number, truthy
from ..ports.extensions import ExtensionPort, NullExtensionPort


@dataclass(frozen=True)
class EvaluationResult:
    decision: Any
    rule_id: str
    rule_version: Any
    schema_version: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "decision": self.decision,
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
            "schema_version": self.schema_version,
        }


class _Budget:
    def __init__(self, limits: Limits) -> None:
        self.max_steps = limits.max_steps
        self.max_depth = limits.max_depth
        self.max_output_size = limits.max_output_size
        self.steps = 0

    def step(self, op: str) -> None:
        self.steps += 1
        if self.steps > self.max_steps:
            raise limit_exceeded(
                "maximum evaluation steps exceeded",
                {
                    "op": op,
                    "steps": self.steps,
                    "max_steps": self.max_steps,
                },
            )

    def check_depth(self, depth: int) -> None:
        if depth > self.max_depth:
            raise limit_exceeded(
                "maximum expression nesting depth exceeded",
                {"depth": depth, "max_depth": self.max_depth},
            )


def _validated_limit(value: Optional[int], base: int, hard_max: int, minimum: int, label: str) -> int:
    if value is None:
        return base
    if isinstance(value, bool) or not isinstance(value, int):
        raise PolicyError("VALIDATION_ERROR", f"{label} must be an integer")
    if value < minimum:
        raise PolicyError("VALIDATION_ERROR", f"{label} must be >= {minimum}")
    return min(value, hard_max)


def _resolve_field(env: Dict[str, Any], name: str) -> Any:
    if name in env:
        return env[name]
    current: Any = env
    for part in name.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return MISSING
    return current


def _compare(op: str, left: Any, right: Any) -> Any:
    if left is MISSING or right is MISSING:
        return False
    try:
        if op == "eq":
            return left == right
        if op == "ne":
            return left != right
        if op == "gt":
            return left > right
        if op == "ge":
            return left >= right
        if op == "lt":
            return left < right
        if op == "le":
            return left <= right
        if op == "in":
            return left in right
    except TypeError:
        return False
    raise PolicyError("EVALUATION_ERROR", f"unsupported comparison op: {op}")


def _eval_add(left: Any, right: Any) -> Any:
    if left is MISSING or right is MISSING:
        raise PolicyError("EVALUATION_ERROR", "arithmetic on missing field")
    if is_number(left) and is_number(right):
        return left + right
    if isinstance(left, str) and isinstance(right, str):
        return left + right
    if isinstance(left, list) and isinstance(right, list):
        return left + right
    raise PolicyError("EVALUATION_ERROR", "add requires two numbers, two strings, or two arrays")


def _eval_sub(left: Any, right: Any) -> Any:
    if left is MISSING or right is MISSING:
        raise PolicyError("EVALUATION_ERROR", "arithmetic on missing field")
    if is_number(left) and is_number(right):
        return left - right
    raise PolicyError("EVALUATION_ERROR", "sub requires two numbers")


def _eval_node(
    node: Any,
    env: Dict[str, Any],
    extensions: ExtensionPort,
    budget: _Budget,
    depth: int,
) -> Any:
    budget.check_depth(depth)
    op = node.op
    budget.step(op)
    args = node.args

    if op == "const":
        return args[0]
    if op == "field":
        return _resolve_field(env, args[0])
    if op == "and":
        for arg in args:
            if not truthy(_eval_node(arg, env, extensions, budget, depth + 1)):
                return False
        return True
    if op == "or":
        for arg in args:
            if truthy(_eval_node(arg, env, extensions, budget, depth + 1)):
                return True
        return False
    if op == "not":
        return not truthy(_eval_node(args[0], env, extensions, budget, depth + 1))
    if op in ("eq", "ne", "gt", "ge", "lt", "le", "in"):
        left = _eval_node(args[0], env, extensions, budget, depth + 1)
        right = _eval_node(args[1], env, extensions, budget, depth + 1)
        return _compare(op, left, right)
    if op == "add":
        left = _eval_node(args[0], env, extensions, budget, depth + 1)
        right = _eval_node(args[1], env, extensions, budget, depth + 1)
        return _eval_add(left, right)
    if op == "sub":
        left = _eval_node(args[0], env, extensions, budget, depth + 1)
        right = _eval_node(args[1], env, extensions, budget, depth + 1)
        return _eval_sub(left, right)
    if op == "call":
        name_value = _eval_node(args[0], env, extensions, budget, depth + 1)
        if not isinstance(name_value, str) or not name_value:
            raise PolicyError("EVALUATION_ERROR", "extension function name must be a string")
        if not extensions.is_declared(name_value):
            raise PolicyError(
                "UNKNOWN_EXTENSION",
                f"extension function '{name_value}' is not declared or whitelisted",
                {"function": name_value},
            )
        call_args = [
            _eval_node(arg, env, extensions, budget, depth + 1)
            for arg in args[1:]
        ]
        try:
            result = extensions.call(name_value, call_args)
        except PolicyError:
            raise
        except Exception as exc:
            raise PolicyError(
                "EXTENSION_EXECUTION_ERROR",
                f"extension function '{name_value}' failed: {type(exc).__name__}",
                {"function": name_value},
            )
        size = estimate_size(result, cap=budget.max_output_size)
        if size > budget.max_output_size:
            raise limit_exceeded(
                "extension return value exceeds max_output_size",
                {
                    "function": name_value,
                    "size": size,
                    "max_output_size": budget.max_output_size,
                },
            )
        return result

    raise PolicyError("EVALUATION_ERROR", f"unknown expression op: {op}")


def evaluate_program(
    program: RuleProgram,
    input_data: Dict[str, Any],
    extensions: Optional[ExtensionPort] = None,
    max_steps: Optional[int] = None,
    max_depth: Optional[int] = None,
    max_output_size: Optional[int] = None,
) -> EvaluationResult:
    if not isinstance(input_data, dict):
        raise PolicyError("INVALID_INPUT", "evaluation input must be a JSON object")
    ext = extensions if extensions is not None else NullExtensionPort()
    base = program.limits
    limits = Limits(
        max_steps=_validated_limit(max_steps, base.max_steps, HARD_MAX_STEPS, 1, "max_steps"),
        max_depth=_validated_limit(max_depth, base.max_depth, HARD_MAX_DEPTH, 1, "max_depth"),
        max_output_size=_validated_limit(
            max_output_size, base.max_output_size, HARD_MAX_OUTPUT_SIZE, 0, "max_output_size"
        ),
    )
    budget = _Budget(limits)
    ordered = sorted(
        enumerate(program.rules),
        key=lambda item: (-float(item[1].priority), item[0]),
    )
    for _, rule in ordered:
        matched = truthy(_eval_node(rule.when, input_data, ext, budget, 1))
        if matched:
            decision = rule.then.get("decision")
            size = estimate_size(decision, cap=budget.max_output_size)
            if size > budget.max_output_size:
                raise limit_exceeded(
                    "decision output exceeds max_output_size",
                    {
                        "rule_id": rule.id,
                        "size": size,
                        "max_output_size": budget.max_output_size,
                    },
                )
            return EvaluationResult(
                decision=decision,
                rule_id=rule.id,
                rule_version=program.rule_version,
                schema_version=program.schema_version,
            )
    raise PolicyError(
        "NO_MATCH",
        "no rule matched the input",
        {"rule_count": len(program.rules), "steps": budget.steps},
    )
