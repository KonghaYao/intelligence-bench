from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from .errors import VALID_CODES, ShopError
from .service import ShopService

VALID_OPS = frozenset({
    "create_user",
    "delete_user",
    "restock",
    "place_order",
    "cancel_order",
    "snapshot",
})


def _valid_expect(value: Any) -> bool:
    if value == "ok":
        return True
    if not isinstance(value, str) or not value.startswith("error:"):
        return False
    code = value[len("error:"):]
    return code in VALID_CODES


def _validate_scenario(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    if "steps" not in data or not isinstance(data["steps"], list):
        return False

    for step in data["steps"]:
        if not isinstance(step, dict):
            return False
        if "op" not in step or "args" not in step or "expect" not in step:
            return False
        if step["op"] not in VALID_OPS:
            return False
        if not isinstance(step["args"], dict):
            return False
        if not _valid_expect(step["expect"]):
            return False

    return True


def _build_service() -> ShopService:
    from legacy_inventory import Inventory
    from legacy_orders import OrderLedger
    from legacy_users import UserStore

    return ShopService(UserStore(), Inventory(), OrderLedger())


def run_e2e(scenario_path: str, out_path: str) -> int:
    try:
        with open(scenario_path, "r", encoding="utf-8") as handle:
            scenario = json.load(handle)
    except (OSError, json.JSONDecodeError, ValueError):
        return 2

    if not _validate_scenario(scenario):
        return 2

    try:
        service = _build_service()
    except Exception:
        return 2

    records: list[dict[str, Any]] = []

    for index, step in enumerate(scenario["steps"]):
        op = step["op"]
        args = step["args"]
        expected = step["expect"]

        status = "ok"
        code: str | None = None

        try:
            getattr(service, op)(**args)
        except ShopError as exc:
            status = "error"
            code = exc.code
        except Exception:
            status = "error"
            code = "INVALID_INPUT"

        if expected == "ok":
            passed = status == "ok"
        else:
            expected_code = expected.split(":", 1)[1]
            passed = status == "error" and code == expected_code

        records.append({
            "index": index,
            "op": op,
            "status": status,
            "code": code,
            "expected": expected,
            "passed": passed,
        })

    full_snapshot = service.snapshot()
    invariants = full_snapshot["invariants"]
    final_snapshot = {
        "users": full_snapshot["users"],
        "stock": full_snapshot["stock"],
        "orders": full_snapshot["orders"],
    }

    overall_passed = (
        all(record["passed"] for record in records)
        and all(invariant["passed"] for invariant in invariants)
    )

    report = {
        "steps": records,
        "passed": overall_passed,
        "snapshot": final_snapshot,
        "invariants": invariants,
    }

    content = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False) + "\n"

    try:
        parent = os.path.dirname(os.path.abspath(out_path))
        os.makedirs(parent, exist_ok=True)
        with open(out_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
    except OSError:
        return 2

    return 0 if overall_passed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m shopcore")
    subparsers = parser.add_subparsers(dest="command", required=True)

    e2e_parser = subparsers.add_parser("e2e")
    e2e_parser.add_argument("--scenario", required=True)
    e2e_parser.add_argument("--out", required=True)

    parsed = parser.parse_args(argv)
    if parsed.command == "e2e":
        return run_e2e(parsed.scenario, parsed.out)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
