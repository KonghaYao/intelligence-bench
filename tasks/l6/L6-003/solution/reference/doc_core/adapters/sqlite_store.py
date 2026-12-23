import json
import sqlite3
from pathlib import Path

from doc_core.adapters.json_store import StorageError


class SQLiteStorage:
    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS documents ("
            "doc_id TEXT PRIMARY KEY, "
            "format_version INTEGER NOT NULL, "
            "log_blob BLOB NOT NULL, "
            "snapshot_json TEXT"
            ")"
        )
        self.conn.commit()

    def create_document(self, doc_id, format_version=2):
        cursor = self.conn.execute(
            "INSERT OR IGNORE INTO documents(doc_id, format_version, log_blob, snapshot_json) VALUES (?, ?, ?, NULL)",
            (str(doc_id), int(format_version), sqlite3.Binary(b"")),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def document_exists(self, doc_id):
        row = self.conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (str(doc_id),)).fetchone()
        return row is not None

    def _require(self, doc_id):
        row = self.conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (str(doc_id),)).fetchone()
        if row is None:
            raise StorageError("document not found: %s" % doc_id)

    def get_format_version(self, doc_id):
        row = self.conn.execute("SELECT format_version FROM documents WHERE doc_id = ?", (str(doc_id),)).fetchone()
        if row is None:
            raise StorageError("document not found: %s" % doc_id)
        return int(row[0])

    def set_format_version(self, doc_id, version):
        self._require(doc_id)
        self.conn.execute("UPDATE documents SET format_version = ? WHERE doc_id = ?", (int(version), str(doc_id)))
        self.conn.commit()

    def read_log_bytes(self, doc_id):
        row = self.conn.execute("SELECT log_blob FROM documents WHERE doc_id = ?", (str(doc_id),)).fetchone()
        if row is None:
            raise StorageError("document not found: %s" % doc_id)
        value = row[0]
        if value is None:
            return b""
        return bytes(value)

    def append_log_bytes(self, doc_id, data):
        current = self.read_log_bytes(doc_id)
        self.conn.execute(
            "UPDATE documents SET log_blob = ? WHERE doc_id = ?",
            (sqlite3.Binary(current + bytes(data)), str(doc_id)),
        )
        self.conn.commit()

    def replace_log_bytes(self, doc_id, data):
        self._require(doc_id)
        self.conn.execute(
            "UPDATE documents SET log_blob = ? WHERE doc_id = ?",
            (sqlite3.Binary(bytes(data)), str(doc_id)),
        )
        self.conn.commit()

    def read_snapshot(self, doc_id):
        row = self.conn.execute("SELECT snapshot_json FROM documents WHERE doc_id = ?", (str(doc_id),)).fetchone()
        if row is None:
            raise StorageError("document not found: %s" % doc_id)
        if row[0] is None:
            return None
        return json.loads(row[0])

    def write_snapshot(self, doc_id, snapshot):
        self._require(doc_id)
        text = json.dumps(snapshot, sort_keys=True, ensure_ascii=False)
        self.conn.execute(
            "UPDATE documents SET snapshot_json = ? WHERE doc_id = ?",
            (text, str(doc_id)),
        )
        self.conn.commit()

    def list_documents(self):
        rows = self.conn.execute("SELECT doc_id FROM documents ORDER BY doc_id").fetchall()
        return [row[0] for row in rows]
