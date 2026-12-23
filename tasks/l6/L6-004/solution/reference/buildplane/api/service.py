from __future__ import annotations

from typing import Any, Dict, List, Optional

from buildplane.coordinator.service import Coordinator, serialize_task
from buildplane.domain.core import ObjectNotFound, Task, TaskStatus
from buildplane.gc.collector import GCCollector
from buildplane.ports.interfaces import Clock, ObjectStore


def artifact_bytes(task: Task) -> bytes:
    text = task.payload if task.payload else task.command
    return text.encode("utf-8")


def _is_fault(value: Any) -> bool:
    if value is True:
        return True
    if not value:
        return False
    normalized = str(value).strip().lower().replace("_", "-")
    return normalized in ("after-write", "after-write-before-confirm", "before-confirm")


class BuildPlaneAPI:
    def __init__(
        self,
        coordinator: Coordinator,
        collector: GCCollector,
        object_store: ObjectStore,
        clock: Clock,
        default_fault: Any = None,
    ) -> None:
        self.coordinator = coordinator
        self.collector = collector
        self.object_store = object_store
        self.clock = clock
        self.default_fault = default_fault

    def submit(self, command: str, payload: str = "", refs: Optional[List[str]] = None) -> Dict[str, Any]:
        task = self.coordinator.submit(command, payload, refs or [])
        return serialize_task(task)

    def status(self, task_id: str) -> Dict[str, Any]:
        return self.coordinator.status(task_id)

    def list_tasks(self) -> List[Dict[str, Any]]:
        return self.coordinator.list_tasks()

    def claim(self, worker: str, ttl: float) -> Optional[Dict[str, Any]]:
        task = self.coordinator.claim(worker, ttl)
        return serialize_task(task) if task else None

    def lease_start(self, task_id: str, epoch: int, worker: str) -> Dict[str, Any]:
        return serialize_task(self.coordinator.start(task_id, epoch, worker))

    def lease_renew(self, task_id: str, epoch: int, worker: str, ttl: float) -> Dict[str, Any]:
        lease = self.coordinator.renew(task_id, epoch, worker, ttl)
        return {
            "task_id": lease.task_id,
            "epoch": lease.epoch,
            "owner": lease.owner,
            "expires_at": lease.expires_at,
        }

    def lease_release(self, task_id: str, epoch: int, worker: str) -> Dict[str, Any]:
        return serialize_task(self.coordinator.release(task_id, epoch, worker))

    def lease_complete(
        self,
        task_id: str,
        epoch: int,
        worker: str,
        result_hash: Optional[str] = None,
        result_data: Optional[bytes] = None,
    ) -> Dict[str, Any]:
        if result_hash is None and result_data is None:
            task = self.coordinator.get_task(task_id)
            result_data = artifact_bytes(task)
        task = self.coordinator.complete(
            task_id,
            epoch,
            worker,
            result_hash=result_hash,
            result_data=result_data,
        )
        return serialize_task(task)

    def active_leases(self) -> List[Dict[str, Any]]:
        return self.coordinator.list_active_leases()

    def recover(self) -> Dict[str, Any]:
        return self.coordinator.recover()

    def gc(self, retention_seconds: float, quota_bytes: Optional[int] = None, max_delete: Optional[int] = None) -> Dict[str, Any]:
        return self.collector.collect(retention_seconds=retention_seconds, quota_bytes=quota_bytes, max_delete=max_delete)

    def put_object(self, data: bytes) -> Dict[str, Any]:
        now = self.clock.now()
        object_hash = self.object_store.put(data, now)
        meta = self.object_store.stat(object_hash)
        return {"hash": object_hash, "size": meta.size if meta else len(data)}

    def list_objects(self) -> List[Dict[str, Any]]:
        return [
            {
                "hash": obj.hash,
                "size": obj.size,
                "created_at": obj.created_at,
                "last_accessed_at": obj.last_accessed_at,
            }
            for obj in self.object_store.list_objects()
        ]

    def stat_object(self, object_hash: str) -> Dict[str, Any]:
        obj = self.object_store.stat(object_hash)
        if obj is None:
            raise ObjectNotFound(object_hash)
        return {
            "hash": obj.hash,
            "size": obj.size,
            "created_at": obj.created_at,
            "last_accessed_at": obj.last_accessed_at,
        }

    def get_object(self, object_hash: str) -> bytes:
        return self.object_store.get(object_hash, self.clock.now())

    def run_worker_once(self, worker: str, ttl: float, fault: Any = None) -> Dict[str, Any]:
        task = self.coordinator.claim(worker, ttl)
        if task is None:
            return {"status": "idle", "worker": worker}
        self.coordinator.start(task.id, task.epoch, worker)
        data = artifact_bytes(task)
        object_hash = self.coordinator.stage_result(task.id, task.epoch, worker, data)
        actual_fault = fault if fault is not None else self.default_fault
        if _is_fault(actual_fault):
            return {
                "status": "crashed",
                "fault": "after-write-before-confirm",
                "worker": worker,
                "task_id": task.id,
                "epoch": task.epoch,
                "artifact_hash": object_hash,
            }
        completed = self.coordinator.complete(
            task.id,
            task.epoch,
            worker,
            result_hash=object_hash,
        )
        return {
            "status": "succeeded",
            "worker": worker,
            "task_id": completed.id,
            "epoch": completed.epoch,
            "result_hash": completed.result_hash,
            "task_status": completed.status.value,
        }
