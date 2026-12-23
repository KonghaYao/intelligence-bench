"""Streaming, atomic export pipeline for exportguard."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import tempfile
from pathlib import Path

from . import audit, csvsafe, db, manifest as manifest_mod, profiles, redact
from .logging_utils import setup_logging


class ExportError(RuntimeError):
    pass


class _HashingWriter:
    def __init__(self, fh):
        self.fh = fh
        self.hasher = hashlib.sha256()

    def write(self, text: str):
        self.hasher.update(text.encode("utf-8"))
        return self.fh.write(text)

    def flush(self) -> None:
        self.fh.flush()


def _resolve_format(out_path: str, fmt: str | None) -> str:
    if fmt:
        fmt = fmt.lower()
        if fmt not in ("csv", "json"):
            raise ExportError(f"unsupported format: {fmt}")
        return fmt
    return "json" if str(out_path).lower().endswith(".json") else "csv"


def _safe_error(exc: Exception) -> str:
    message = str(exc).replace("\n", " ").strip()
    if len(message) > 200:
        message = message[:200] + "..."
    return f"{type(exc).__name__}: {message}"


def export(
    db_path: str,
    profile_name: str,
    profiles_dir: str,
    out_path: str,
    manifest_path: str,
    audit_path: str | None,
    log_file: str | None,
    log_level: str,
    fmt: str | None,
    config: dict,
) -> dict:
    logger = setup_logging(log_file, log_level)
    profile = profiles.load_profile(profiles_dir, profile_name)
    fmt = _resolve_format(out_path, fmt)
    policy_version = str(profile.get("policy_version") or config.get("policy_version", "1.0"))
    retention_days = int(profile.get("retention_days", config.get("default_retention_days", 30)))
    rules = redact.redaction_rules(profile)
    headers = [col["name"] for col in profile["columns"]]
    source_columns = [col.get("source", col["name"]) for col in profile["columns"]]
    primary_key = profile["primary_key"]

    out_target = Path(out_path)
    out_parent = out_target.parent if str(out_target.parent) != "." else Path(".")
    out_parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{out_target.name}.", suffix=".tmp", dir=str(out_parent)
    )
    tmp_path = Path(tmp_name)
    fh = os.fdopen(fd, "w", encoding="utf-8", newline="")
    hashing = _HashingWriter(fh)
    audit_writer = audit.AuditWriter(audit_path)
    logger.info(
        "export_start profile=%s format=%s policy_version=%s",
        profile_name,
        fmt,
        policy_version,
    )
    audit_writer.record("export_start", profile=profile_name, format=fmt, policy_version=policy_version)
    row_count = 0
    conn = None
    try:
        conn = db.connect(db_path)
        rows = db.iter_rows(conn, profile["table"], source_columns, primary_key)
        if fmt == "csv":
            writer = csv.writer(hashing, lineterminator="\n", quoting=csv.QUOTE_ALL)
            writer.writerow(headers)
            for raw in rows:
                row_dict = dict(raw)
                redacted = redact.redact_row(row_dict, profile)
                row_count += 1
                writer.writerow([csvsafe.cell_text(redacted.get(name)) for name in headers])
        else:
            hashing.write("[\n")
            first = True
            for raw in rows:
                row_dict = dict(raw)
                redacted = redact.redact_row(row_dict, profile)
                row_count += 1
                obj = {name: redacted.get(name) for name in headers}
                line = json.dumps(
                    obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                )
                if first:
                    hashing.write(line)
                    first = False
                else:
                    hashing.write(",\n" + line)
            hashing.write("\n]\n")
        if conn is not None:
            conn.close()
            conn = None
        fh.flush()
        os.fsync(fh.fileno())
        fh.close()
        digest = hashing.hasher.hexdigest()
        os.replace(str(tmp_path), str(out_target))
        tmp_path = None
        manifest = manifest_mod.build_manifest(
            profile,
            fmt,
            row_count,
            digest,
            policy_version,
            rules,
            retention_days,
        )
        manifest_mod.write_manifest_atomic(manifest_path, manifest)
        audit_writer.record(
            "export_complete",
            profile=profile_name,
            format=fmt,
            policy_version=policy_version,
            row_count=row_count,
            file_sha256=digest,
        )
        logger.info("export_complete rows=%d sha256=%s", row_count, digest)
        return manifest
    except Exception as exc:
        safe = _safe_error(exc)
        logger.error("export_failed profile=%s error=%s", profile_name, safe)
        try:
            audit_writer.record(
                "export_failed",
                profile=profile_name,
                format=fmt,
                error_code=type(exc).__name__,
            )
        except Exception:
            pass
        raise ExportError(safe) from exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if not fh.closed:
            try:
                fh.close()
            except Exception:
                pass
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
