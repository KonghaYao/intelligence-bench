"""Transport implementations for notifyrelay with idempotency keys and redaction."""

from __future__ import annotations

import importlib
import inspect
import json
from pathlib import Path

from .redact import collect_secrets, redact_text


class TransportError(RuntimeError):
    pass


class FileTransport:
    """Append delivered events as JSON lines to a local outbox file."""

    def __init__(self, config: dict):
        self.config = config
        self.outbox_path = config.get("outbox_path") or config.get("outbox_file") or "var/outbox.jsonl"
        self.endpoint = config.get("endpoint", "local-file")
        self.secrets = collect_secrets(config)

    def send(self, event: dict, idempotency_key: str | None = None) -> None:
        event_id = event.get("event_id")
        try:
            path = Path(self.outbox_path)
            if path.parent and str(path.parent) != ".":
                path.parent.mkdir(parents=True, exist_ok=True)
            record = {
                "event_id": event_id,
                "type": event.get("type"),
                "recipient": event.get("recipient"),
                "payload": event.get("payload", {}),
                "idempotency_key": idempotency_key,
            }
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
                fh.flush()
        except Exception as exc:
            message = redact_text(f"{type(exc).__name__}: {exc}", self.secrets)
            raise TransportError(
                f"file transport write failed endpoint={self.endpoint} event={event_id}: {message}"
            ) from exc


class PluginTransport:
    """Load a transport plugin from '<module>:<Class>' specified in config.plugin."""

    def __init__(self, config: dict):
        self.config = config
        self.endpoint = config.get("endpoint", "plugin")
        self.secrets = collect_secrets(config)
        spec = str(config.get("plugin", "")).strip()
        if not spec:
            raise TransportError("plugin transport requires transport.plugin")
        try:
            module_name, class_name = spec.split(":", 1)
            module = importlib.import_module(module_name)
            cls = getattr(module, class_name)
            self._impl = cls(config)
        except Exception as exc:
            message = redact_text(f"{type(exc).__name__}: {exc}", self.secrets)
            raise TransportError(
                f"unable to load transport plugin {spec!r} endpoint={self.endpoint}: {message}"
            ) from exc

    def _call_impl(self, event: dict, idempotency_key: str | None) -> None:
        send = self._impl.send
        try:
            sig = inspect.signature(send)
        except (TypeError, ValueError):
            sig = None
        accepts_key = False
        if sig is not None:
            params = sig.parameters
            accepts_key = "idempotency_key" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        if accepts_key:
            send(event, idempotency_key=idempotency_key)
        else:
            send(event)

    def send(self, event: dict, idempotency_key: str | None = None) -> None:
        event_id = event.get("event_id")
        try:
            self._call_impl(event, idempotency_key)
        except Exception as exc:
            message = redact_text(f"{type(exc).__name__}: {exc}", self.secrets)
            raise TransportError(
                f"transport plugin failure endpoint={self.endpoint} event={event_id}: {message}"
            ) from exc


def load_transport(config: dict):
    kind = str(config.get("kind", "file")).lower()
    plugin = str(config.get("plugin", "")).strip()
    if plugin or kind == "plugin":
        return PluginTransport(config)
    if kind == "file":
        return FileTransport(config)
    raise TransportError(f"unknown transport kind: {kind}")
