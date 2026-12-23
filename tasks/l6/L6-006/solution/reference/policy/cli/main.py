from __future__ import annotations

import argparse
import hashlib
import json
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from ..adapters import (
    SystemClock,
    create_store,
    load_json_file,
    save_json_file,
)
from ..compiler import compile_package, migrate_v1_to_v2
from ..domain.errors import PolicyError, validation_error
from ..evaluator import evaluate_program
from ..extensions.loader import load_manifests
from .architecture import check_architecture


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


def _print_ok(value: Any) -> None:
    sys.stdout.write(_json_text(value) + "\n")


def _emit_error(error: PolicyError) -> None:
    text = _json_text(error.to_dict())
    sys.stderr.write(text + "\n")
    sys.stdout.write(text + "\n")


def _add_store_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--storage", "--store", "--audit-store", dest="storage")
    parser.add_argument("--backend", choices=["file", "sqlite", "sqlite3"])
    parser.add_argument("--state", "--state-file", dest="state")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m policy")
    sub = parser.add_subparsers(dest="command", required=True)

    arch = sub.add_parser("check-architecture")
    arch.add_argument("--root")

    validate = sub.add_parser("validate")
    validate.add_argument("package_pos", nargs="?")
    validate.add_argument("--package", "--rules", "--file", "-f", dest="package_opt")
    validate.add_argument("--rule-version")

    evaluate = sub.add_parser("evaluate")
    evaluate.add_argument("package_pos", nargs="?")
    evaluate.add_argument("input_pos", nargs="?")
    evaluate.add_argument("--package", "--rules", "--file", "-f", dest="package_opt")
    evaluate.add_argument("--input", "--input-json", "-i", dest="input_opt")
    evaluate.add_argument("--input-file")
    evaluate.add_argument("--decision-id", "--decision_id", dest="decision_id")
    evaluate.add_argument("--rule-version")
    evaluate.add_argument("--audit", action="store_true", dest="audit_flag")
    evaluate.add_argument("--no-audit", action="store_true", dest="no_audit")
    evaluate.add_argument("--fail-audit", action="store_true", dest="fail_audit")
    evaluate.add_argument("--manifest", "--extension-manifest", dest="manifests", action="append", default=[])
    evaluate.add_argument("--max-steps", type=int)
    evaluate.add_argument("--max-depth", type=int)
    evaluate.add_argument("--max-output-size", type=int)
    _add_store_args(evaluate)

    audit = sub.add_parser("audit")
    audit.add_argument("id_pos", nargs="?")
    audit.add_argument("--id", dest="id_opt")
    _add_store_args(audit)

    replay = sub.add_parser("replay")
    replay.add_argument("--dry-run", action="store_true")
    _add_store_args(replay)

    migrate = sub.add_parser("migrate")
    migrate.add_argument("input_pos", nargs="?")
    migrate.add_argument("--input", "-i", dest="input_opt")
    migrate.add_argument("--output", "-o", dest="output_opt")

    migrate_state = sub.add_parser("migrate-state")
    _add_store_args(migrate_state)

    return parser


def _read_json_file(path: str, code: str) -> Any:
    p = Path(path)
    if not p.exists() or not p.is_file():
        raise PolicyError("INPUT_NOT_FOUND", f"file not found: {path}")
    try:
        with p.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except json.JSONDecodeError as exc:
        raise PolicyError(code, f"invalid JSON: {exc.msg}")
    except OSError as exc:
        raise PolicyError(code, f"failed to read file: {exc}")


def _load_payload_argument(raw: str) -> Dict[str, Any]:
    if not isinstance(raw, str):
        raise validation_error("package argument must be a path or JSON object")
    stripped = raw.strip()
    if stripped.startswith("{"):
        try:
            value = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise PolicyError("INVALID_PACKAGE_JSON", f"invalid inline JSON: {exc.msg}")
        if not isinstance(value, dict):
            raise PolicyError("VALIDATION_ERROR", "package root must be an object")
        return value
    p = Path(raw)
    if p.exists() and p.is_file():
        value = load_json_file(raw)
        if not isinstance(value, dict):
            raise PolicyError("VALIDATION_ERROR", "package root must be an object")
        return value
    raise PolicyError("PACKAGE_NOT_FOUND", f"package file not found: {raw}")


def _parse_assignments(text: str) -> Dict[str, Any]:
    raw_parts = [part.strip() for part in text.split(",") if part.strip()]
    tokens: List[str] = []
    for part in raw_parts:
        if " " in part and "=" in part:
            tokens.extend(token for token in part.split() if token)
        else:
            tokens.append(part)
    result: Dict[str, Any] = {}
    for token in tokens:
        if "=" in token:
            key, raw_value = token.split("=", 1)
        elif ":" in token:
            key, raw_value = token.split(":", 1)
        else:
            raise PolicyError("INVALID_INPUT", f"cannot parse input token: {token}")
        key = key.strip()
        raw_value = raw_value.strip()
        if not key:
            raise PolicyError("INVALID_INPUT", "input key cannot be empty")
        try:
            value = json.loads(raw_value)
        except json.JSONDecodeError:
            value = raw_value.strip("'\"")
        result[key] = value
    if not result:
        raise PolicyError("INVALID_INPUT", "empty input")
    return result


def _load_input(args: argparse.Namespace) -> Dict[str, Any]:
    if getattr(args, "input_file", None):
        value = _read_json_file(args.input_file, "INVALID_INPUT")
        if not isinstance(value, dict):
            raise PolicyError("INVALID_INPUT", "evaluation input must be a JSON object")
        return value
    raw = getattr(args, "input_opt", None)
    if raw is None:
        raw = getattr(args, "input_pos", None)
    if raw is None:
        raise PolicyError("INVALID_INPUT", "evaluation input is required")
    stripped = str(raw).strip()
    if stripped.startswith("{"):
        try:
            value = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise PolicyError("INVALID_INPUT", f"invalid input JSON: {exc.msg}")
        if not isinstance(value, dict):
            raise PolicyError("INVALID_INPUT", "evaluation input must be a JSON object")
        return value
    p = Path(str(raw))
    if p.exists() and p.is_file():
        value = _read_json_file(str(raw), "INVALID_INPUT")
        if not isinstance(value, dict):
            raise PolicyError("INVALID_INPUT", "evaluation input must be a JSON object")
        return value
    try:
        value = json.loads(stripped)
        if isinstance(value, dict):
            return value
        raise PolicyError("INVALID_INPUT", "evaluation input must be a JSON object")
    except json.JSONDecodeError:
        return _parse_assignments(stripped)


def _input_digest(value: Dict[str, Any]) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _resolve_arch_root(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    p = Path(raw).resolve()
    if p.name == "policy" and (p / "__init__.py").exists():
        return str(p)
    candidate = p / "policy"
    if candidate.is_dir():
        return str(candidate)
    return str(p)


def _cmd_arch(args: argparse.Namespace) -> int:
    root = _resolve_arch_root(getattr(args, "root", None))
    violations = check_architecture(root)
    if violations:
        raise PolicyError(
            "ARCHITECTURE_VIOLATION",
            "architecture dependency violations detected",
            {"violations": violations},
        )
    _print_ok({"ok": True, "violations": []})
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    raw = args.package_opt or getattr(args, "package_pos", None)
    if not raw:
        raise validation_error("package argument is required")
    payload = _load_payload_argument(raw)
    program = compile_package(payload, getattr(args, "rule_version", None))
    _print_ok({"ok": True, "summary": program.summary()})
    return 0


def _cmd_evaluate(args: argparse.Namespace) -> int:
    raw_package = args.package_opt or getattr(args, "package_pos", None)
    if not raw_package:
        raise validation_error("package argument is required")
    payload = _load_payload_argument(raw_package)
    program = compile_package(payload, getattr(args, "rule_version", None))
    input_data = _load_input(args)

    registry = None
    if args.manifests:
        registry = load_manifests(args.manifests)

    result = evaluate_program(
        program,
        input_data,
        extensions=registry,
        max_steps=args.max_steps,
        max_depth=args.max_depth,
        max_output_size=args.max_output_size,
    )

    decision_id = args.decision_id
    persist = (not args.no_audit) and (
        bool(decision_id) or bool(args.audit_flag) or bool(args.fail_audit)
    )
    if persist and not decision_id:
        decision_id = uuid.uuid4().hex

    output: Dict[str, Any] = {"ok": True}
    output.update(result.to_dict())
    output["decision_id"] = decision_id
    output["persisted"] = bool(persist)

    if persist:
        store = create_store(args.storage, args.backend, args.state)
        clock = SystemClock()
        record = {
            "decision_id": decision_id,
            "rule_id": result.rule_id,
            "rule_version": result.rule_version,
            "schema_version": result.schema_version,
            "decision": result.decision,
            "input_digest": _input_digest(input_data),
            "created_at": clock.now(),
        }
        recorded = store.record_decision(record)
        if args.fail_audit:
            raise PolicyError(
                "AUDIT_WRITE_FAILED",
                "simulated audit write failure after decision log persistence",
                {"decision_id": decision_id},
            )
        audit_written = store.append_audit(record)
        audit_records = store.list_audit()
        output["decision_recorded"] = recorded
        output["audit_written"] = audit_written
        output["audit_count"] = len(audit_records)

    _print_ok(output)
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    store = create_store(args.storage, args.backend, args.state)
    records = store.list_audit()
    requested_id = getattr(args, "id_opt", None) or getattr(args, "id_pos", None)
    if requested_id:
        records = [record for record in records if record.get("decision_id") == requested_id]
    unique_ids = {record.get("decision_id") for record in records if record.get("decision_id")}
    _print_ok(
        {
            "ok": True,
            "count": len(records),
            "unique_ids": len(unique_ids),
            "records": records,
        }
    )
    return 0


def _cmd_replay(args: argparse.Namespace) -> int:
    store = create_store(args.storage, args.backend, args.state)
    decisions = store.list_decisions()
    audit_records = store.list_audit()
    existing_ids = {
        record.get("decision_id")
        for record in audit_records
        if isinstance(record, dict) and record.get("decision_id")
    }
    replayed = 0
    skipped = 0
    for record in decisions:
        decision_id = record.get("decision_id") if isinstance(record, dict) else None
        if not decision_id:
            continue
        if decision_id in existing_ids:
            skipped += 1
            continue
        if not args.dry_run:
            store.append_audit(record)
        existing_ids.add(decision_id)
        replayed += 1
    final_records = store.list_audit()
    final_ids = {
        record.get("decision_id")
        for record in final_records
        if isinstance(record, dict) and record.get("decision_id")
    }
    _print_ok(
        {
            "ok": True,
            "replayed": replayed,
            "recovered": replayed,
            "skipped": skipped,
            "dry_run": bool(args.dry_run),
            "audit_count": len(final_records),
            "unique_ids": len(final_ids),
        }
    )
    return 0


def _cmd_migrate(args: argparse.Namespace) -> int:
    raw = getattr(args, "input_opt", None) or getattr(args, "input_pos", None)
    if not raw:
        raise validation_error("input package is required")
    payload = _load_payload_argument(raw)
    migrated = migrate_v1_to_v2(payload)
    output_path = getattr(args, "output_opt", None)
    if output_path:
        save_json_file(output_path, migrated)
        _print_ok({"ok": True, "output": output_path, "schema_version": migrated.get("schema_version")})
    else:
        sys.stdout.write(_json_text(migrated) + "\n")
    return 0


def _cmd_migrate_state(args: argparse.Namespace) -> int:
    store = create_store(args.storage, args.backend, args.state)
    if hasattr(store, "migrate"):
        result = store.migrate()
    else:
        result = {
            "schema_version": 1,
            "decision_count": len(store.list_decisions()),
            "audit_count": len(store.list_audit()),
        }
    _print_ok({"ok": True, "state": result})
    return 0


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "check-architecture":
            return _cmd_arch(args)
        if args.command == "validate":
            return _cmd_validate(args)
        if args.command == "evaluate":
            return _cmd_evaluate(args)
        if args.command == "audit":
            return _cmd_audit(args)
        if args.command == "replay":
            return _cmd_replay(args)
        if args.command == "migrate":
            return _cmd_migrate(args)
        if args.command == "migrate-state":
            return _cmd_migrate_state(args)
        raise PolicyError("UNKNOWN_COMMAND", f"unknown command: {args.command}")
    except PolicyError as exc:
        _emit_error(exc)
        if exc.code in ("LIMIT_EXCEEDED", "ARCHITECTURE_VIOLATION"):
            return 2
        return 1
    except Exception as exc:
        error = PolicyError("INTERNAL_ERROR", f"{type(exc).__name__}: {exc}")
        _emit_error(error)
        return 3
