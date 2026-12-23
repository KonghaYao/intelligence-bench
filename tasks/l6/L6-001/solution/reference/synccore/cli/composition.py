from synccore.adapters.local_target import LocalJsonlTarget
from synccore.contracts.registry import PluginRegistry
from synccore.plugins.local_source import LocalFileSourcePlugin


def build_registry():
    """Composition root: register concrete built-ins by contract name."""

    registry = PluginRegistry()
    registry.register_source("local_file", LocalFileSourcePlugin)
    registry.register_target("local_target", LocalJsonlTarget)
    return registry
