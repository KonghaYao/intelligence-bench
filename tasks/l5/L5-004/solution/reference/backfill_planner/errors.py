class BackfillError(Exception):
    prefix = "ERROR"


class InvalidSpecError(BackfillError):
    prefix = "INVALID_SPEC"


class UnknownTableError(BackfillError):
    prefix = "UNKNOWN_TABLE"


class TableDependencyCycleError(BackfillError):
    prefix = "TABLE_DEPENDENCY_CYCLE"


class InvalidPlanError(BackfillError):
    prefix = "INVALID_PLAN"


class InvalidStateError(BackfillError):
    prefix = "INVALID_STATE"
