from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List

from ..domain.errors import PolicyError


class SqliteStateStore:
    def __init__(self, path: str) -> None:
        raw = str(path)
        if raw == ":memory:":
            self.path = raw
        else:
            p = Path(raw)
            if p.exists() and p.is_dir():
                p = p / "state.sqlite3"
            p.parent.mkdir(parents=True, exist_ok=True)
            self.path = str(p)
        try:
            self.conn = sqlite3.connect(self.path, timeout=10.0)
        except sqlite3.Error as exc:
            raise PolicyError("STORAGE_ERROR", f"failed to open sqlite state: {exc}")
        self._initialize()

    def _initialize(self) -> None:
        try:
            cur = self.conn.cursor()
            cur.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            cur.execute(
                "CREATE TABLE IF NOT EXISTS decisions (decision_id TEXT PRIMARY KEY, record TEXT NOT NULL)"
            )
            cur.execute(
                "CREATE TABLE IF NOT EXISTS audit (seq INTEGER PRIMARY KEY AUTOINCREMENT, decision_id TEXT NOT NULL UNIQUE, record TEXT NOT NULL)"
            )
            try:
                cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_decision_id ON audit(decision_id)")
            except sqlite3.IntegrityError:
                pass
            cur.execute("SELECT value FROM meta WHERE key = 'schema_version'")
            row = cur.fetchone()
            if row is None:
                cur.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', '1')")
                cur.execute("PRAGMA user_version = 1")
            else:
                try:
                    version = int(row[0])
                except (TypeError, ValueError):
                    version = 0
                if version < 1:
                    cur.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', '1')")
                    cur.execute("PRAGMA user_version = 1")
            self.conn.commit()
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise PolicyError("STORAGE_ERROR", f"failed to initialize sqlite state: {exc}")

    @staticmethod
    def _dump(record: Dict[str, Any]) -> str:
        try:
            return json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        except Exception as exc:
            raise PolicyError("VALIDATION_ERROR", f"record is not JSON serializable: {type(exc).__name__}")

    @staticmethod
    def _load_record(raw: str) -> Dict[str, Any]:
        try:
            value = json.loads(raw)
        except Exception as exc:
            raise PolicyError("STORAGE_ERROR", f"corrupt sqlite record: {type(exc).__name__}")
        if not isinstance(value, dict):
            raise PolicyError("STORAGE_ERROR", "sqlite record must be a JSON object")
        return value

    def record_decision(self, record: Dict[str, Any]) -> bool:
        if not isinstance(record, dict):
            raise PolicyError("VALIDATION_ERROR", "decision record must be an object")
        decision_id = record.get("decision_id")
        if not isinstance(decision_id, str) or not decision_id:
            raise PolicyError("VALIDATION_ERROR", "decision record requires decision_id")
        cur = self.conn.cursor()
        try:
            cur.execute("SELECT 1 FROM decisions WHERE decision_id = ?", (decision_id,))
            if cur.fetchone() is not None:
                return False
            cur.execute(
                "INSERT INTO decisions(decision_id, record) VALUES(?, ?)",
                (decision_id, self._dump(record)),
            )
            self.conn.commit()
            return True
        except sqlite3.IntegrityError:
            self.conn.rollback()
            return False
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise PolicyError("STORAGE_ERROR", f"failed to record decision: {exc}")

    def append_audit(self, record: Dict[str, Any]) -> bool:
        if not isinstance(record, dict):
            raise PolicyError("VALIDATION_ERROR", "audit record must be an object")
        decision_id = record.get("decision_id")
        if not isinstance(decision_id, str) or not decision_id:
            raise PolicyError("VALIDATION_ERROR", "audit record requires decision_id")
        cur = self.conn.cursor()
        try:
            cur.execute("SELECT 1 FROM audit WHERE decision_id = ?", (decision_id,))
            if cur.fetchone() is not None:
                return False
            cur.execute(
                "INSERT INTO audit(decision_id, record) VALUES(?, ?)",
                (decision_id, self._dump(record)),
            )
            self.conn.commit()
            return True
        except sqlite3.IntegrityError:
            self.conn.rollback()
            return False
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise PolicyError("STORAGE_ERROR", f"failed to append audit: {exc}")

    def list_decisions(self) -> List[Dict[str, Any]]:
        try:
            cur = self.conn.cursor()
            cur.execute("SELECT record FROM decisions ORDER BY rowid")
            rows = cur.fetchall()
        except sqlite3.Error as exc:
            raise PolicyError("STORAGE_ERROR", f"failed to list decisions: {exc}")
        return [self._load_record(row[0]) for row in rows]

    def list_audit(self) -> List[Dict[str, Any]]:
        try:
            cur = self.conn.cursor()
            cur.execute("SELECT record FROM audit ORDER BY seq")
            rows = cur.fetchall()
        except sqlite3.Error as exc:
            raise PolicyError("STORAGE_ERROR", f"failed to list audit: {exc}")
        return [self._load_record(row[0]) for row in rows]

    def migrate(self) -> Dict[str, Any]:
        self._initialize()
        return {
            "schema_version": 1,
            "decision_count": len(self.list_decisions()),
            "audit_count": len(self.list_audit()),
        }

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass
