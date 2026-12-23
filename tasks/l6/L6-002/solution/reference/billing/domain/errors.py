class BillingError(Exception):
    """Base class for all billing domain errors."""


class ValidationError(BillingError):
    """Raised when input data, rules or requests are invalid."""


class InjectedCrash(BillingError):
    """Raised to simulate a crash at a deterministic boundary."""
