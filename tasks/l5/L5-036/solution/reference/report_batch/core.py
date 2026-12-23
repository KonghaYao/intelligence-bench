from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class ScenarioError(ValueError):
    pass


def _reject_constant(value: str) -> Any:
    raise ScenarioError(f"invalid JSON constant: {value}")


def _is_finite_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
    )


def _require_nonempty_string(value: Any, field_name: str) -> None:
    if not isinstance(value, str) or value == "":
        raise ScenarioError(f"{field_name} must be a non-empty string")


def validate_scenario(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ScenarioError("scenario must be a JSON object")

    required_top = (
        "batch_id",
        "lease_ttl",
        "max_attempts",
        "workers",
        "jobs",
        "events",
    )
    for key in required_top:
        if key not in data:
            raise ScenarioError(f"missing required field: {key}")

    if not isinstance(data["batch_id"], str):
        raise ScenarioError("batch_id must be a string")

    if not _is_finite_number(data["lease_ttl"]) or data["lease_ttl"] < 0:
        raise ScenarioError("lease_ttl must be a non-negative finite number")

    max_attempts = data["max_attempts"]
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts <= 0:
        raise ScenarioError("max_attempts must be a positive integer")

    workers_raw = data["workers"]
    if not isinstance(workers_raw, list):
        raise ScenarioError("workers must be a list")
    workers: list[str] = []
    worker_set: set[str] = set()
    for worker in workers_raw:
        _require_nonempty_string(worker, "worker id")
        if worker in worker_set:
            raise ScenarioError(f"duplicate worker id: {worker}")
        worker_set.add(worker)
        workers.append(worker)

    jobs_raw = data["jobs"]
    if not isinstance(jobs_raw, list):
        raise ScenarioError("jobs must be a list")
    job_ids: set[str] = set()
    for index, job in enumerate(jobs_raw):
        if not isinstance(job, dict):
            raise ScenarioError(f"jobs[{index}] must be an object")
        for key in ("job_id", "priority", "output"):
            if key not in job:
                raise ScenarioError(f"jobs[{index}] missing required field: {key}")
        job_id = job["job_id"]
        _require_nonempty_string(job_id, f"jobs[{index}].job_id")
        if job_id in job_ids:
            raise ScenarioError(f"duplicate job_id: {job_id}")
        if not _is_finite_number(job["priority"]):
            raise ScenarioError(f"jobs[{index}].priority must be a finite number")
        job_ids.add(job_id)

    events_raw = data["events"]
    if not isinstance(events_raw, list):
        raise ScenarioError("events must be a list")

    valid_types = {
        "heartbeat",
        "complete",
        "fail",
        "worker_offline",
        "worker_ready",
        "tick",
    }

    for index, event in enumerate(events_raw):
        if not isinstance(event, dict):
            raise ScenarioError(f"events[{index}] must be an object")
        if "t" not in event:
            raise ScenarioError(f"events[{index}] missing required field: t")
        if not _is_finite_number(event["t"]) or event["t"] < 0:
            raise ScenarioError(f"events[{index}].t must be a non-negative finite number")
        event_type = event.get("type")
        if event_type not in valid_types:
            raise ScenarioError(f"events[{index}] has invalid type: {event_type!r}")

        if event_type in {"heartbeat", "complete", "fail"}:
            worker = event.get("worker")
            job = event.get("job")
            attempt = event.get("attempt")
            if not isinstance(worker, str) or worker not in worker_set:
                raise ScenarioError(f"events[{index}] references unknown worker")
            if not isinstance(job, str) or job not in job_ids:
                raise ScenarioError(f"events[{index}] references unknown job")
            if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt <= 0:
                raise ScenarioError(f"events[{index}].attempt must be a positive integer")
            if event_type == "fail" and "error" not in event:
                raise ScenarioError(f"events[{index}] fail event missing error")
        elif event_type in {"worker_offline", "worker_ready"}:
            worker = event.get("worker")
            if not isinstance(worker, str) or worker not in worker_set:
                raise ScenarioError(f"events[{index}] references unknown worker")

    return data


def load_scenario(path: str | Path) -> dict[str, Any]:
    try:
        with Path(path).open("r", encoding="utf-8") as handle:
            data = json.load(handle, parse_constant=_reject_constant)
    except ScenarioError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ScenarioError(str(exc)) from exc
    return validate_scenario(data)


@dataclass
class Lease:
    job_id: str
    worker: str
    attempt: int
    last_seen: float | int
    history_index: int


@dataclass
class JobState:
    job_id: str
    priority: float | int
    expected_output: Any
    status: str = "ready"
    attempts: int = 0
    accepted_attempt: int | None = None
    accepted_worker: str | None = None
    current_worker: str | None = None
    accepted_output: Any = None
    history: list[dict[str, Any]] = field(default_factory=list)
    last_failed_worker: str | None = None


class Coordinator:
    def __init__(self, scenario: dict[str, Any]) -> None:
        self.batch_id: str = scenario["batch_id"]
        self.lease_ttl: float | int = scenario["lease_ttl"]
        self.max_attempts: int = scenario["max_attempts"]

        self.jobs: dict[str, JobState] = {}
        for item in scenario["jobs"]:
            job = JobState(
                job_id=item["job_id"],
                priority=item["priority"],
                expected_output=item["output"],
            )
            self.jobs[job.job_id] = job

        self.workers: set[str] = set(scenario["workers"])
        self.online: set[str] = set(self.workers)

        self.ready: set[str] = set(self.jobs)
        self.active: dict[str, Lease] = {}
        self.by_worker: dict[str, str] = {}

        self.dispatches: list[dict[str, Any]] = []
        self.stale_results: list[dict[str, Any]] = []

        self.dispatch_count = 0
        self.lease_expirations = 0
        self.reassignments = 0

        indexed_events = list(enumerate(scenario["events"]))
        indexed_events.sort(key=lambda pair: (pair[1]["t"], pair[0]))
        self.events: list[dict[str, Any]] = [event for _, event in indexed_events]

        # Initial scheduling at t=0 happens before processing any event.
        self._dispatch(0)

    def _record_stale(self, event: dict[str, Any], reason: str) -> None:
        record: dict[str, Any] = {
            "t": event["t"],
            "type": event["type"],
            "worker": event["worker"],
            "job_id": event["job"],
            "attempt": event["attempt"],
            "reason": reason,
        }
        if "output" in event:
            record["output"] = event["output"]
        if "error" in event:
            record["error"] = event["error"]
        self.stale_results.append(record)

    def _stale_reason(self, event: dict[str, Any]) -> str:
        job = self.jobs[event["job"]]
        if job.status == "completed":
            return "job_already_completed"
        if job.status == "failed":
            return "job_failed"
        lease = self.active.get(job.job_id)
        if lease is None:
            return "no_active_lease"
        if lease.worker != event["worker"]:
            return "worker_mismatch"
        if lease.attempt != event["attempt"]:
            return "attempt_mismatch"
        return "lease_mismatch"

    def _matching_lease(self, event: dict[str, Any]) -> Lease | None:
        job_id = event["job"]
        job = self.jobs[job_id]
        lease = self.active.get(job_id)
        if job.status != "active" or lease is None:
            return None
        if lease.worker != event["worker"] or lease.attempt != event["attempt"]:
            return None
        return lease

    def _remove_lease(self, lease: Lease) -> None:
        self.active.pop(lease.job_id, None)
        if self.by_worker.get(lease.worker) == lease.job_id:
            self.by_worker.pop(lease.worker, None)

    def _complete_attempt(self, lease: Lease, output: Any) -> None:
        job = self.jobs[lease.job_id]
        job.history[lease.history_index]["outcome"] = "completed"
        self._remove_lease(lease)

        job.status = "completed"
        job.accepted_attempt = lease.attempt
        job.accepted_worker = lease.worker
        job.accepted_output = output
        job.current_worker = None
        self.ready.discard(job.job_id)

    def _finish_attempt(self, lease: Lease, outcome: str) -> None:
        job = self.jobs[lease.job_id]
        job.history[lease.history_index]["outcome"] = outcome
        self._remove_lease(lease)

        job.current_worker = None
        job.last_failed_worker = lease.worker

        if job.attempts < self.max_attempts:
            job.status = "ready"
            self.ready.add(job.job_id)
        else:
            job.status = "failed"
            self.ready.discard(job.job_id)

    def _expire_leases(self, now: float | int) -> None:
        expired = [
            lease
            for lease in self.active.values()
            if now - lease.last_seen > self.lease_ttl
        ]
        expired.sort(key=lambda lease: (lease.worker, lease.job_id))

        for lease in expired:
            current = self.active.get(lease.job_id)
            if current is not lease:
                continue
            self.lease_expirations += 1
            self._finish_attempt(lease, "lease_expired")

    def _dispatch_one(self, job: JobState, worker: str, now: float | int) -> None:
        job.attempts += 1
        attempt = job.attempts
        history_index = len(job.history)
        job.history.append(
            {
                "attempt": attempt,
                "worker": worker,
                "outcome": "active",
            }
        )

        lease = Lease(
            job_id=job.job_id,
            worker=worker,
            attempt=attempt,
            last_seen=now,
            history_index=history_index,
        )
        self.active[job.job_id] = lease
        self.by_worker[worker] = job.job_id
        self.ready.remove(job.job_id)

        job.status = "active"
        job.current_worker = worker

        if attempt > 1:
            self.reassignments += 1
        self.dispatch_count += 1
        self.dispatches.append(
            {
                "t": now,
                "job_id": job.job_id,
                "worker": worker,
                "attempt": attempt,
            }
        )

    def _dispatch(self, now: float | int) -> None:
        while self.ready:
            idle_workers = sorted(
                worker for worker in self.online if worker not in self.by_worker
            )
            if not idle_workers:
                return

            job_id = min(
                self.ready,
                key=lambda candidate: (self.jobs[candidate].priority, candidate),
            )
            job = self.jobs[job_id]

            last_failed = job.last_failed_worker
            if last_failed in idle_workers and len(idle_workers) > 1:
                candidates = [worker for worker in idle_workers if worker != last_failed]
            else:
                candidates = idle_workers

            worker = candidates[0]
            self._dispatch_one(job, worker, now)

    def _handle_event(self, event: dict[str, Any]) -> None:
        now = event["t"]
        event_type = event["type"]

        if event_type in {"heartbeat", "complete", "fail"}:
            lease = self._matching_lease(event)
            if lease is None:
                self._record_stale(event, self._stale_reason(event))
                return

            if event_type == "heartbeat":
                lease.last_seen = now
            elif event_type == "complete":
                job = self.jobs[event["job"]]
                if "output" in event:
                    output = event["output"]
                else:
                    output = job.expected_output
                self._complete_attempt(lease, output)
            else:
                self._finish_attempt(lease, "failed")
            return

        if event_type == "worker_offline":
            worker = event["worker"]
            self.online.discard(worker)
            job_id = self.by_worker.get(worker)
            if job_id is not None:
                lease = self.active.get(job_id)
                if lease is not None and lease.worker == worker:
                    self._finish_attempt(lease, "worker_offline")
                else:
                    self.by_worker.pop(worker, None)
            return

        if event_type == "worker_ready":
            self.online.add(event["worker"])
            return

        # tick events only advance time; expiration and dispatch are handled by the loop.
        return

    def run(self) -> dict[str, Any]:
        for event in self.events:
            now = event["t"]
            self._expire_leases(now)
            self._handle_event(event)
            self._dispatch(now)
        return self._build_report()

    def _overall_status(self) -> str:
        statuses = [job.status for job in self.jobs.values()]
        if all(status == "completed" for status in statuses):
            return "completed"
        if statuses and all(status == "failed" for status in statuses):
            return "failed"
        return "partial"

    def _build_report(self) -> dict[str, Any]:
        job_items: list[dict[str, Any]] = []

        ordered_jobs = sorted(
            self.jobs.values(), key=lambda job: (job.priority, job.job_id)
        )
        for job in ordered_jobs:
            if job.status == "completed":
                report_worker = job.accepted_worker
                output = job.accepted_output
            elif job.status == "active":
                report_worker = job.current_worker
                output = None
            else:
                report_worker = None
                output = None

            history = [
                {
                    "attempt": item["attempt"],
                    "worker": item["worker"],
                    "outcome": item["outcome"],
                }
                for item in job.history
            ]

            job_items.append(
                {
                    "job_id": job.job_id,
                    "status": job.status,
                    "attempts": job.attempts,
                    "accepted_attempt": job.accepted_attempt,
                    "worker": report_worker,
                    "output": output,
                    "history": history,
                }
            )

        completed_count = sum(
            1 for job in self.jobs.values() if job.status == "completed"
        )
        failed_count = sum(1 for job in self.jobs.values() if job.status == "failed")

        return {
            "batch_id": self.batch_id,
            "status": self._overall_status(),
            "jobs": job_items,
            "dispatches": self.dispatches,
            "stale_results": self.stale_results,
            "metrics": {
                "dispatches": self.dispatch_count,
                "lease_expirations": self.lease_expirations,
                "reassignments": self.reassignments,
                "stale_ignored": len(self.stale_results),
                "completed": completed_count,
                "failed": failed_count,
            },
        }


def run_scenario(scenario: dict[str, Any]) -> dict[str, Any]:
    validated = validate_scenario(scenario)
    return Coordinator(validated).run()
