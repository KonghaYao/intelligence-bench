from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile

from legacy_inventory import Inventory
from legacy_orders import OrderLedger
from legacy_users import UserStore
from shopcore import ShopError, ShopService

ROOT = os.path.dirname(os.path.abspath(__file__))


def expect_error(code: str, fn) -> None:
    try:
        fn()
    except ShopError as exc:
        if exc.code != code:
            raise AssertionError(f"expected {code}, got {exc.code}")
        return
    raise AssertionError(f"expected ShopError {code}")


def test_direct() -> None:
    service = ShopService(UserStore(), Inventory(), OrderLedger())

    service.create_user("u1", "User@Example.COM", "Alice")
    expect_error(
        "DUPLICATE_EMAIL",
        lambda: service.create_user("u2", "user@example.com", "Bob"),
    )

    service.restock("SKU-A", 10)
    expect_error(
        "INSUFFICIENT_STOCK",
        lambda: service.place_order(
            "bad-order",
            "u1",
            [{"sku": "SKU-A", "qty": 6}, {"sku": "SKU-A", "qty": 5}],
        ),
    )
    assert service.inventory.get_stock("SKU-A") == 10
    assert service.ledger.get("bad-order") is None

    service.place_order("o1", "u1", [{"sku": "SKU-A", "qty": 4}])
    expect_error("USER_HAS_OPEN_ORDERS", lambda: service.delete_user("u1"))

    service.cancel_order("o1")
    assert service.inventory.get_stock("SKU-A") == 10
    expect_error("ORDER_NOT_CANCELLABLE", lambda: service.cancel_order("o1"))

    snap = service.snapshot()
    assert snap["stock"]["SKU-A"] == 10
    assert snap["orders"][0]["status"] == "cancelled"
    assert all(item["passed"] for item in snap["invariants"])

    service.delete_user("u1")


def make_scenario() -> dict:
    return {
        "steps": [
            {"op": "create_user", "args": {"user_id": "u1", "email": "a@example.com", "name": "A"}, "expect": "ok"},
            {"op": "create_user", "args": {"user_id": "u2", "email": "A@EXAMPLE.COM", "name": "B"}, "expect": "error:DUPLICATE_EMAIL"},
            {"op": "restock", "args": {"sku": "SKU-A", "qty": 10}, "expect": "ok"},
            {"op": "place_order", "args": {"order_id": "o1", "user_id": "u1", "items": [{"sku": "SKU-A", "qty": 6}]}, "expect": "ok"},
            {"op": "place_order", "args": {"order_id": "o2", "user_id": "u1", "items": [{"sku": "SKU-A", "qty": 5}]}, "expect": "error:INSUFFICIENT_STOCK"},
            {"op": "place_order", "args": {"order_id": "o3", "user_id": "u1", "items": [{"sku": "SKU-A", "qty": 2}]}, "expect": "ok"},
            {"op": "cancel_order", "args": {"order_id": "o1"}, "expect": "ok"},
            {"op": "cancel_order", "args": {"order_id": "o1"}, "expect": "error:ORDER_NOT_CANCELLABLE"},
            {"op": "delete_user", "args": {"user_id": "u1"}, "expect": "error:USER_HAS_OPEN_ORDERS"},
            {"op": "cancel_order", "args": {"order_id": "o3"}, "expect": "ok"},
            {"op": "delete_user", "args": {"user_id": "u1"}, "expect": "ok"},
            {"op": "snapshot", "args": {}, "expect": "ok"},
        ]
    }


def run_cli(scenario_path: str, out_path: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "shopcore",
            "e2e",
            "--scenario",
            scenario_path,
            "--out",
            out_path,
        ],
        cwd=ROOT,
        check=False,
    )


def test_cli() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        scenario = make_scenario()
        scenario_path = os.path.join(tmp, "scenario.json")
        with open(scenario_path, "w", encoding="utf-8") as handle:
            json.dump(scenario, handle, ensure_ascii=False)

        out1 = os.path.join(tmp, "report1.json")
        out2 = os.path.join(tmp, "report2.json")

        result = run_cli(scenario_path, out1)
        assert result.returncode == 0
        with open(out1, "r", encoding="utf-8") as handle:
            report = json.load(handle)
        assert report["passed"] is True
        assert len(report["steps"]) == len(scenario["steps"])
        assert all(step["passed"] for step in report["steps"])
        assert report["snapshot"]["stock"]["SKU-A"] == 10
        assert all(item["passed"] for item in report["invariants"])

        result = run_cli(scenario_path, out2)
        assert result.returncode == 0
        with open(out1, "rb") as left, open(out2, "rb") as right:
            assert left.read() == right.read()

        changed = json.loads(json.dumps(scenario))
        changed["steps"][2]["expect"] = "error:INVALID_INPUT"
        changed_path = os.path.join(tmp, "changed.json")
        changed_out = os.path.join(tmp, "changed-report.json")
        with open(changed_path, "w", encoding="utf-8") as handle:
            json.dump(changed, handle, ensure_ascii=False)

        result = run_cli(changed_path, changed_out)
        assert result.returncode == 1
        with open(changed_out, "r", encoding="utf-8") as handle:
            changed_report = json.load(handle)
        assert changed_report["passed"] is False
        assert changed_report["steps"][2]["passed"] is False
        assert len(changed_report["steps"]) == len(changed["steps"])

        invalid_path = os.path.join(tmp, "invalid.json")
        invalid_out = os.path.join(tmp, "should-not-exist.json")
        with open(invalid_path, "w", encoding="utf-8") as handle:
            json.dump({"steps": [{"op": "unknown", "args": {}, "expect": "ok"}]}, handle)
        result = run_cli(invalid_path, invalid_out)
        assert result.returncode == 2
        assert not os.path.exists(invalid_out)


def main() -> None:
    test_direct()
    test_cli()
    print("selftest ok")


if __name__ == "__main__":
    main()
