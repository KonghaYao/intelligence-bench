"""Deterministic discrete-round lock coordinator."""

from .engine import ValidationError, run_scenario

__all__ = ["run_scenario", "ValidationError"]
__version__ = "1.0.0"
