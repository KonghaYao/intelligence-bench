"""File-backed bounded durable queue."""

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


class QueueFull(Exception):
    pass


def _atomic_json(path: Path, data: Any) -> None:
    fd, temp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            try:
                os.unlink(temp_name)
            except OSError:
                pass


class FileQueue:
    def __init__(self, base_dir: str, max_messages: int) -> None:
        self.base_dir = Path(base_dir)
        self.messages_dir = self.base_dir / "messages"
        self.acked_path = self.base_dir / "acknowledged.jsonl"
        self.messages_dir.mkdir(parents=True, exist_ok=True)
        self._limit = int(max_messages)
        if self._limit <= 0:
            raise ValueError("queue limit must be positive")
        self._acked: set = set()
        self._pending: Dict[int, Dict[str, Any]] = {}
        self._id_to_seq: Dict[str, int] = {}
        self._next_seq = 1
        self._load()

    def _load(self) -> None:
        if self.acked_path.exists():
            with self.acked_path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        item_id = obj.get("id") if isinstance(obj, dict) else str(obj)
                        if item_id is not None:
                            self._acked.add(str(item_id))
                    except Exception:
                        continue
        max_seq = 0
        for path in sorted(self.messages_dir.glob("*.json")):
            try:
                with path.open("r", encoding="utf-8") as handle:
                    envelope = json.load(handle)
                seq = int(envelope.get("seq", int(path.stem)))
                item_id = str(envelope["id"])
            except Exception:
                continue
            max_seq = max(max_seq, seq)
            self._pending[seq] = envelope
            self._id_to_seq[item_id] = seq
        self._next_seq = max_seq + 1

    @property
    def limit(self) -> int:
        return self._limit

    def set_limit(self, value: int) -> None:
        value = int(value)
        if value <= 0:
            raise ValueError("queue limit must be positive")
        self._limit = value

    def size(self) -> int:
        return len(self._pending)

    def pending_ids(self) -> List[str]:
        return [str(item["id"]) for _, item in sorted(self._pending.items())]

    def enqueue(self, message: Dict[str, Any]) -> bool:
        item_id = str(message.get("id"))
        if not item_id or item_id == "None":
            raise ValueError("message id is required")
        if item_id in self._acked or item_id in self._id_to_seq:
            return False
        if len(self._pending) >= self._limit:
            raise QueueFull("queue limit reached")
        seq = self._next_seq
        self._next_seq += 1
        envelope = {
            "schema": 1,
            "seq": seq,
            "id": item_id,
            "payload": message.get("payload"),
            "enqueued_at": time.time(),
        }
        path = self.messages_dir / ("%012d.json" % seq)
        _atomic_json(path, envelope)
        self._pending[seq] = envelope
        self._id_to_seq[item_id] = seq
        return True

    def peek(self) -> Optional[Dict[str, Any]]:
        if not self._pending:
            return None
        seq = min(self._pending.keys())
        envelope = self._pending[seq]
        return {
            "schema": envelope.get("schema", 1),
            "seq": seq,
            "id": str(envelope["id"]),
            "payload": envelope.get("payload"),
        }

    def ack(self, message_id: str) -> bool:
        item_id = str(message_id)
        seq = self._id_to_seq.get(item_id)
        if seq is None:
            return False
        path = self.messages_dir / ("%012d.json" % seq)
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass
        self._pending.pop(seq, None)
        self._id_to_seq.pop(item_id, None)
        if item_id not in self._acked:
            with self.acked_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"id": item_id, "acked_at": time.time()}, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            self._acked.add(item_id)
        return True
