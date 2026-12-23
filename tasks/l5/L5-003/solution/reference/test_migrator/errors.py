class MigrationError(Exception):
    prefix = "INVALID_INVENTORY:"


class InventoryError(MigrationError):
    prefix = "INVALID_INVENTORY:"


class UnknownFixtureError(MigrationError):
    prefix = "UNKNOWN_FIXTURE:"


class FixtureCycleError(MigrationError):
    prefix = "FIXTURE_CYCLE:"


class ConcurrencyError(MigrationError):
    prefix = "INVALID_CONCURRENCY:"


class PlanError(Exception):
    prefix = "INVALID_PLAN:"
