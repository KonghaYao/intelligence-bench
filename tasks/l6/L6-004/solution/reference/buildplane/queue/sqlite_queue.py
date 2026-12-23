from __future__ import annotations

from typing import List, Optional

from buildplane.store.sqlite import SQLiteDatabase


class SQLiteQueue:
    def __init__(self, db: SQLiteDatabase) -> None:
        self.db = db

    def enqueue(self, task_id: str, now: float, available_at: Optional[float] = None) -> None:
        available = now if available_at is None else available_at
        self.db.conn.execute(
            """
            INSERT OR IGNORE INTO queue_items (task_id, enqueued_at, available_at)
            VALUES (?, ?, ?)
            """,
            (task_id, now, available),
        )

    def remove(self, task_id: str) -> None:
        self.db.conn.execute("DELETE FROM queue_items WHERE task_id=?", (task_id,))

    def contains(self, task_id: str) -> bool:
        row = self.db.conn.execute(
            "SELECT 1 FROM queue_items WHERE task_id=?", (task_id,)
        ).fetchone()
        return bool(row)

    def list_pending(self, now: float) -> List[str]:
        rows = self.db.conn.execute(
            """
            SELECT task_id FROM queue_items
            WHERE available_at <= ?
            ORDER BY enqueued_at ASC, rowid ASC
            """,
            (now,),
        ).fetchall()
        return [row[0] for row in rows]

    def list_all(self) -> List[str]:
        rows = self.db.conn.execute(
            "SELECT task_id FROM queue_items ORDER BY enqueued_at ASC, rowid ASC"
        ).fetchall()
        return [row[0] for row in rows]
