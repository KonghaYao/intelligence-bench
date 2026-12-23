from typing import Any, Protocol, Sequence

from ..domain.errors import PolicyError


class ExtensionPort(Protocol):
    def is_declared(self, name: str) -> bool:
        ...

    def call(self, name: str, args: Sequence[Any]) -> Any:
        ...


class NullExtensionPort:
    def is_declared(self, name: str) -> bool:
        return False

    def call(self, name: str, args: Sequence[Any]) -> Any:
        raise PolicyError(
            "UNKNOWN_EXTENSION",
            f"extension function '{name}' is not declared or whitelisted",
            {"function": name},
        )
