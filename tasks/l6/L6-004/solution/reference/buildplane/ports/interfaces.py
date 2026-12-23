from __future__ import annotations

from typing import Any, ContextManager, List, Optional, Protocol, Sequence, Set

from buildplane.domain.core import Completion, Lease, ObjectMeta, Task


class Clock(Protocol):
    def now(self) -> float:
        ...


class TaskStore(Protocol):
    def transaction(self) -> ContextManager[Any]:
        ...

    def get_task(self, task_id: str) -> Optional[Task]:
        ...

    def list_tasks(self) -> List[Task]:
        ...

    def list_expired(self, now: float) -> List[Task]:
        ...

    def insert_task(self, task: Task, refs: Sequence[str]) -> None:
        ...

    def update_task(self, task: Task) -> None:
        ...

    def add_lease(self, task_id: str, epoch: int, owner: str, leased_at: float, expires_at: float) -> None:
        ...

    def close_active_lease(self, task_id: str, released_at: float) -> None:
        ...

    def update_lease_expiry(self, task_id: str, epoch: int, expires_at: float) -> None:
        ...

    def get_active_lease(self, task_id: str) -> Optional[Lease]:
        ...

    def list_active_leases(self) -> List[Lease]:
        ...

    def add_result(self, task_id: str, epoch: int, result_hash: str, confirmed_at: float) -> bool:
        ...

    def count_results(self, task_id: str) -> int:
        ...

    def list_results(self, task_id: str) -> List[Completion]:
        ...

    def add_staged(self, task_id: str, epoch: int, object_hash: str, created_at: float) -> None:
        ...

    def clear_staged(self, task_id: str, epoch: Optional[int] = None) -> None:
        ...


class ObjectStore(Protocol):
    def put(self, data: bytes, now: float) -> str:
        ...

    def exists(self, object_hash: str) -> bool:
        ...

    def get(self, object_hash: str, now: Optional[float] = None) -> bytes:
        ...

    def stat(self, object_hash: str) -> Optional[ObjectMeta]:
        ...

    def list_objects(self) -> List[ObjectMeta]:
        ...

    def delete(self, object_hash: str) -> bool:
        ...

    def total_size(self) -> int:
        ...

    def sweep_orphan_files(self) -> int:
        ...


class QueuePort(Protocol):
    def enqueue(self, task_id: str, now: float, available_at: Optional[float] = None) -> None:
        ...

    def remove(self, task_id: str) -> None:
        ...

    def contains(self, task_id: str) -> bool:
        ...

    def list_pending(self, now: float) -> List[str]:
        ...

    def list_all(self) -> List[str]:
        ...


class ReferenceQueryPort(Protocol):
    def protected_hashes(self, now: float) -> Set[str]:
        ...


class SchedulerPolicy(Protocol):
    def select_task(self, tasks: Sequence[Task]) -> Optional[Task]:
        ...


class EvictionPolicy(Protocol):
    def order(self, objects: Sequence[ObjectMeta]) -> List[ObjectMeta]:
        ...
