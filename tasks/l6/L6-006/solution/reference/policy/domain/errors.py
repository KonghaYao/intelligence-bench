from __future__ import annotations

from typing import Any, Dict, Optional


class PolicyError(Exception):
    """Structured error used across all layers."""

    def __init__(
        self,
        code: str,
        message: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.code = code
        self.message = message or code
        self.details = details or {}
        super().__init__(f"{self.code}: {self.message}")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": False,
            "error_code": self.code,
            "message": self.message,
            "error": {
                "code": self.code,
                "message": self.message,
                "details": self.details,
            },
        }


def validation_error(message: str, details: Optional[Dict[str, Any]] = None) -> PolicyError:
    return PolicyError("VALIDATION_ERROR", message, details)


def limit_exceeded(message: str, details: Optional[Dict[str, Any]] = None) -> PolicyError:
    return PolicyError("LIMIT_EXCEEDED", message, details)
