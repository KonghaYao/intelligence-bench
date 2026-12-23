from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, List, Optional, Sequence, Set

from buildplane.domain.core import (
    Completion,
    Lease,
    LeaseConflict,
    ObjectMeta,
    ObjectNotFound,
    Task,
    TaskStatus,
)


class SQLiteDatabase:
    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30.0, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=30000")
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass
        self._tx_depth = 0

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        if self._tx_depth == 0:
            self.conn.execute("BEGIN IMMEDIATE")
        self._tx_depth += 1
        try:
            yield self.conn
        except Exception:
            self._tx_depth -= 1
            if self._tx_depth == 0:
                try:
                    self.conn.execute("ROLLBACK")
                except sqlite3.DatabaseError:
                    pass
            raise
        else:
            self._tx_depth -= 1
            if self._tx_depth == 0:
                self.conn.execute("COMMIT")

    def close(self) -> None:
        self.conn.close()


def _task_from_row(row: sqlite3.Row) -> Task:
    return Task(
        id=row["id"],
        command=row["command"],
        payload=row["payload"],
        status=TaskStatus(row["status"]),
        epoch=int(row["epoch"]),
        lease_owner=row["lease_owner"],
        lease_expires_at=row["lease_expires_at"],
        result_hash=row["result_hash"],
        error=row["error"],
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


def _lease_from_row(row: sqlite3.Row) -> Lease:
    return Lease(
        task_id=row["task_id"],
        epoch=int(row["epoch"]),
        owner=row["owner"],
        leased_at=float(row["leased_at"]),
        expires_at=float(row["expires_at"]),
        active=bool(row["active"]),
        released_at=row["released_at"],
    )


class SQLiteTaskStore:
    def __init__(self, db: SQLiteDatabase) -> None:
        self.db = db

    def transaction(self):
        return self.db.transaction()

    def get_task(self, task_id: str) -> Optional[Task]:
        row = self.db.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return _task_from_row(row) if row else None

    def list_tasks(self) -> List[Task]:
        rows = self.db.conn.execute("SELECT * FROM tasks ORDER BY created_at ASC, id ASC").fetchall()
        return [_task_from_row(row) for row in rows]

    def list_expired(self, now: float) -> List[Task]:
        rows = self.db.conn.execute(
            """
            SELECT t.* FROM tasks t
            WHERE t.status IN ('leased', 'running')
              AND (
                (t.lease_expires_at IS NOT NULL AND t.lease_expires_at <= ?)
                OR EXISTS (
                    SELECT 1 FROM leases l
                    WHERE l.task_id = t.id AND l.active = 1 AND l.expires_at <= ?
                )
              )
            ORDER BY t.created_at ASC, t.id ASC
            """,
            (now, now),
        ).fetchall()
        return [_task_from_row(row) for row in rows]

    def insert_task(self, task: Task, refs: Sequence[str]) -> None:
        self.db.conn.execute(
            """
            INSERT INTO tasks (
                id, command, payload, status, epoch, lease_owner, lease_expires_at,
                result_hash, error, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task.id,
                task.command,
                task.payload,
                task.status.value,
                task.epoch,
                task.lease_owner,
                task.lease_expires_at,
                task.result_hash,
                task.error,
                task.created_at,
                task.updated_at,
            ),
        )
        for object_hash in refs:
            self.db.conn.execute(
                "INSERT OR IGNORE INTO task_object_refs (task_id, object_hash) VALUES (?, ?)",
                (task.id, object_hash),
            )

    def update_task(self, task: Task) -> None:
        self.db.conn.execute(
            """
            UPDATE tasks SET
                command=?, payload=?, status=?, epoch=?, lease_owner=?, lease_expires_at=?,
                result_hash=?, error=?, created_at=?, updated_at=?
            WHERE id=?
            """,
            (
                task.command,
                task.payload,
                task.status.value,
                task.epoch,
                task.lease_owner,
                task.lease_expires_at,
                task.result_hash,
                task.error,
                task.created_at,
                task.updated_at,
                task.id,
            ),
        )

    def add_lease(self, task_id: str, epoch: int, owner: str, leased_at: float, expires_at: float) -> None:
        try:
            self.db.conn.execute(
                """
                INSERT INTO leases (task_id, epoch, owner, leased_at, expires_at, active, released_at)
                VALUES (?, ?, ?, ?, ?, 1, NULL)
                """,
                (task_id, epoch, owner, leased_at, expires_at),
            )
        except sqlite3.IntegrityError as exc:
            raise LeaseConflict(str(exc)) from exc

    def close_active_lease(self, task_id: str, released_at: float) -> None:
        self.db.conn.execute(
            "UPDATE leases SET active=0, released_at=? WHERE task_id=? AND active=1",
            (released_at, task_id),
        )

    def update_lease_expiry(self, task_id: str, epoch: int, expires_at: float) -> None:
        self.db.conn.execute(
            "UPDATE leases SET expires_at=? WHERE task_id=? AND epoch=? AND active=1",
            (expires_at, task_id, epoch),
        )

    def get_active_lease(self, task_id: str) -> Optional[Lease]:
        row = self.db.conn.execute(
            "SELECT * FROM leases WHERE task_id=? AND active=1",
            (task_id,),
        ).fetchone()
        return _lease_from_row(row) if row else None

    def list_active_leases(self) -> List[Lease]:
        rows = self.db.conn.execute("SELECT * FROM leases WHERE active=1 ORDER BY task_id").fetchall()
        return [_lease_from_row(row) for row in rows]

    def add_result(self, task_id: str, epoch: int, result_hash: str, confirmed_at: float) -> bool:
        cursor = self.db.conn.execute(
            """
            INSERT OR IGNORE INTO completions (task_id, epoch, result_hash, confirmed_at)
            VALUES (?, ?, ?, ?)
            """,
            (task_id, epoch, result_hash, confirmed_at),
        )
        return cursor.rowcount > 0

    def count_results(self, task_id: str) -> int:
        row = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM completions WHERE task_id=?", (task_id,)
        ).fetchone()
        return int(row["c"])

    def list_results(self, task_id: str) -> List[Completion]:
        rows = self.db.conn.execute(
            "SELECT task_id, epoch, result_hash, confirmed_at FROM completions WHERE task_id=? ORDER BY id",
            (task_id,),
        ).fetchall()
        return [
            Completion(
                task_id=row["task_id"],
                epoch=int(row["epoch"]),
                result_hash=row["result_hash"],
                confirmed_at=float(row["confirmed_at"]),
            )
            for row in rows
        ]

    def add_staged(self, task_id: str, epoch: int, object_hash: str, created_at: float) -> None:
        self.db.conn.execute(
            """
            INSERT OR IGNORE INTO staged_objects (task_id, epoch, object_hash, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (task_id, epoch, object_hash, created_at),
        )

    def clear_staged(self, task_id: str, epoch: Optional[int] = None) -> None:
        if epoch is None:
            self.db.conn.execute("DELETE FROM staged_objects WHERE task_id=?", (task_id,))
        else:
            self.db.conn.execute(
                "DELETE FROM staged_objects WHERE task_id=? AND epoch=?",
                (task_id, epoch),
            )


class SQLiteObjectStore:
    def __init__(self, db: SQLiteDatabase, objects_dir: str) -> None:
        self.db = db
        self.root = Path(objects_dir)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, object_hash: str) -> Path:
        return self.root / object_hash[:2] / object_hash

    def put(self, data: bytes, now: float) -> str:
        payload = bytes(data)
        object_hash = hashlib.sha256(payload).hexdigest()
        target = self._path(object_hash)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(target.parent))
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, target)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        with self.db.transaction():
            row = self.db.conn.execute("SELECT hash FROM objects WHERE hash=?", (object_hash,)).fetchone()
            if row is None:
                self.db.conn.execute(
                    "INSERT INTO objects (hash, size, created_at, last_accessed_at) VALUES (?, ?, ?, ?)",
                    (object_hash, len(payload), now, now),
                )
            else:
                self.db.conn.execute(
                    "UPDATE objects SET size=?, last_accessed_at=? WHERE hash=?",
                    (len(payload), now, object_hash),
                )
        return object_hash

    def exists(self, object_hash: str) -> bool:
        row = self.db.conn.execute("SELECT 1 FROM objects WHERE hash=?", (object_hash,)).fetchone()
        return bool(row) and self._path(object_hash).is_file()

    def get(self, object_hash: str, now: Optional[float] = None) -> bytes:
        row = self.db.conn.execute("SELECT 1 FROM objects WHERE hash=?", (object_hash,)).fetchone()
        path = self._path(object_hash)
        if not row or not path.is_file():
            raise ObjectNotFound(object_hash)
        data = path.read_bytes()
        if now is not None:
            with self.db.transaction():
                self.db.conn.execute(
                    "UPDATE objects SET last_accessed_at=? WHERE hash=?", (now, object_hash)
                )
        return data

    def stat(self, object_hash: str) -> Optional[ObjectMeta]:
        row = self.db.conn.execute("SELECT * FROM objects WHERE hash=?", (object_hash,)).fetchone()
        if not row:
            return None
        return ObjectMeta(
            hash=row["hash"],
            size=int(row["size"]),
            created_at=float(row["created_at"]),
            last_accessed_at=row["last_accessed_at"],
        )

    def list_objects(self) -> List[ObjectMeta]:
        rows = self.db.conn.execute(
            "SELECT hash, size, created_at, last_accessed_at FROM objects ORDER BY hash"
        ).fetchall()
        return [
            ObjectMeta(
                hash=row["hash"],
                size=int(row["size"]),
                created_at=float(row["created_at"]),
                last_accessed_at=row["last_accessed_at"],
            )
            for row in rows
        ]

    def delete(self, object_hash: str) -> bool:
        path = self._path(object_hash)
        existed = path.exists()
        if existed:
            path.unlink()
        with self.db.transaction():
            cursor = self.db.conn.execute("DELETE FROM objects WHERE hash=?", (object_hash,))
            self.db.conn.execute(
                "DELETE FROM task_object_refs WHERE object_hash=?", (object_hash,)
            )
            self.db.conn.execute(
                "DELETE FROM staged_objects WHERE object_hash=?", (object_hash,)
            )
            metadata_existed = cursor.rowcount > 0
        return existed or metadata_existed

    def total_size(self) -> int:
        row = self.db.conn.execute("SELECT COALESCE(SUM(size), 0) AS total FROM objects").fetchone()
        return int(row["total"])

    def sweep_orphan_files(self) -> int:
        removed = 0
        if not self.root.exists():
            return 0
        for shard in list(self.root.iterdir()):
            if not shard.is_dir():
                continue
            for item in list(shard.iterdir()):
                name = item.name
                if name.startswith(".tmp-"):
                    try:
                        item.unlink()
                        removed += 1
                    except OSError:
                        pass
                    continue
                if len(name) != 64:
                    continue
                row = self.db.conn.execute(
                    "SELECT 1 FROM objects WHERE hash=?", (name,)
                ).fetchone()
                if row is None:
                    try:
                        item.unlink()
                        removed += 1
                    except OSError:
                        pass
        return removed


class SQLiteQueueReferenceQuery:
    def __init__(self, db: SQLiteDatabase) -> None:
        self.db = db

    def protected_hashes(self, now: float) -> Set[str]:
        hashes: Set[str] = set()
        queries = [
            ("SELECT object_hash FROM task_object_refs", ()),
            ("SELECT result_hash FROM tasks WHERE result_hash IS NOT NULL", ()),
            (
                """
                SELECT s.object_hash FROM staged_objects s
                JOIN leases l ON l.task_id = s.task_id AND l.epoch = s.epoch
                JOIN tasks t ON t.id = s.task_id
                WHERE l.active = 1 AND l.expires_at > ?
                  AND t.status IN ('leased', 'running')
                """,
                (now,),
            ),
            (
                """
                SELECT r.object_hash FROM queue_items q
                JOIN task_object_refs r ON r.task_id = q.task_id
                """,
                (),
            ),
        ]
        for sql, params in queries:
            for row in self.db.conn.execute(sql, params).fetchall():
                hashes.add(row[0])
        return hashes
