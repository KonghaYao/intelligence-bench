"""Pipeline runtime orchestration, fan-out exporters, backpressure, and checkpoints."""

import os
import time
from typing import Any, Dict, List, Optional, Tuple

from .ports import LoggerPort, PluginManagerPort, QueuePort, StatePort


class RuntimeStartError(Exception):
    pass


class PluginRuntime:
    def __init__(
        self,
        config: Dict[str, Any],
        manifests: Dict[str, Dict[str, Any]],
        manager: PluginManagerPort,
        logger: LoggerPort,
    ) -> None:
        self.config = config
        self.manifests = manifests
        self.manager = manager
        self.logger = logger
        self.source = None  # type: Optional[Dict[str, Any]]
        self.decoders = []  # type: List[Dict[str, Any]]
        self.processors = []  # type: List[Dict[str, Any]]
        self.exporters = []  # type: List[Dict[str, Any]]
        self.source_exhausted = False
        self._all_descriptors = []  # type: List[Dict[str, Any]]

    def _spawn(self, role: str, index: int, stage: Dict[str, Any]) -> Dict[str, Any]:
        name = stage["plugin"]
        manifest = self.manifests.get(name)
        if manifest is None:
            raise RuntimeStartError("manifest missing for plugin %s" % name)
        instance = "%s:%d:%s" % (role, index, name)
        timeout = float(stage.get("timeout", self.config.get("plugin_timeout", 10.0)))
        try:
            host = self.manager.start_instance(manifest, role, instance, stage.get("config", {}), timeout)
        except Exception as exc:
            raise RuntimeStartError("failed to start %s: %s" % (instance, exc))
        desc = {
            "host": host,
            "name": name,
            "role": role,
            "instance": instance,
            "timeout": timeout,
            "status": "healthy",
            "reason": None,
            "failures": 0,
            "pid": host.pid,
            "sent": 0,
            "acked": 0,
        }
        self._all_descriptors.append(desc)
        return desc

    def _degraded_descriptor(self, role: str, index: int, stage: Dict[str, Any], reason: str) -> Dict[str, Any]:
        name = stage.get("plugin")
        instance = "%s:%d:%s" % (role, index, name)
        timeout = float(stage.get("timeout", self.config.get("plugin_timeout", 10.0)))
        desc = {
            "host": None,
            "name": name,
            "role": role,
            "instance": instance,
            "timeout": timeout,
            "status": "degraded",
            "reason": reason,
            "failures": 1,
            "pid": None,
            "sent": 0,
            "acked": 0,
        }
        self.logger.error(
            "plugin_degraded",
            plugin=name,
            role=role,
            instance=instance,
            reason=reason,
        )
        self._all_descriptors.append(desc)
        return desc

    def _spawn_isolated(self, role: str, index: int, stage: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return self._spawn(role, index, stage)
        except Exception as exc:
            return self._degraded_descriptor(role, index, stage, str(exc))

    def start(self) -> "PluginRuntime":
        try:
            self.source = self._spawn("source", 0, self.config["source"])
            for index, stage in enumerate(self.config.get("decoders", [])):
                self.decoders.append(self._spawn_isolated("decoder", index, stage))
            for index, stage in enumerate(self.config.get("processors", [])):
                self.processors.append(self._spawn_isolated("processor", index, stage))
            for index, stage in enumerate(self.config.get("exporters", [])):
                self.exporters.append(self._spawn_isolated("exporter", index, stage))
        except Exception:
            self.stop()
            raise
        return self

    def stop(self) -> List[Dict[str, Any]]:
        stopped: List[Dict[str, Any]] = []
        seen = set()
        for desc in self._all_descriptors:
            host = desc.get("host")
            if host is None or id(host) in seen:
                continue
            seen.add(id(host))
            try:
                close_info = host.close()
            except Exception:
                close_info = {"pid": desc.get("pid"), "exit_code": None}
            stopped.append(
                {
                    "instance": desc.get("instance"),
                    "plugin": desc.get("name"),
                    "role": desc.get("role"),
                    "pid": desc.get("pid"),
                    "exit_code": close_info.get("exit_code"),
                }
            )
        return stopped

    def _mark_degraded(self, desc: Dict[str, Any], reason: str) -> None:
        if desc.get("status") == "degraded":
            return
        desc["status"] = "degraded"
        desc["reason"] = reason
        desc["failures"] = int(desc.get("failures", 0)) + 1
        self.logger.error(
            "plugin_degraded",
            plugin=desc.get("name"),
            role=desc.get("role"),
            instance=desc.get("instance"),
            reason=reason,
        )
        host = desc.get("host")
        if host is not None:
            try:
                if host.alive:
                    host.close()
            except Exception:
                pass

    def _request(self, desc: Dict[str, Any], message: Dict[str, Any]) -> Dict[str, Any]:
        desc["sent"] = int(desc.get("sent", 0)) + 1
        return desc["host"].request(message, timeout=desc["timeout"])

    def source_next(self) -> Optional[Dict[str, Any]]:
        if self.source is None or self.source_exhausted:
            return None
        if self.source.get("status") == "degraded":
            self.source_exhausted = True
            return None
        try:
            response = self._request(self.source, {"type": "next"})
        except Exception as exc:
            self._mark_degraded(self.source, str(exc))
            self.source_exhausted = True
            return None
        response_type = response.get("type") if isinstance(response, dict) else None
        if response_type == "end":
            self.source_exhausted = True
            return None
        if response_type == "message":
            msg = response.get("message")
            if isinstance(msg, dict) and msg.get("id") is not None:
                return {"id": str(msg.get("id")), "payload": msg.get("payload")}
            self._mark_degraded(self.source, "source returned invalid message frame")
            self.source_exhausted = True
            return None
        if response_type == "error":
            self._mark_degraded(self.source, str(response.get("error", "source error")))
            self.source_exhausted = True
            return None
        self._mark_degraded(self.source, "source protocol error: %r" % (response,))
        self.source_exhausted = True
        return None

    def _transform(self, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        current = message
        for desc in self.decoders + self.processors:
            if desc.get("status") == "degraded":
                continue
            try:
                response = self._request(desc, {"type": "process", "message": current})
            except Exception as exc:
                self._mark_degraded(desc, str(exc))
                continue
            response_type = response.get("type") if isinstance(response, dict) else None
            if response_type == "result":
                if isinstance(response.get("message"), dict):
                    new_msg = response["message"]
                    if new_msg.get("id") is None:
                        new_msg["id"] = current.get("id")
                    current = {"id": str(new_msg.get("id")), "payload": new_msg.get("payload")}
                elif isinstance(response.get("messages"), list):
                    messages = response["messages"]
                    if not messages:
                        return None
                    new_msg = messages[0]
                    current = {"id": str(new_msg.get("id", current.get("id"))), "payload": new_msg.get("payload")}
                else:
                    self._mark_degraded(desc, "processor returned invalid result")
            elif response_type == "error":
                self._mark_degraded(desc, str(response.get("error", "processor error")))
            else:
                self._mark_degraded(desc, "processor protocol error: %r" % (response,))
        return current

    def process_message(self, message: Dict[str, Any]) -> Dict[str, Any]:
        current = self._transform(message)
        if current is None:
            return {"status": "drop", "successes": [], "reason": "dropped by processor"}

        retryable = False
        successes: List[str] = []
        last_reason = None

        for desc in self.exporters:
            if desc.get("status") == "degraded":
                continue
            try:
                response = self._request(desc, {"type": "export", "message": current})
            except Exception as exc:
                self._mark_degraded(desc, str(exc))
                continue
            response_type = response.get("type") if isinstance(response, dict) else None
            if response_type == "ack":
                desc["acked"] = int(desc.get("acked", 0)) + 1
                successes.append(desc.get("instance", desc.get("name")))
            elif response_type == "error":
                reason = str(response.get("error", "exporter error"))
                last_reason = reason
                if bool(response.get("retryable")):
                    retryable = True
                    desc["failures"] = int(desc.get("failures", 0)) + 1
                    self.logger.warn(
                        "exporter_temporary_error",
                        plugin=desc.get("name"),
                        instance=desc.get("instance"),
                        reason=reason,
                    )
                else:
                    self._mark_degraded(desc, reason)
            else:
                self._mark_degraded(desc, "exporter protocol error: %r" % (response,))

        if retryable:
            return {"status": "retry", "successes": successes, "reason": last_reason or "retryable exporter error"}
        if successes:
            return {"status": "done", "successes": successes, "reason": None}
        return {"status": "retry", "successes": [], "reason": last_reason or "no exporter acknowledged"}

    def health_snapshot(self) -> Dict[str, Any]:
        plugins: List[Dict[str, Any]] = []
        degraded: List[Dict[str, Any]] = []
        for desc in self._all_descriptors:
            host = desc.get("host")
            alive = bool(host.alive) if host is not None else False
            if desc.get("status") == "healthy" and not alive:
                self._mark_degraded(desc, "plugin process exited")
            item = {
                "plugin": desc.get("name"),
                "kind": desc.get("role"),
                "role": desc.get("role"),
                "instance": desc.get("instance"),
                "pid": desc.get("pid"),
                "alive": bool(host.alive) if host is not None else False,
                "status": desc.get("status"),
                "reason": desc.get("reason"),
                "failures": desc.get("failures", 0),
                "sent": desc.get("sent", 0),
                "acked": desc.get("acked", 0),
            }
            plugins.append(item)
            if desc.get("status") == "degraded":
                degraded.append(dict(item))
        return {"plugins": plugins, "degraded": degraded}


class Pipeline:
    def __init__(
        self,
        queue: QueuePort,
        runtime: PluginRuntime,
        state: StatePort,
        logger: LoggerPort,
    ) -> None:
        self.queue = queue
        self.runtime = runtime
        self.state = state
        self.logger = logger
        self.retry_counts: Dict[str, int] = {}

    def set_runtime(self, runtime: PluginRuntime) -> None:
        self.runtime = runtime

    def _maybe_fault_before_checkpoint(self, message_id: str) -> None:
        fi = self.runtime.config.get("fault_injection", {}) or {}
        checkpoint = self.state.load_checkpoint()
        next_count = int(checkpoint.get("completed_count", 0)) + 1

        absolute_raw = fi.get(
            "exit_before_checkpoint_after",
            fi.get("fault_before_checkpoint_after", fi.get("crash_before_checkpoint_after")),
        )
        if absolute_raw is None:
            absolute_raw = os.environ.get("TELEMETRY_FAULT_BEFORE_CHECKPOINT_AFTER")
        if absolute_raw is None:
            absolute_raw = os.environ.get("TELEMETRY_FAIL_BEFORE_CHECKPOINT_AFTER")
        generic = os.environ.get("TELEMETRY_FAULT_BEFORE_CHECKPOINT")
        if generic is not None and generic.strip().isdigit():
            absolute_raw = generic.strip()

        trigger_key = None
        if absolute_raw is not None:
            try:
                if int(absolute_raw) == next_count:
                    trigger_key = "before-count:%s" % int(absolute_raw)
            except Exception:
                pass

        by_id = fi.get("exit_before_checkpoint_on_message")
        if by_id is None:
            by_id = fi.get("fault_before_checkpoint_on_message")
        if by_id is None and generic is not None and not generic.strip().isdigit():
            by_id = generic.strip()
        if by_id is not None and str(by_id) == str(message_id):
            trigger_key = "before-id:%s" % str(message_id)

        if trigger_key and not self.state.fault_marker_exists(trigger_key):
            self.state.mark_fault_marker(trigger_key)
            self.logger.error("fault_injected_before_checkpoint", message_id=message_id, key=trigger_key)
            self.state.update(fault_injected={"where": "before_checkpoint", "message_id": str(message_id), "key": trigger_key})
            os._exit(70)

    def _maybe_fault_after_checkpoint(self, message_id: str) -> None:
        fi = self.runtime.config.get("fault_injection", {}) or {}
        checkpoint = self.state.load_checkpoint()
        current_count = int(checkpoint.get("completed_count", 0))
        absolute_raw = fi.get("exit_after_checkpoint_after")
        if absolute_raw is None:
            absolute_raw = os.environ.get("TELEMETRY_FAULT_AFTER_CHECKPOINT_AFTER")
        trigger_key = None
        if absolute_raw is not None:
            try:
                if int(absolute_raw) == current_count:
                    trigger_key = "after-count:%s" % int(absolute_raw)
            except Exception:
                pass
        by_id = fi.get("exit_after_checkpoint_on_message")
        if by_id is not None and str(by_id) == str(message_id):
            trigger_key = "after-id:%s" % str(message_id)
        if trigger_key and not self.state.fault_marker_exists(trigger_key):
            self.state.mark_fault_marker(trigger_key)
            self.logger.error("fault_injected_after_checkpoint", message_id=message_id, key=trigger_key)
            self.state.update(fault_injected={"where": "after_checkpoint", "message_id": str(message_id), "key": trigger_key})
            os._exit(71)

    def step(self) -> str:
        limit = self.queue.limit

        while self.queue.size() < limit and not self.runtime.source_exhausted:
            message = self.runtime.source_next()
            if message is None:
                break
            try:
                self.queue.enqueue(message)
            except Exception as exc:
                self.logger.error("queue_enqueue_failed", error=str(exc))
                break

        if self.queue.size() >= limit and not self.runtime.source_exhausted:
            self.state.record_backpressure(True, self.queue.size(), limit)
        else:
            self.state.record_backpressure(False, self.queue.size(), limit)

        message = self.queue.peek()
        if message is None:
            if self.runtime.source_exhausted:
                return "done"
            return "idle"

        msg_id = str(message["id"])
        try:
            result = self.runtime.process_message(message)
        except Exception as exc:
            self.logger.error("pipeline_process_error", message_id=msg_id, error=str(exc))
            result = {"status": "retry", "successes": [], "reason": str(exc)}

        status = result.get("status")
        if status in ("done", "drop"):
            successes = result.get("successes", [])
            self._maybe_fault_before_checkpoint(msg_id)
            self.state.write_checkpoint(msg_id, successes)
            self._maybe_fault_after_checkpoint(msg_id)
            self.queue.ack(msg_id)
            self.retry_counts.pop(msg_id, None)
            return "processed"

        attempts = int(self.retry_counts.get(msg_id, 0)) + 1
        self.retry_counts[msg_id] = attempts
        self.state.update(
            last_retry={
                "message_id": msg_id,
                "attempts": attempts,
                "reason": result.get("reason"),
                "at": time.time(),
            }
        )
        return "retry"

    def drained(self) -> bool:
        return self.runtime.source_exhausted and self.queue.size() == 0
