import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional, Tuple


_VERSION_RE = re.compile(r'^[vV]?([0-9]+)(?:[_-].*)?$')


@dataclass
class Migration:
    path: Path
    version: str
    numeric_version: int
    filename: str
    checksum: str
    raw: bytes
    sql_text: Optional[str]


def version_key(version: str) -> Any:
    try:
        return int(str(version))
    except ValueError:
        return str(version)


def scan_migrations(migrations_dir: str) -> Tuple[List[Migration], List[str]]:
    directory = Path(migrations_dir)
    errors: List[str] = []
    migrations: List[Migration] = []

    if not directory.exists() or not directory.is_dir():
        return [], ['migrations directory does not exist: ' + str(directory)]

    seen: dict[int, str] = {}
    for path in sorted(directory.iterdir(), key=lambda p: p.name):
        if not path.is_file() or path.suffix.lower() != '.sql':
            continue
        stem = path.stem
        match = _VERSION_RE.match(stem)
        if not match:
            errors.append('invalid migration filename (expected numeric version prefix): ' + path.name)
            continue
        version = match.group(1)
        try:
            numeric = int(version)
        except ValueError:
            errors.append('invalid numeric version: ' + path.name)
            continue
        if numeric in seen:
            errors.append('duplicate migration version %s: %s and %s' % (version, seen[numeric], path.name))
            continue
        seen[numeric] = path.name

        try:
            raw = path.read_bytes()
        except OSError as exc:
            errors.append('cannot read migration %s: %s' % (path.name, exc))
            continue

        checksum = hashlib.sha256(raw).hexdigest()
        try:
            sql_text: Optional[str] = raw.decode('utf-8')
        except UnicodeDecodeError as exc:
            sql_text = None
            errors.append('migration is not valid UTF-8 %s: %s' % (path.name, exc))

        migrations.append(
            Migration(
                path=path,
                version=version,
                numeric_version=numeric,
                filename=path.name,
                checksum=checksum,
                raw=raw,
                sql_text=sql_text,
            )
        )

    migrations.sort(key=lambda item: item.numeric_version)
    return migrations, errors
