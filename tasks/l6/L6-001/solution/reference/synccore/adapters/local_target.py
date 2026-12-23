import json
from pathlib import Path

from synccore.contracts.errors import PluginError
from synccore.contracts.fsutil import atomic_write_text, locked_file
from synccore.contracts.models import Record


class LocalJsonlTarget:
    """Local JSON Lines target with idempotent atomic writes."""

    def __init__(self, options):
        path = options.get("path")
        if not path:
            raise PluginError("local_target requires options.path")
        self.path = Path(str(path))

    def write(self, task_id: str, record: Record) -> bool:
        key = str(record.key)
        task_key = str(task_id)
        lock_path = Path(str(self.path) + ".lock")
        with locked_file(lock_path):
            text = ""
            if self.path.exists():
                text = self.path.read_text(encoding="utf-8")

            existing = set()
            for line in text.splitlines():
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except Exception as exc:
                    raise PluginError(
                        "invalid JSON line in target %s: %s" % (self.path, exc)
                    )
                if isinstance(item, dict):
                    existing.add(
                        (str(item.get("task_id")), str(item.get("id")))
                    )

            if (task_key, key) in existing:
                return False

            output = {
                "task_id": task_key,
                "id": key,
                "value": record.value,
            }
            line = json.dumps(
                output,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ) + "\n"
            if text and not text.endswith("\n"):
                text += "\n"
            atomic_write_text(self.path, text + line)
            return True
