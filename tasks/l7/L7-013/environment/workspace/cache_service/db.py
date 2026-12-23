"""SQLite helpers for cache_service."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS prices (
    tenant_id TEXT NOT NULL,
    sku TEXT NOT NULL,
    price INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, sku)
)
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    return conn


def create_database(db_path: str | Path, rows: list[tuple[str, str, int]]) -> Path:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = connect(path)
    try:
        conn.execute(SCHEMA)
        conn.executemany(
            "INSERT INTO prices(tenant_id, sku, price) VALUES (?, ?, ?)", rows
        )
        conn.commit()
    finally:
        conn.close()
    return path


def create_database_from_seed(db_path: str | Path, seed_path: str | Path) -> Path:
    data = json.loads(Path(seed_path).read_text(encoding="utf-8"))
    rows = []
    for item in data["prices"]:
        rows.append((item["tenant_id"], item["sku"], int(item["price"])))
    return create_database(db_path, rows)


def set_price(db_path: str | Path, tenant_id: str, sku: str, price: int) -> None:
    conn = connect(db_path)
    try:
        conn.execute(
            "INSERT INTO prices(tenant_id, sku, price) VALUES (?, ?, ?) "
            "ON CONFLICT(tenant_id, sku) DO UPDATE SET price = excluded.price",
            (tenant_id, sku, int(price)),
        )
        conn.commit()
    finally:
        conn.close()
