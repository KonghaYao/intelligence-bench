"""Regression tests for atomicity, integrity, concurrency and state reporting."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run_cli(*args) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "dbmigrate", *[str(a) for a in args]],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def write_migration(directory: Path, name: str, sql: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(sql, encoding="utf-8")


def versions(db_path: Path) -> list[int]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()
        return [int(row[0]) for row in rows]
    finally:
        conn.close()


def schema_objects(db_path: Path) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type IN ('table','index','view','trigger') "
            "AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {str(row[0]) for row in rows}
    finally:
        conn.close()


def scalar(db_path: Path, sql: str):
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(sql).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


class DbmigrateRegressionTests(unittest.TestCase):
    def test_failed_migration_rolls_back_partial_objects_and_version(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            migrations = tmp / "migrations"
            db = tmp / "app.db"
            write_migration(
                migrations,
                "001_base.sql",
                "CREATE TABLE base (id INTEGER PRIMARY KEY, note TEXT NOT NULL);\n"
                "INSERT INTO base(id, note) VALUES (1, 'ok');\n",
            )
            self.assertEqual(run_cli("up", "--db", db, "--migrations", migrations).returncode, 0)
            self.assertEqual(versions(db), [1])

            write_migration(
                migrations,
                "002_partial.sql",
                "CREATE TABLE partial_a (id INTEGER);\n"
                "INSERT INTO partial_a(id) VALUES (1);\n"
                "CREATE TABLE partial_b (id INTEGER);\n"
                "INSERT INTO definitely_missing(id) VALUES (1);\n",
            )
            write_migration(
                migrations,
                "003_later.sql",
                "CREATE TABLE later (id INTEGER);\n",
            )
            result = run_cli("up", "--db", db, "--migrations", migrations)
            self.assertNotEqual(result.returncode, 0)
            objects = schema_objects(db)
            self.assertNotIn("partial_a", objects)
            self.assertNotIn("partial_b", objects)
            self.assertNotIn("later", objects)
            self.assertEqual(versions(db), [1])
            self.assertEqual(scalar(db, "SELECT COUNT(*) FROM base"), 1)

            write_migration(
                migrations,
                "002_partial.sql",
                "CREATE TABLE fixed_two (id INTEGER PRIMARY KEY);\n"
                "INSERT INTO fixed_two(id) VALUES (7);\n",
            )
            result = run_cli("up", "--db", db, "--migrations", migrations)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(versions(db), [1, 2, 3])
            self.assertIn("fixed_two", schema_objects(db))
            self.assertIn("later", schema_objects(db))
            self.assertEqual(scalar(db, "SELECT id FROM fixed_two"), 7)
            self.assertEqual(scalar(db, "SELECT COUNT(*) FROM base"), 1)
            verify = run_cli("verify", "--db", db, "--migrations", migrations)
            self.assertEqual(verify.returncode, 0, verify.stderr)

    def test_tampered_applied_migration_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            migrations = tmp / "migrations"
            db = tmp / "app.db"
            write_migration(migrations, "001_one.sql", "CREATE TABLE one (id INTEGER);\n")
            write_migration(migrations, "002_two.sql", "CREATE TABLE two (id INTEGER);\n")
            self.assertEqual(run_cli("up", "--db", db, "--migrations", migrations).returncode, 0)
            self.assertEqual(versions(db), [1, 2])

            path = migrations / "001_one.sql"
            path.write_text(path.read_text(encoding="utf-8") + "-- tampered\n", encoding="utf-8")
            verify = run_cli("verify", "--db", db, "--migrations", migrations)
            self.assertNotEqual(verify.returncode, 0)

            write_migration(migrations, "003_three.sql", "CREATE TABLE three (id INTEGER);\n")
            before = versions(db)
            result = run_cli("up", "--db", db, "--migrations", migrations)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(versions(db), before)
            self.assertNotIn("three", schema_objects(db))

    def test_concurrent_up_applies_migrations_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            migrations = tmp / "migrations"
            db = tmp / "app.db"
            write_migration(
                migrations,
                "001_init.sql",
                "CREATE TABLE seed (id INTEGER PRIMARY KEY);\n"
                "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 3000) "
                "INSERT INTO seed(id) SELECT x FROM cnt;\n"
                "CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);\n"
                "INSERT INTO accounts(id, name) VALUES (1, 'alice');\n"
                "INSERT INTO accounts(id, name) VALUES (2, 'bob');\n",
            )
            write_migration(
                migrations,
                "002_notes.sql",
                "CREATE TABLE notes (id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL);\n"
                "INSERT INTO notes(id, account_id) VALUES (1, 1);\n",
            )
            cmd = [
                sys.executable,
                "-m",
                "dbmigrate",
                "up",
                "--db",
                str(db),
                "--migrations",
                str(migrations),
            ]
            p1 = subprocess.Popen(
                cmd,
                cwd=str(ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            p2 = subprocess.Popen(
                cmd,
                cwd=str(ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            out1, err1 = p1.communicate(timeout=60)
            out2, err2 = p2.communicate(timeout=60)
            self.assertEqual(p1.returncode, 0, f"process 1 failed: {err1 or out1}")
            self.assertEqual(p2.returncode, 0, f"process 2 failed: {err2 or out2}")
            self.assertEqual(versions(db), [1, 2])
            self.assertEqual(scalar(db, "SELECT COUNT(*) FROM seed"), 3000)
            self.assertEqual(scalar(db, "SELECT COUNT(*) FROM accounts"), 2)
            self.assertEqual(scalar(db, "SELECT COUNT(*) FROM notes"), 1)

    def test_legacy_metadata_database_is_readable_and_upgraded(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            migrations = tmp / "migrations"
            db = tmp / "legacy.db"
            write_migration(migrations, "001_one.sql", "CREATE TABLE one (id INTEGER);\n")
            write_migration(migrations, "002_two.sql", "CREATE TABLE two (id INTEGER);\n")
            conn = sqlite3.connect(str(db))
            try:
                conn.execute(
                    "CREATE TABLE schema_migrations ("
                    "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
                )
                for version, name in ((1, "001_one.sql"), (2, "002_two.sql")):
                    conn.executescript((migrations / name).read_text(encoding="utf-8"))
                    conn.execute(
                        "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                        (version, name, "2025-01-01T00:00:00Z"),
                    )
                conn.commit()
            finally:
                conn.close()

            write_migration(migrations, "003_three.sql", "CREATE TABLE three (id INTEGER);\n")
            status = run_cli("status", "--db", db, "--migrations", migrations)
            self.assertEqual(status.returncode, 0, status.stderr)
            self.assertIn("applied: 1,2", status.stdout)
            self.assertIn("pending: 3", status.stdout)

            result = run_cli("up", "--db", db, "--migrations", migrations)
            self.assertEqual(result.returncode, 0, result.stderr)
            verify = run_cli("verify", "--db", db, "--migrations", migrations)
            self.assertEqual(verify.returncode, 0, verify.stderr)
            conn = sqlite3.connect(str(db))
            try:
                rows = conn.execute(
                    "SELECT version, name, applied_at FROM schema_migrations "
                    "WHERE version IN (1, 2) ORDER BY version"
                ).fetchall()
            finally:
                conn.close()
            self.assertEqual(
                rows,
                [
                    (1, "001_one.sql", "2025-01-01T00:00:00Z"),
                    (2, "002_two.sql", "2025-01-01T00:00:00Z"),
                ],
            )
            self.assertEqual(versions(db), [1, 2, 3])
            self.assertIn("three", schema_objects(db))

            path = migrations / "001_one.sql"
            path.write_text(path.read_text(encoding="utf-8") + "-- tampered\n", encoding="utf-8")
            verify = run_cli("verify", "--db", db, "--migrations", migrations)
            self.assertNotEqual(verify.returncode, 0)

    def test_newer_database_version_and_missing_file_are_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            migrations = tmp / "migrations"
            db = tmp / "app.db"
            write_migration(migrations, "001_one.sql", "CREATE TABLE one (id INTEGER);\n")
            write_migration(migrations, "002_two.sql", "CREATE TABLE two (id INTEGER);\n")
            self.assertEqual(run_cli("up", "--db", db, "--migrations", migrations).returncode, 0)
            conn = sqlite3.connect(str(db))
            try:
                conn.execute(
                    "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                    (99, "099_future.sql", "2025-01-01T00:00:00Z"),
                )
                conn.commit()
            finally:
                conn.close()
            write_migration(migrations, "003_three.sql", "CREATE TABLE three (id INTEGER);\n")
            for command in ("status", "verify", "up"):
                result = run_cli(command, "--db", db, "--migrations", migrations)
                self.assertNotEqual(result.returncode, 0, f"{command} accepted future version")
            self.assertEqual(versions(db), [1, 2, 99])
            self.assertNotIn("three", schema_objects(db))

            missing_db = tmp / "missing.db"
            migrations2 = tmp / "migrations2"
            write_migration(migrations2, "001_one.sql", "CREATE TABLE one (id INTEGER);\n")
            write_migration(migrations2, "002_two.sql", "CREATE TABLE two (id INTEGER);\n")
            self.assertEqual(
                run_cli("up", "--db", missing_db, "--migrations", migrations2).returncode, 0
            )
            (migrations2 / "002_two.sql").unlink()
            for command in ("status", "verify"):
                result = run_cli(command, "--db", missing_db, "--migrations", migrations2)
                self.assertNotEqual(result.returncode, 0, f"{command} accepted missing file")


if __name__ == "__main__":
    unittest.main()
