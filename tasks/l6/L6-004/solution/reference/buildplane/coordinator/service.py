from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional, Sequence

from buildplane.domain.core import (
    DuplicateCompletion,
    InvalidStateTransition,
    Lease,
    LeaseConflict,
    LeaseExpired,
    ObjectNotFound,
    StaleEpoch,
    Task,
    TaskNotFound,
    TaskStatus,
    transition,
)
from buildplane.observability.events import EventLogger
from buildplane.ports.interfaces import Clock, ObjectStore, QueuePort, SchedulerPolicy, TaskStore


def serialize_task(task: Task) -> Dict[str, Any]:
    return {
        "id": task.id,
        "command": task.command,
        "payload": task.payload,
        "status": task.status.value,
        "epoch": task.epoch,
        "lease_owner": task.lease_owner,
        "lease_expires_at": task.lease_expires_at,
        "result_hash": task.result_hash,
        "error": task.error,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
    }


def _serialize_lease(lease: Lease) -> Dict[str, Any]:
    return {
        "task_id": lease.task_id,
        "epoch": lease.epoch,
        "owner": lease.owner,
        "leased_at": lease.leased_at,
        "expires_at": lease.expires_at,
        "active": lease.active,
        "released_at": lease.released_at,
    }


class Coordinator:
    def __init__(
        self,
        task_store: TaskStore,
        object_store: ObjectStore,
        queue: QueuePort,
        clock: Clock,
        scheduler: SchedulerPolicy,
        events: Optional[EventLogger] = None,
    ) -> None:
        self.task_store = task_store
        self.object_store = object_store
        self.queue = queue
        self.clock = clock
        self.scheduler = scheduler
        self.events = events

    def _emit(self, event: str, **fields: Any) -> None:
        if self.events is not None:
            self.events.emit(event, **fields)

    def submit(self, command: str, payload: str = "", refs: Sequence[str] = ()) -> Task:
        now = self.clock.now()
        task = Task(
            id=uuid.uuid4().hex,
            command=command,
            payload=payload,
            status=TaskStatus.QUEUED,
            epoch=0,
            lease_owner=None,
            lease_expires_at=None,
            result_hash=None,
            error=None,
            created_at=now,
            updated_at=now,
        )
        with self.task_store.transaction():
            for object_hash in refs:
                if not self.object_store.exists(object_hash):
                    raise ObjectNotFound(object_hash)
            self.task_store.insert_task(task, list(refs))
            self.queue.enqueue(task.id, now)
        self._emit("task_submitted", task_id=task.id)
        return task

    def get_task(self, task_id: str) -> Task:
        task = self.task_store.get_task(task_id)
        if task is None:
            raise TaskNotFound(task_id)
        return task

    def _validate_lease_locked(
        self,
        task: Task,
        epoch: int,
        owner: str,
        now: float,
        check_expiry: bool = True,
    ) -> Lease:
        if task.epoch != epoch:
            raise StaleEpoch(f"task {task.id} epoch is {task.epoch}, got {epoch}")
        lease = self.task_store.get_active_lease(task.id)
        if lease is None or lease.epoch != epoch or lease.owner != owner:
            raise StaleEpoch(f"no matching active lease for task {task.id} epoch {epoch}")
        if check_expiry and (lease.expires_at <= now or (task.lease_expires_at is not None and task.lease_expires_at <= now)):
            raise LeaseExpired(f"lease for task {task.id} epoch {epoch} has expired")
        return lease

    def _requeue_locked(self, task: Task, now: float) -> None:
        if task.status in (TaskStatus.LEASED, TaskStatus.RUNNING):
            self.task_store.close_active_lease(task.id, now)
            self.task_store.clear_staged(task.id)
            transition(task, TaskStatus.RELEASED, now)
        elif task.status != TaskStatus.RELEASED:
            raise InvalidStateTransition(f"cannot requeue task in state {task.status.value}")
        task.lease_owner = None
        task.lease_expires_at = None
        transition(task, TaskStatus.QUEUED, now)
        self.task_store.update_task(task)
        self.queue.enqueue(task.id, now)

    def _recover_locked(self, now: float) -> List[str]:
        recovered: List[str] = []
        for task in self.task_store.list_expired(now):
            self._requeue_locked(task, now)
            recovered.append(task.id)

        tasks = self.task_store.list_tasks()
        for task in tasks:
            if task.status == TaskStatus.RELEASED:
                transition(task, TaskStatus.QUEUED, now)
                self.task_store.update_task(task)
                self.queue.enqueue(task.id, now)
                recovered.append(task.id)
            elif task.status == TaskStatus.QUEUED and not self.queue.contains(task.id):
                self.queue.enqueue(task.id, now)

        for queued_id in list(self.queue.list_all()):
            task = self.task_store.get_task(queued_id)
            if task is None or task.status != TaskStatus.QUEUED:
                self.queue.remove(queued_id)
        return recovered

    def _release_expired_locked(self, now: float) -> List[str]:
        recovered: List[str] = []
        for task in self.task_store.list_expired(now):
            if task.status in (TaskStatus.LEASED, TaskStatus.RUNNING):
                self.task_store.close_active_lease(task.id, now)
                self.task_store.clear_staged(task.id)
                transition(task, TaskStatus.RELEASED, now)
                task.lease_owner = None
                task.lease_expires_at = None
                self.task_store.update_task(task)
                self.queue.remove(task.id)
                recovered.append(task.id)
        return recovered

    def recover(self) -> Dict[str, Any]:
        now = self.clock.now()
        with self.task_store.transaction():
            recovered = self._release_expired_locked(now)
        self._emit("recovered", count=len(recovered), task_ids=recovered)
        return {"recovered": len(recovered), "task_ids": recovered, "now": now}

    def claim(self, owner: str, ttl_seconds: float) -> Optional[Task]:
        now = self.clock.now()
        with self.task_store.transaction():
            self._recover_locked(now)
            pending_ids = self.queue.list_pending(now)
            candidates: List[Task] = []
            for task_id in pending_ids:
                task = self.task_store.get_task(task_id)
                if task is not None and task.status == TaskStatus.QUEUED:
                    candidates.append(task)
            selected = self.scheduler.select_task(candidates)
            if selected is None:
                return None
            epoch = selected.epoch + 1
            expires_at = now + float(ttl_seconds)
            self.queue.remove(selected.id)
            transition(selected, TaskStatus.LEASED, now)
            selected.epoch = epoch
            selected.lease_owner = owner
            selected.lease_expires_at = expires_at
            self.task_store.update_task(selected)
            self.task_store.add_lease(selected.id, epoch, owner, now, expires_at)
        self._emit("task_leased", task_id=selected.id, epoch=epoch, owner=owner)
        return selected

    def start(self, task_id: str, epoch: int, owner: str) -> Task:
        now = self.clock.now()
        with self.task_store.transaction():
            task = self.get_task(task_id)
            if task.epoch != epoch:
                raise StaleEpoch(f"task {task_id} epoch is {task.epoch}, got {epoch}")
            if task.status != TaskStatus.LEASED:
                raise InvalidStateTransition(f"cannot start task in state {task.status.value}")
            self._validate_lease_locked(task, epoch, owner, now)
            transition(task, TaskStatus.RUNNING, now)
            self.task_store.update_task(task)
        self._emit("task_started", task_id=task_id, epoch=epoch, owner=owner)
        return task

    def renew(self, task_id: str, epoch: int, owner: str, ttl_seconds: float) -> Lease:
        now = self.clock.now()
        expires_at = now + float(ttl_seconds)
        with self.task_store.transaction():
            task = self.get_task(task_id)
            if task.status not in (TaskStatus.LEASED, TaskStatus.RUNNING):
                raise InvalidStateTransition(f"cannot renew task in state {task.status.value}")
            self._validate_lease_locked(task, epoch, owner, now)
            task.lease_expires_at = expires_at
            task.updated_at = now
            self.task_store.update_task(task)
            self.task_store.update_lease_expiry(task_id, epoch, expires_at)
            lease = self.task_store.get_active_lease(task_id)
            assert lease is not None
        self._emit("lease_renewed", task_id=task_id, epoch=epoch, owner=owner, expires_at=expires_at)
        return lease

    def stage_result(self, task_id: str, epoch: int, owner: str, data: bytes) -> str:
        now = self.clock.now()
        with self.task_store.transaction():
            task = self.get_task(task_id)
            if task.epoch != epoch:
                raise StaleEpoch(f"task {task_id} epoch is {task.epoch}, got {epoch}")
            if task.status not in (TaskStatus.LEASED, TaskStatus.RUNNING):
                raise InvalidStateTransition(f"cannot stage result in state {task.status.value}")
            self._validate_lease_locked(task, epoch, owner, now)
            object_hash = self.object_store.put(data, now)
            self.task_store.add_staged(task_id, epoch, object_hash, now)
        self._emit("result_staged", task_id=task_id, epoch=epoch, object_hash=object_hash)
        return object_hash

    def complete(
        self,
        task_id: str,
        epoch: int,
        owner: str,
        result_hash: Optional[str] = None,
        result_data: Optional[bytes] = None,
    ) -> Task:
        now = self.clock.now()
        with self.task_store.transaction():
            task = self.get_task(task_id)
            if task.epoch != epoch:
                raise StaleEpoch(f"task {task_id} epoch is {task.epoch}, got {epoch}")
            if task.status not in (TaskStatus.LEASED, TaskStatus.RUNNING):
                raise InvalidStateTransition(f"cannot complete task in state {task.status.value}")
            self._validate_lease_locked(task, epoch, owner, now)

            if result_data is not None:
                result_hash = self.object_store.put(result_data, now)
            if not result_hash:
                raise ValueError("result hash or result data is required")

            if task.status == TaskStatus.LEASED:
                transition(task, TaskStatus.RUNNING, now)
            if not self.task_store.add_result(task_id, epoch, result_hash, now):
                raise DuplicateCompletion(task_id)
            transition(task, TaskStatus.SUCCEEDED, now)
            task.result_hash = result_hash
            task.error = None
            task.lease_owner = None
            task.lease_expires_at = None
            self.task_store.update_task(task)
            self.task_store.close_active_lease(task_id, now)
            self.task_store.clear_staged(task_id)
        self._emit("task_completed", task_id=task_id, epoch=epoch, owner=owner, result_hash=result_hash)
        return task

    def fail(self, task_id: str, epoch: int, owner: str, error: str) -> Task:
        now = self.clock.now()
        with self.task_store.transaction():
            task = self.get_task(task_id)
            if task.epoch != epoch:
                raise StaleEpoch(f"task {task_id} epoch is {task.epoch}, got {epoch}")
            if task.status not in (TaskStatus.LEASED, TaskStatus.RUNNING):
                raise InvalidStateTransition(f"cannot fail task in state {task.status.value}")
            self._validate_lease_locked(task, epoch, owner, now)
            transition(task, TaskStatus.FAILED, now)
            task.error = error
            task.lease_owner = None
            task.lease_expires_at = None
            self.task_store.update_task(task)
            self.task_store.close_active_lease(task_id, now)
            self.task_store.clear_staged(task_id)
        return task

    def release(self, task_id: str, epoch: int, owner: str) -> Task:
        now = self.clock.now()
        with self.task_store.transaction():
            task = self.get_task(task_id)
            if task.epoch != epoch:
                raise StaleEpoch(f"task {task_id} epoch is {task.epoch}, got {epoch}")
            if task.status not in (TaskStatus.LEASED, TaskStatus.RUNNING):
                raise InvalidStateTransition(f"cannot release task in state {task.status.value}")
            self._validate_lease_locked(task, epoch, owner, now, check_expiry=False)
            self._requeue_locked(task, now)
        return task

    def list_active_leases(self) -> List[Dict[str, Any]]:
        return [_serialize_lease(lease) for lease in self.task_store.list_active_leases()]

    def status(self, task_id: str) -> Dict[str, Any]:
        task = self.get_task(task_id)
        lease = self.task_store.get_active_lease(task_id)
        completions = self.task_store.list_results(task_id)
        data = serialize_task(task)
        data["active_lease"] = _serialize_lease(lease) if lease else None
        data["completion_count"] = len(completions)
        data["completions"] = [
            {
                "task_id": item.task_id,
                "epoch": item.epoch,
                "result_hash": item.result_hash,
                "confirmed_at": item.confirmed_at,
            }
            for item in completions
        ]
        return data

    def list_tasks(self) -> List[Dict[str, Any]]:
        return [serialize_task(task) for task in self.task_store.list_tasks()]
