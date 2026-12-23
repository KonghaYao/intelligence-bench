"""Basic single-process tests for dbmigrate."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "dbmigrate", *[str(a) for a in args]],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )


def write_migration(directory: Path, name: str, sql: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(sql, encoding="utf-8")


def table_names(db_path: Path) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        return {row[0] for row in rows}
    finally:
        conn.close()


def versions(db_path: Path) -> list[int]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()
        return [int(row[0]) for row in rows]
    finally:
        conn.close()


class DbmigrateBasicTests(unittest.TestCase):
    def test_up_status_verify_happy_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            migrations = tmp / "migrations"
            db = tmp / "app.db"
            write_migration(
                migrations,
                "001_create_users.sql",
                "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL);\n"
                "INSERT INTO users(id, name) VALUES (1, 'alice');\n",
            )
            write_migration(
                migrations,
                "002_create_orders.sql",
                "CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, "
                "amount INTEGER NOT NULL);\n",
            )
            result = run_cli("up", "--db", db, "--migrations", migrations)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(versions(db), [1, 2])
            self.assertTrue(
                {"schema_migrations", "users", "orders"}.issubset(table_names(db))
            )

            result = run_cli("status", "--db", db, "--migrations", migrations)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("applied: 1,2", result.stdout)
            self.assertIn("pending: -", result.stdout)

            result = run_cli("verify", "--db", db, "--migrations", migrations)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("OK", result.stdout)

            again = run_cli("up", "--db", db, "--migrations", migrations)
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual(versions(db), [1, 2])
            conn = sqlite3.connect(str(db))
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 1)
            finally:
                conn.close()

    def test_incremental_up_and_numeric_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            migrations = tmp / "migrations"
            db = tmp / "app.db"
            write_migration(
                migrations,
                "2_second.sql",
                "CREATE TABLE second (id INTEGER PRIMARY KEY);\n",
            )
            write_migration(
                migrations,
                "10_tenth.sql",
                "CREATE TABLE tenth (id INTEGER PRIMARY KEY);\n",
            )
            result = run_cli("up", "--db", db, "--migrations", migrations)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(versions(db), [2, 10])

            write_migration(
                migrations,
                "3_third.sql",
                "CREATE TABLE third (id INTEGER PRIMARY KEY);\n",
            )
            result = run_cli("up", "--db", db, "--migrations", migrations)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(versions(db), [2, 3, 10])
            self.assertIn("third", table_names(db))

    def test_invalid_migration_inputs_fail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db = tmp / "app.db"
            result = run_cli("up", "--db", db, "--migrations", tmp / "missing")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("MIGRATION_ERROR", result.stderr)

            migrations = tmp / "migrations"
            write_migration(migrations, "001.sql", "CREATE TABLE x (id INTEGER);\n")
            result = run_cli("up", "--db", db, "--migrations", migrations)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("MIGRATION_ERROR", result.stderr)

            write_migration(migrations, "001.sql", "CREATE TABLE x (id INTEGER);\n")
            write_migration(migrations, "001_a.sql", "CREATE TABLE a (id INTEGER);\n")
            write_migration(migrations, "001_b.sql", "CREATE TABLE b (id INTEGER);\n")
            (migrations / "001.sql").unlink()
            result = run_cli("up", "--db", db, "--migrations", migrations)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("MIGRATION_ERROR", result.stderr)

    def test_empty_database_and_examples(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db = tmp / "empty.db"
            migrations = tmp / "migrations"
            migrations.mkdir()
            result = run_cli("status", "--db", db, "--migrations", migrations)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("applied: -", result.stdout)
            self.assertIn("pending: -", result.stdout)
            result = run_cli("verify", "--db", db, "--migrations", migrations)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("OK", result.stdout)

            example_db = tmp / "example.db"
            result = run_cli(
                "up",
                "--db",
                example_db,
                "--migrations",
                ROOT / "examples" / "migrations",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(versions(example_db), [1, 2])
            self.assertTrue(
                {"schema_migrations", "users", "orders"}.issubset(table_names(example_db))
            )
            result = run_cli(
                "verify",
                "--db",
                example_db,
                "--migrations",
                ROOT / "examples" / "migrations",
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_legacy_helper_database_readable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db = tmp / "legacy.db"
            helper = ROOT / "tools" / "make_legacy_db.py"
            proc = subprocess.run(
                [sys.executable, str(helper), "--db", str(db)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            result = run_cli(
                "status",
                "--db",
                db,
                "--migrations",
                ROOT / "examples" / "migrations",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("applied: 1,2", result.stdout)
            result = run_cli(
                "verify",
                "--db",
                db,
                "--migrations",
                ROOT / "examples" / "migrations",
            )
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
