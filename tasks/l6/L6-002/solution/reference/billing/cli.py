import argparse
import json
import os
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional

from .adapters.sqlite.database import Database
from .adapters.sqlite.repository import SQLiteRepository
from .audit.service import AuditService
from .boundaries import run_check
from .domain.errors import (
    BillingError,
    InjectedCrash,
    ValidationError,
)
from .domain.models import canonical_quantity, format_datetime, parse_datetime, utc_now
from .ingestion.service import IngestionService
from .ledger.service import LedgerService
from .quota.service import QuotaService
from .rating.engine import RatingEngine
from .rating.rule_parser import parse_rule_file


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, sort_keys=True))


def _db_path(args: argparse.Namespace) -> str:
    value = getattr(args, "db", None)
    return value or os.environ.get("BILLING_DB") or "billing.db"


def _open_repository(args: argparse.Namespace) -> SQLiteRepository:
    database = Database(_db_path(args))
    database.initialize()
    return SQLiteRepository(database)


def _single_tenant(args: argparse.Namespace) -> str:
    values = getattr(args, "tenant", None) or []
    unique = list(dict.fromkeys(values))
    if len(unique) != 1:
        raise ValidationError("exactly one tenant may be specified; cross-tenant access is forbidden")
    return unique[0]


def _resolve_input_file(args: argparse.Namespace) -> str:
    position = getattr(args, "source", None)
    option = getattr(args, "file_opt", None)
    if position and option and position != option:
        raise ValidationError("conflicting input file arguments")
    path = option or position
    if not path:
        raise ValidationError("an input JSONL file is required")
    return path


def _valid_period(period: str) -> bool:
    parts = period.split("-")
    if len(parts) != 2:
        return False
    year, month = parts
    if len(year) != 4 or len(month) != 2:
        return False
    if not year.isdigit() or not month.isdigit():
        return False
    return 1 <= int(month) <= 12


def _parse_rule_files(paths: List[str], tenant_id: str):
    return [parse_rule_file(path, tenant_id) for path in paths]


def _parse_failure_index(args: argparse.Namespace) -> Optional[int]:
    value = getattr(args, "fail_before_entry", None)
    if value is None:
        for name in (
            "BILLING_FAIL_BEFORE_ENTRY",
            "BILLING_FAULT_BEFORE_ENTRY",
            "BILLING_CRASH_BEFORE_ENTRY",
        ):
            env_value = os.environ.get(name)
            if env_value:
                value = env_value
                break
    if value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("failure entry index must be an integer") from exc
    if parsed < 1:
        raise ValidationError("failure entry index must be >= 1")
    return parsed


def _cmd_init(args: argparse.Namespace) -> int:
    repository = _open_repository(args)
    repository.db.close()
    _print_json({"ok": True, "db": _db_path(args)})
    return 0


def _cmd_ingest(args: argparse.Namespace) -> int:
    tenant_id = _single_tenant(args)
    source = _resolve_input_file(args)
    repository = _open_repository(args)
    service = IngestionService(repository)
    if source == "-":
        text = sys.stdin.read()
        accepted, duplicate = service.ingest_text(tenant_id, text, args.batch_id)
    else:
        accepted, duplicate = service.ingest_file(tenant_id, source, args.batch_id)
    _print_json({
        "ok": True,
        "tenant_id": tenant_id,
        "accepted": accepted,
        "duplicates": duplicate,
    })
    return 0


def _cmd_rate(args: argparse.Namespace) -> int:
    tenant_id = _single_tenant(args)
    parsed_rules = _parse_rule_files(args.rule_file or [], tenant_id)
    failure_index = _parse_failure_index(args)
    repository = _open_repository(args)
    for rule in parsed_rules:
        repository.add_rule(tenant_id, rule)
    events = repository.list_pending_events(tenant_id, args.batch_id)
    engine = RatingEngine(repository)
    plans = [engine.rate(event) for event in events]
    ledger = LedgerService(repository)
    created = 0
    skipped = 0
    for index, result in enumerate(plans, start=1):
        if failure_index is not None and index == failure_index:
            raise InjectedCrash("injected crash before ledger entry %d" % index)
        if ledger.record_rating(result, result.event.batch_id):
            created += 1
        else:
            skipped += 1
    batch_ids = {event.batch_id for event in events if event.batch_id}
    repository.mark_batches_rated(tenant_id, batch_ids)
    _print_json({
        "ok": True,
        "tenant_id": tenant_id,
        "planned": len(plans),
        "created": created,
        "skipped": skipped,
    })
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    tenant_id = _single_tenant(args)
    repository = _open_repository(args)
    entries = repository.list_entries(tenant_id)
    balance_cents, currency = repository.get_balance(tenant_id)
    entry_sum = sum(int(entry["amount_cents"]) for entry in entries)
    if entry_sum != balance_cents:
        raise ValidationError("balance projection does not match ledger entries")
    audit_rows = repository.list_audit(tenant_id)
    audit_ids = sorted(row["audit_id"] for row in audit_rows)
    payload: Dict[str, Any] = {
        "tenant_id": tenant_id,
        "balance_cents": balance_cents,
        "currency": currency,
        "entry_count": len(entries),
        "entries": entries,
        "audit_count": len(audit_ids),
        "audit_ids": audit_ids,
    }
    if getattr(args, "format", "json") == "text":
        print("tenant=%s balance_cents=%d currency=%s entries=%d" % (
            tenant_id, balance_cents, currency, len(entries)
        ))
        for entry in entries:
            reference = entry["reference_period"] or "-"
            print("%s %s %s %s %d" % (
                entry["entry_id"], entry["kind"], entry["rule_version"], reference, entry["amount_cents"]
            ))
    else:
        _print_json(payload)
    return 0


def _cmd_load_rule(args: argparse.Namespace) -> int:
    tenant_id = _single_tenant(args)
    paths = list(args.file or [])
    paths.extend(args.rule_paths or [])
    if not paths:
        raise ValidationError("at least one rule file is required")
    rules = _parse_rule_files(paths, tenant_id)
    repository = _open_repository(args)
    created = 0
    existing = 0
    for rule in rules:
        if repository.add_rule(tenant_id, rule):
            created += 1
        else:
            existing += 1
    _print_json({
        "ok": True,
        "tenant_id": tenant_id,
        "created": created,
        "existing": existing,
        "versions": [rule.version for rule in rules],
    })
    return 0


def _cmd_migrate_rules(args: argparse.Namespace) -> int:
    values = getattr(args, "tenant", None) or []
    unique = list(dict.fromkeys(values))
    if len(unique) > 1:
        raise ValidationError("exactly one tenant may be specified; cross-tenant access is forbidden")
    repository = _open_repository(args)
    if unique:
        tenants = unique
    else:
        tenants = repository.list_tenants()
    if not tenants:
        raise ValidationError("no tenant is available for rule migration")
    last = None
    for tenant_id in tenants:
        target = parse_rule_file(args.to_file, tenant_id)
        last = repository.apply_migration(tenant_id, args.from_version, target)
    _print_json({
        "ok": True,
        "tenant_id": unique[0] if unique else "*",
        "migration_id": last["migration_id"],
        "from_version": last["from_version"],
        "to_version": last["to_version"],
        "source_hash": last["source_hash"],
        "target_hash": last["target_hash"],
    })
    return 0


def _cmd_settle_period(args: argparse.Namespace) -> int:
    tenant_id = _single_tenant(args)
    period = args.period
    if not _valid_period(period):
        raise ValidationError("period must use YYYY-MM format")
    repository = _open_repository(args)
    repository.settle_period(tenant_id, period)
    _print_json({"ok": True, "tenant_id": tenant_id, "period": period, "status": "settled"})
    return 0


def _cmd_quota(args: argparse.Namespace) -> int:
    tenant_id = _single_tenant(args)
    if args.limit_cents < 0:
        raise ValidationError("limit_cents must be non-negative")
    repository = _open_repository(args)
    result = QuotaService(repository).evaluate(tenant_id, args.limit_cents)
    result["ok"] = True
    _print_json(result)
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    tenant_id = _single_tenant(args)
    repository = _open_repository(args)
    records = AuditService(repository).list_for_tenant(tenant_id)
    _print_json({"ok": True, "tenant_id": tenant_id, "audit_count": len(records), "records": records})
    return 0


def _cmd_check_boundaries(args: argparse.Namespace) -> int:
    return run_check()


def _add_db_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db", default=argparse.SUPPRESS, help="SQLite database path")


def _add_tenant_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--tenant",
        action="append",
        required=True,
        help="tenant id; only one distinct tenant is allowed",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="billing")
    parser.add_argument("--db", default=None, help="SQLite database path")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p = subparsers.add_parser("check-boundaries")
    p.set_defaults(func=_cmd_check_boundaries)

    p = subparsers.add_parser("init")
    _add_db_option(p)
    p.set_defaults(func=_cmd_init)

    p = subparsers.add_parser("ingest")
    _add_tenant_option(p)
    _add_db_option(p)
    p.add_argument("source", nargs="?", help="JSONL path or - for stdin")
    p.add_argument("--file", "-f", dest="file_opt", help="JSONL file path")
    p.add_argument("--batch-id", dest="batch_id", default=None)
    p.set_defaults(func=_cmd_ingest)

    p = subparsers.add_parser("rate")
    _add_tenant_option(p)
    _add_db_option(p)
    p.add_argument("--batch-id", dest="batch_id", default=None)
    p.add_argument("--rule-file", dest="rule_file", action="append", default=None)
    p.add_argument(
        "--fail-before-entry",
        "--inject-failure-before-entry",
        dest="fail_before_entry",
        default=None,
    )
    p.set_defaults(func=_cmd_rate)

    p = subparsers.add_parser("report")
    _add_tenant_option(p)
    _add_db_option(p)
    p.add_argument("--format", choices=["json", "text"], default="json")
    p.set_defaults(func=_cmd_report)

    p = subparsers.add_parser("load-rule", aliases=["load-rules", "rule-load"])
    _add_tenant_option(p)
    _add_db_option(p)
    p.add_argument("--file", "-f", action="append", default=None)
    p.add_argument("rule_paths", nargs="*")
    p.set_defaults(func=_cmd_load_rule)

    p = subparsers.add_parser("migrate-rules", aliases=["migrate", "rules-migrate"])
    p.add_argument("--tenant", action="append", default=None, help="optional tenant id")
    _add_db_option(p)
    p.add_argument("--from-version", "--source-version", dest="from_version", required=True)
    p.add_argument("--to-file", "--file", "--rule-file", dest="to_file", required=True)
    p.set_defaults(func=_cmd_migrate_rules)

    p = subparsers.add_parser("period-close", aliases=["period-settle", "settle-period", "settle"])
    _add_tenant_option(p)
    _add_db_option(p)
    p.add_argument("--period", required=True)
    p.set_defaults(func=_cmd_settle_period)

    p = subparsers.add_parser("quota")
    _add_tenant_option(p)
    _add_db_option(p)
    p.add_argument("--limit-cents", dest="limit_cents", type=int, required=True)
    p.set_defaults(func=_cmd_quota)

    p = subparsers.add_parser("audit")
    _add_tenant_option(p)
    _add_db_option(p)
    p.set_defaults(func=_cmd_audit)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except InjectedCrash as exc:
        print("injected crash: %s" % exc, file=sys.stderr)
        return 70
    except BillingError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    except Exception as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
