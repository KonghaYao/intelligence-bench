import json
from pathlib import Path

from synccore.contracts.errors import PluginError
from synccore.contracts.models import Record


class LocalFileSourcePlugin:
    """Read records from a local JSON array or JSON Lines file."""

    def __init__(self, options):
        path = options.get("path")
        if not path:
            raise PluginError("local_file source requires options.path")
        self.options = dict(options)
        self.path = Path(str(path))

    def read(self):
        if not self.path.exists():
            raise PluginError("source file not found: %s" % self.path)
        text = self.path.read_text(encoding="utf-8")
        fmt = str(self.options.get("format") or "").lower()
        if not fmt:
            lowered = str(self.path).lower()
            fmt = "jsonl" if lowered.endswith((".jsonl", ".ndjson")) else "json"

        if fmt in ("jsonl", "ndjson", "json-lines"):
            raw_records = []
            for number, line in enumerate(text.splitlines(), 1):
                if not line.strip():
                    continue
                try:
                    raw_records.append(json.loads(line))
                except Exception as exc:
                    raise PluginError(
                        "invalid JSONL in source at line %d: %s" % (number, exc)
                    )
        elif fmt == "json":
            try:
                decoded = json.loads(text)
            except Exception as exc:
                raise PluginError("invalid JSON source: %s" % exc)
            if isinstance(decoded, dict) and isinstance(decoded.get("records"), list):
                raw_records = decoded["records"]
            elif isinstance(decoded, list):
                raw_records = decoded
            else:
                raise PluginError(
                    "JSON source must be an array or an object with records[]"
                )
        else:
            raise PluginError("unsupported source format: %s" % fmt)

        id_field = self.options.get("id_field") or "id"
        value_field = self.options.get("value_field") or "value"

        for index, item in enumerate(raw_records):
            if isinstance(item, dict):
                if id_field in item:
                    key = str(item[id_field])
                elif "id" in item:
                    key = str(item["id"])
                elif "key" in item:
                    key = str(item["key"])
                else:
                    key = str(index + 1)
                if value_field in item:
                    value = item[value_field]
                else:
                    value = item
            else:
                key = str(index + 1)
                value = item
            yield Record(key=key, value=value, raw=item)
