class SyncCoreError(Exception):
    code = "SYNC_ERROR"

    def __init__(self, message, code=None):
        super().__init__(message)
        if code is not None:
            self.code = code


class ConfigError(SyncCoreError):
    code = "CONFIG_ERROR"


class StateSchemaError(SyncCoreError):
    code = "STATE_SCHEMA_ERROR"


class PluginError(SyncCoreError):
    code = "PLUGIN_ERROR"


class StateTransitionError(SyncCoreError):
    code = "STATE_TRANSITION_ERROR"


class FaultInjected(SyncCoreError):
    code = "FAULT_INJECTED"
