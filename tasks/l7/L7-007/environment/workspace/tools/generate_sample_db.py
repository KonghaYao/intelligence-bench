#!/usr/bin/env python3
"""Deterministic SQLite sample generator for exportguard."""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE customers (
    customer_id TEXT PRIMARY KEY,
    full_name TEXT NOT NULL,
    email TEXT NOT NULL,
    phone TEXT NOT NULL,
    address TEXT NOT NULL,
    profile_json TEXT NOT NULL,
    tier TEXT NOT NULL,
    created_at TEXT NOT NULL,
    notes TEXT NOT NULL
);
"""

BODY_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789      "


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate deterministic exportguard SQLite data")
    parser.add_argument("--out", required=True, help="output SQLite path")
    parser.add_argument("--rows", type=int, default=25)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--payload-chars", type=int, default=300)
    args = parser.parse_args()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    rng = random.Random(args.seed)
    conn = sqlite3.connect(str(out))
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    conn.executescript(SCHEMA)
    tiers = ("gold", "silver", "bronze", "standard")
    note_len = max(0, args.payload_chars)
    chunk_len = max(1024, note_len + 64)
    chunk = "".join(rng.choice(BODY_CHARS) for _ in range(chunk_len))
    repeated = chunk * (note_len // len(chunk) + 2)
    batch = []
    started = time.time()
    for index in range(args.rows):
        cid = f"c-{index + 1:07d}"
        full_name = f"Customer {index + 1:07d}"
        email = f"user{index + 1:07d}@example.invalid"
        phone = f"+1555{index + 1:07d}"
        address = f"{index + 1} Sample Street"
        tier = tiers[index % len(tiers)]
        created_at = f"2026-11-{(index % 28) + 1:02d}T{(index % 24):02d}:00:00Z"
        offset = (index * 37) % len(chunk)
        notes = repeated[offset:offset + note_len]
        profile = {
            "contact": {
                "email": email,
                "phone": phone,
                "address": address,
                "city": "Testville",
            },
            "ssn": f"000-00-{index % 10000:04d}",
            "contact.email": email,
            "billing": {
                "card": f"411111111111{index % 10000:04d}",
                "last4": f"{index % 10000:04d}",
                "currency": "USD",
            },
            "prefs": {"channel": "email" if index % 2 == 0 else "sms"},
        }
        profile_json = json.dumps(profile, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        batch.append((cid, full_name, email, phone, address, profile_json, tier, created_at, notes))
        if len(batch) >= 2000:
            conn.executemany(
                "INSERT INTO customers (customer_id, full_name, email, phone, address, "
                "profile_json, tier, created_at, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                batch,
            )
            batch.clear()
    if batch:
        conn.executemany(
            "INSERT INTO customers (customer_id, full_name, email, phone, address, "
            "profile_json, tier, created_at, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            batch,
        )
    conn.commit()
    conn.close()
    elapsed = round(time.time() - started, 3)
    print(json.dumps({"out": str(out), "rows": args.rows, "payload_chars": args.payload_chars, "elapsed_s": elapsed}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
