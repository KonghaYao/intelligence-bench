"""Discovery and naming rules for versioned SQL migrations."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


class MigrationError(Exception):
    """Raised for invalid migration directories or files."""


NAME_RE = re.compile(r"^(\d+)_([A-Za-z0-9_.-]+)\.sql$")


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    path: Path


def discover_migrations(migrations_dir: Path) -> list[Migration]:
    migrations_dir = Path(migrations_dir)
    if not migrations_dir.is_dir():
        raise MigrationError(f"migrations directory not found: {migrations_dir}")
    migrations: list[Migration] = []
    seen: dict[int, str] = {}
    for path in sorted(migrations_dir.iterdir()):
        if not path.is_file() or path.suffix != ".sql":
            continue
        match = NAME_RE.match(path.name)
        if not match:
            raise MigrationError(f"invalid migration filename: {path.name}")
        version = int(match.group(1))
        if version in seen:
            raise MigrationError(
                f"duplicate migration version {version}: {seen[version]} and {path.name}"
            )
        seen[version] = path.name
        migrations.append(Migration(version=version, name=path.name, path=path))
    migrations.sort(key=lambda item: item.version)
    return migrations
