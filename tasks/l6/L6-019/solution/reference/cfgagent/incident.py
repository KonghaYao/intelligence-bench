import hashlib
import json
import os
from pathlib import Path


def record_incident(state_dir, version, stage, reason, rollback_target, before_digest, after_digest, dedupe_id=None):
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "incidents.jsonl"
    key_obj = {
        "version": version,
        "stage": stage,
        "reason": reason,
        "rollback_target": rollback_target,
        "before_digest": before_digest,
        "after_digest": after_digest,
    }
    if dedupe_id is not None:
        key_obj["dedupe_id"] = dedupe_id
    event_id = hashlib.sha256(json.dumps(key_obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

    seen = set()
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                eid = obj.get("id") or obj.get("event_id")
                if eid:
                    seen.add(eid)
    if event_id in seen:
        return event_id

    record = {
        "id": event_id,
        "event_id": event_id,
        "version": version,
        "stage": stage,
        "reason": reason,
        "rollback_target": rollback_target,
        "before_digest": before_digest,
        "after_digest": after_digest,
    }
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    return event_id
