"""Export pipeline for exportguard (pilot implementation)."""

from __future__ import annotations

import csv
import hashlib
import io
import json
from pathlib import Path

from . import audit, csvsafe, db, manifest as manifest_mod, profiles, redact
from .logging_utils import setup_logging


class ExportError(RuntimeError):
    pass


def _resolve_format(out_path: str, fmt: str | None) -> str:
    if fmt:
        fmt = fmt.lower()
        if fmt not in ("csv", "json"):
            raise ExportError(f"unsupported format: {fmt}")
        return fmt
    return "json" if str(out_path).lower().endswith(".json") else "csv"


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
    conn = db.connect(db_path)
    try:
        rows = db.fetch_all(conn, profile["table"])
    finally:
        conn.close()
    audit_writer = audit.AuditWriter(audit_path)
    audit_writer.record("export_start", profile=profile_name, format=fmt)
    headers = [col["name"] for col in profile["columns"]]
    output_rows = []
    for raw in rows:
        row = dict(raw)
        logger.info(
            "exporting row %s email=%s profile_json=%s",
            row.get(profile["primary_key"]),
            row.get("email"),
            row.get("profile_json"),
        )
        try:
            redacted = redact.redact_row(row, profile)
        except Exception as exc:
            raise ExportError(f"failed processing row: {row}") from exc
        audit_writer.record("row", row=row)
        output_rows.append(redacted)

    target = Path(out_path)
    if target.parent and str(target.parent) != ".":
        target.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(headers)
        for out_row in output_rows:
            writer.writerow([csvsafe.cell_text(out_row.get(name)) for name in headers])
        data = buf.getvalue()
    else:
        json_rows = []
        for out_row in output_rows:
            obj = {}
            for name in headers:
                obj[name] = out_row.get(name)
            json_rows.append(obj)
        data = json.dumps(json_rows, ensure_ascii=False, indent=2) + "\n"
    target.write_text(data, encoding="utf-8")
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    manifest = manifest_mod.build_manifest(profile_name, fmt, len(output_rows), digest)
    manifest_mod.write_manifest(manifest_path, manifest)
    audit_writer.record("export_complete", rows=len(output_rows), sha256=digest)
    logger.info("export complete rows=%d sha256=%s", len(output_rows), digest)
    return manifest
