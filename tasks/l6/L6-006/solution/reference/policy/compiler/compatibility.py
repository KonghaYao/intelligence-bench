from __future__ import annotations

from typing import Any, Dict, Optional

from ..domain.errors import PolicyError, validation_error
from .v1 import compile_v1
from .v2 import compile_v2


def _schema_version(payload: Dict[str, Any]) -> int:
    value = payload.get("schema_version")
    if value is None:
        raise validation_error("rule package is missing schema_version")
    if isinstance(value, bool):
        raise validation_error("schema_version must be an integer")
    if isinstance(value, float) and not value.is_integer():
        raise validation_error("schema_version must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise validation_error("schema_version must be an integer")
    return number


def compile_package(
    payload: Dict[str, Any],
    requested_rule_version: Optional[Any] = None,
):
    if not isinstance(payload, dict):
        raise validation_error("rule package must be JSON object")
    schema_version = _schema_version(payload)
    if schema_version == 1:
        program = compile_v1(payload)
    elif schema_version == 2:
        program = compile_v2(payload)
    else:
        raise PolicyError(
            "UNSUPPORTED_SCHEMA",
            "unsupported schema_version",
            {"schema_version": schema_version},
        )
    if requested_rule_version is not None:
        if str(program.rule_version) != str(requested_rule_version):
            raise PolicyError(
                "VERSION_MISMATCH",
                "requested rule_version does not match package",
                {
                    "requested": str(requested_rule_version),
                    "package": str(program.rule_version),
                },
            )
    return program


def validate_package(
    payload: Dict[str, Any],
    requested_rule_version: Optional[Any] = None,
) -> Dict[str, Any]:
    return compile_package(payload, requested_rule_version).summary()
