from typing import Any, Iterable, Mapping, Protocol, runtime_checkable

from synccore.contracts.models import Record


@runtime_checkable
class SourcePlugin(Protocol):
    """Source plugin contract.

    Implementations are constructed with an options mapping and return an
    iterable of Record objects from read().
    """

    def read(self) -> Iterable[Record]:
        ...


@runtime_checkable
class TargetPlugin(Protocol):
    """Target plugin contract.

    write() must be idempotent for a given (task_id, record.key). It returns
    True when data was newly written and False when it already existed.
    """

    def write(self, task_id: str, record: Record) -> bool:
        ...
