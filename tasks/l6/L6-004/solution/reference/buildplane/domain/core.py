from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Dict, Optional, Set


class BuildPlaneError(Exception):
    pass


class InvalidStateTransition(BuildPlaneError):
    pass


class TaskNotFound(BuildPlaneError):
    pass


class ObjectNotFound(BuildPlaneError):
    pass


class LeaseConflict(BuildPlaneError):
    pass


class LeaseExpired(BuildPlaneError):
    pass


class StaleEpoch(BuildPlaneError):
    pass


class DuplicateCompletion(BuildPlaneError):
    pass


class TaskStatus(str, Enum):
    QUEUED = "queued"
    LEASED = "leased"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    RELEASED = "released"


ALLOWED_TRANSITIONS: Dict[TaskStatus, Set[TaskStatus]] = {
    TaskStatus.QUEUED: {TaskStatus.LEASED},
    TaskStatus.LEASED: {TaskStatus.RUNNING, TaskStatus.RELEASED, TaskStatus.FAILED},
    TaskStatus.RUNNING: {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.RELEASED},
    TaskStatus.RELEASED: {TaskStatus.QUEUED},
    TaskStatus.SUCCEEDED: set(),
    TaskStatus.FAILED: set(),
}


def ensure_transition(current: TaskStatus, target: TaskStatus) -> None:
    if target not in ALLOWED_TRANSITIONS.get(current, set()):
        raise InvalidStateTransition(f"illegal transition {current.value} -> {target.value}")


@dataclass
class Task:
    id: str
    command: str
    payload: str
    status: TaskStatus
    epoch: int
    lease_owner: Optional[str]
    lease_expires_at: Optional[float]
    result_hash: Optional[str]
    error: Optional[str]
    created_at: float
    updated_at: float


def transition(task: Task, target: TaskStatus, now: float) -> None:
    ensure_transition(task.status, target)
    task.status = target
    task.updated_at = now


@dataclass
class Lease:
    task_id: str
    epoch: int
    owner: str
    leased_at: float
    expires_at: float
    active: bool
    released_at: Optional[float]


@dataclass
class ObjectMeta:
    hash: str
    size: int
    created_at: float
    last_accessed_at: Optional[float] = None


@dataclass
class Completion:
    task_id: str
    epoch: int
    result_hash: str
    confirmed_at: float
