class SnapkeeperError(Exception):
    pass


class LockError(SnapkeeperError):
    pass


class ManifestError(SnapkeeperError):
    pass


class FaultInjected(SnapkeeperError):
    pass


class RestoreError(SnapkeeperError):
    pass


class BackupError(SnapkeeperError):
    pass


class PruneError(SnapkeeperError):
    pass


class MigrationError(SnapkeeperError):
    pass
