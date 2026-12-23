"""Transport implementations for notifyrelay."""

from __future__ import annotations

import importlib
import json
import logging
from pathlib import Path

logger = logging.getLogger("notifyrelay")


class TransportError(RuntimeError):
    pass


class FileTransport:
    """Append delivered events as JSON lines to a local outbox file."""

    def __init__(self, config: dict):
        self.config = config
        self.outbox_path = config.get("outbox_path") or config.get("outbox_file") or "var/outbox.jsonl"
        self.endpoint = config.get("endpoint", "local-file")
        self.token = config.get("token", "")

    def send(self, event: dict) -> None:
        logger.debug(
            "sending event %s to %s Authorization: Bearer %s",
            event.get("event_id"),
            self.endpoint,
            self.token,
        )
        try:
            path = Path(self.outbox_path)
            if path.parent and str(path.parent) != ".":
                path.parent.mkdir(parents=True, exist_ok=True)
            record = {
                "event_id": event.get("event_id"),
                "type": event.get("type"),
                "recipient": event.get("recipient"),
                "payload": event.get("payload", {}),
            }
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
                fh.flush()
        except Exception as exc:
            raise TransportError(
                f"delivery failed endpoint={self.endpoint} token={self.token}: {exc}"
            ) from exc


class PluginTransport:
    """Load a transport plugin from '<module>:<Class>' specified in config.plugin."""

    def __init__(self, config: dict):
        self.config = config
        self.endpoint = config.get("endpoint", "plugin")
        self.token = config.get("token", "")
        spec = str(config.get("plugin", "")).strip()
        if not spec:
            raise TransportError(
                f"plugin transport requires transport.plugin; endpoint={self.endpoint} token={self.token}"
            )
        try:
            module_name, class_name = spec.split(":", 1)
            module = importlib.import_module(module_name)
            cls = getattr(module, class_name)
            self._impl = cls(config)
        except Exception as exc:
            raise TransportError(
                f"unable to load transport plugin {spec!r} endpoint={self.endpoint} "
                f"token={self.token}: {type(exc).__name__}: {exc}"
            ) from exc

    def send(self, event: dict) -> None:
        try:
            self._impl.send(event)
        except Exception as exc:
            raise TransportError(
                f"transport plugin failure endpoint={self.endpoint} token={self.token}: {exc}"
            ) from exc


def load_transport(config: dict):
    kind = str(config.get("kind", "file")).lower()
    plugin = str(config.get("plugin", "")).strip()
    if plugin or kind == "plugin":
        return PluginTransport(config)
    if kind == "file":
        return FileTransport(config)
    raise TransportError(f"unknown transport kind: {kind}")
