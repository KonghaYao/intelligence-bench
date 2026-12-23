from __future__ import annotations

import copy
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List

from ..domain.errors import PolicyError


def _empty_state() -> Dict[str, Any]:
    return {"schema_version": 1, "decisions": {}, "audit": []}


def _normalize_state(raw: Any) -> Dict[str, Any]:
    if raw is None:
        return _empty_state()
    if isinstance(raw, list):
        raw = {"schema_version": 0, "decisions": {}, "audit": raw}
    if not isinstance(raw, dict):
        raise PolicyError("STORAGE_ERROR", "state snapshot must be an object or array")

    version = raw.get("schema_version", 0)
    try:
        version_number = int(version)
    except (TypeError, ValueError):
        raise PolicyError("STORAGE_ERROR", "state schema_version is invalid")
    if version_number > 1:
        raise PolicyError("STORAGE_ERROR", "unsupported newer state schema", {"schema_version": version_number})

    decisions_raw = raw.get("decisions", {})
    if isinstance(decisions_raw, list):
        decisions: Dict[str, Any] = {}
        for item in decisions_raw:
            if isinstance(item, dict) and isinstance(item.get("decision_id"), str):
                decisions[item["decision_id"]] = item
    elif isinstance(decisions_raw, dict):
        decisions = dict(decisions_raw)
        for key, item in list(decisions.items()):
            if isinstance(item, dict) and "decision_id" not in item:
                item = dict(item)
                item["decision_id"] = key
                decisions[key] = item
    else:
        raise PolicyError("STORAGE_ERROR", "state decisions must be an object or array")

    audit_raw = raw.get("audit", [])
    if isinstance(audit_raw, dict):
        audit = list(audit_raw.values())
    elif isinstance(audit_raw, list):
        audit = list(audit_raw)
    else:
        raise PolicyError("STORAGE_ERROR", "state audit must be an object or array")

    return {"schema_version": 1, "decisions": decisions, "audit": audit}


class FileStateStore:
    def __init__(self, path: str) -> None:
        raw = str(path)
        p = Path(raw)
        if (p.exists() and p.is_dir()) or raw.endswith(("/", os.sep)):
            p = p / "state.json"
        self.path = p

    def _load(self) -> Dict[str, Any]:
        if not self.path.exists():
            return _empty_state()
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except Exception as exc:
            raise PolicyError("STORAGE_ERROR", f"failed to read state file: {type(exc).__name__}")
        return _normalize_state(raw)

    def _save(self, state: Dict[str, Any]) -> None:
        parent = self.path.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".policy-state-", suffix=".tmp", dir=str(parent), text=True)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
                    handle.write("\n")
                os.replace(tmp_name, str(self.path))
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except PolicyError:
            raise
        except Exception as exc:
            raise PolicyError("STORAGE_ERROR", f"failed to write state file: {type(exc).__name__}")

    def record_decision(self, record: Dict[str, Any]) -> bool:
        if not isinstance(record, dict):
            raise PolicyError("VALIDATION_ERROR", "decision record must be an object")
        decision_id = record.get("decision_id")
        if not isinstance(decision_id, str) or not decision_id:
            raise PolicyError("VALIDATION_ERROR", "decision record requires decision_id")
        state = self._load()
        if decision_id in state["decisions"]:
            return False
        state["decisions"][decision_id] = copy.deepcopy(record)
        self._save(state)
        return True

    def append_audit(self, record: Dict[str, Any]) -> bool:
        if not isinstance(record, dict):
            raise PolicyError("VALIDATION_ERROR", "audit record must be an object")
        decision_id = record.get("decision_id")
        if not isinstance(decision_id, str) or not decision_id:
            raise PolicyError("VALIDATION_ERROR", "audit record requires decision_id")
        state = self._load()
        existing = {item.get("decision_id") for item in state["audit"] if isinstance(item, dict)}
        if decision_id in existing:
            return False
        state["audit"].append(copy.deepcopy(record))
        self._save(state)
        return True

    def list_decisions(self) -> List[Dict[str, Any]]:
        state = self._load()
        return [copy.deepcopy(item) for item in state["decisions"].values()]

    def list_audit(self) -> List[Dict[str, Any]]:
        state = self._load()
        return [copy.deepcopy(item) for item in state["audit"]]

    def migrate(self) -> Dict[str, Any]:
        state = self._load()
        self._save(state)
        return {
            "schema_version": 1,
            "decision_count": len(state["decisions"]),
            "audit_count": len(state["audit"]),
        }
