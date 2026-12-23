import json
import os
import sys
import time


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


class Exporter:
    def __init__(self, config):
        self.config = config
        self.path = config.get("path")
        self.fail_first_n = int(config.get("fail_first_n", config.get("temporary_failures", 0)) or 0)
        self.attempts = 0
        self.existing = set()
        self.fail_ids = set(str(item) for item in (config.get("fail_on_message_ids") or []))
        self.crash_ids = set(str(item) for item in (config.get("crash_on_message_ids") or []))
        # Only recover prior ids from a regular file. Opening a FIFO or a
        # character device (for example /dev/full) can block or never reach
        # EOF during exporter startup.
        if self.path and os.path.isfile(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as handle:
                    for line in handle:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                            item_id = obj.get("id") or obj.get("message_id")
                            if item_id is not None:
                                self.existing.add(str(item_id))
                        except Exception:
                            continue
            except OSError:
                pass

    def export(self, message):
        item_id = str(message.get("id"))
        self.attempts += 1
        if self.attempts <= self.fail_first_n or item_id in self.fail_ids:
            return {"type": "error", "retryable": True, "error": "temporary write failure"}
        if self.config.get("crash_on_each_message") or item_id in self.crash_ids:
            os._exit(24)
        if self.config.get("sleep_on_each_message"):
            time.sleep(float(self.config.get("sleep_seconds", 5.0)))
        if item_id in self.existing:
            return {"type": "ack", "id": item_id, "duplicate": True}
        payload = message.get("payload")
        if isinstance(payload, dict):
            record = dict(payload)
        else:
            record = {"payload": payload}
        record["id"] = item_id
        if not self.path:
            return {"type": "error", "retryable": False, "error": "output path missing"}
        parent = os.path.dirname(os.path.abspath(self.path))
        try:
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    # FIFOs and similar special files do not support fsync.
                    pass
        except OSError as exc:
            return {"type": "error", "retryable": True, "error": "output write failed: %s" % exc}
        self.existing.add(item_id)
        return {"type": "ack", "id": item_id}


def main():
    exporter = None
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except Exception:
            continue
        msg_type = message.get("type")
        if msg_type == "init":
            config = message.get("config") or {}
            if not config.get("path"):
                send({"type": "error", "fatal": True, "error": "path is required"})
                break
            exporter = Exporter(config)
            send({"type": "ready"})
        elif msg_type == "export":
            if exporter is None:
                send({"type": "error", "retryable": False, "error": "not initialized"})
            else:
                response = exporter.export(message.get("message") or {})
                if response.get("type") == "error" and response.get("retryable"):
                    send(response)
                else:
                    send(response)
        elif msg_type == "shutdown":
            break
        elif msg_type == "ping":
            send({"type": "pong"})


if __name__ == "__main__":
    main()
