#!/usr/bin/env python3
import sys
import os
import json
import copy
import hashlib
import tempfile
import subprocess
from pathlib import Path

sys.dont_write_bytecode = True

ALLOWED_CODES = {
    "INVALID_INPUT",
    "DUPLICATE_USER",
    "DUPLICATE_EMAIL",
    "USER_NOT_FOUND",
    "DUPLICATE_ORDER",
    "ORDER_NOT_FOUND",
    "ORDER_NOT_CANCELLABLE",
    "INSUFFICIENT_STOCK",
    "USER_HAS_OPEN_ORDERS",
}

LEGACY_FILES = ("legacy_users.py", "legacy_inventory.py", "legacy_orders.py")

CHECKS = []
FAILURES = []
STATE = {}
WORKSPACE = None
TEMP_ROOT = None


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def record_check(name, fn):
    try:
        fn()
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:
        msg = str(exc)
        if not msg:
            msg = repr(exc)
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {msg}")


def sha256_file(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def capture_legacy_hashes(ws):
    result = {}
    for filename in LEGACY_FILES:
        p = ws / filename
        result[filename] = sha256_file(p) if p.is_file() else None
    return result


def contains_value(obj, value):
    if obj == value:
        return True
    if isinstance(obj, dict):
        return any(contains_value(v, value) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(contains_value(v, value) for v in obj)
    return False


def expect_shop_error(fn, expected_code):
    shop_error = STATE.get("ShopError")
    require(shop_error is not None, "ShopError is unavailable")
    try:
        fn()
    except shop_error as exc:
        code = getattr(exc, "code", None)
        require(
            code in ALLOWED_CODES,
            f"ShopError.code {code!r} is not an allowed code",
        )
        require(
            code == expected_code,
            f"expected {expected_code}, got {code!r}",
        )
        return
    except Exception as exc:
        raise AssertionError(
            f"expected ShopError({expected_code}), got "
            f"{type(exc).__name__}: {exc}"
        )
    raise AssertionError(
        f"expected ShopError({expected_code}), but no exception was raised"
    )


def make_service():
    shop_service = STATE.get("ShopService")
    user_store = STATE.get("UserStore")
    inventory = STATE.get("Inventory")
    order_ledger = STATE.get("OrderLedger")
    require(
        all(x is not None for x in (shop_service, user_store, inventory, order_ledger)),
        "required API classes are unavailable",
    )
    return shop_service(user_store(), inventory(), order_ledger())


def stock_map(snapshot):
    stock = snapshot.get("stock")
    require(isinstance(stock, dict), "snapshot.stock is not a dict")
    return stock


def order_ids(snapshot):
    orders = snapshot.get("orders")
    require(isinstance(orders, list), "snapshot.orders is not a list")
    return [o.get("order_id") for o in orders]


def assert_invariants_passed(invariants):
    require(isinstance(invariants, list), "invariants is not a list")
    require(len(invariants) > 0, "invariants is empty")
    for idx, inv in enumerate(invariants):
        require(isinstance(inv, dict), f"invariant[{idx}] is not an object")
        require("name" in inv, f"invariant[{idx}] missing name")
        require("passed" in inv, f"invariant[{idx}] missing passed")
        require("detail" in inv, f"invariant[{idx}] missing detail")
        require(
            inv["passed"] is True,
            f"invariant[{idx}] {inv.get('name')!r} failed: {inv.get('detail')!r}",
        )


def assert_snapshot_invariants(snapshot):
    require(isinstance(snapshot, dict), "snapshot is not a dict")
    assert_invariants_passed(snapshot.get("invariants"))


def sum_open_order_items(orders):
    totals = {}
    require(isinstance(orders, list), "orders is not a list")
    for order in orders:
        require(isinstance(order, dict), "order entry is not a dict")
        if order.get("status") != "open":
            continue
        items = order.get("items")
        require(isinstance(items, list), "order.items is not a list")
        for item in items:
            require(isinstance(item, dict), "order item is not a dict")
            require("sku" in item and "qty" in item, "order item missing sku/qty")
            sku = item["sku"]
            qty = item["qty"]
            totals[sku] = totals.get(sku, 0) + qty
    return totals


def check_legacy_files_present():
    require(WORKSPACE.is_dir(), f"workspace is not a directory: {WORKSPACE}")
    before = STATE["legacy_hashes_before"]
    for filename in LEGACY_FILES:
        require(before[filename] is not None, f"missing legacy file: {filename}")


def check_import_shopcore_api():
    import importlib

    ws_str = str(WORKSPACE)
    if ws_str not in sys.path:
        sys.path.insert(0, ws_str)

    shopcore = importlib.import_module("shopcore")
    service_mod = importlib.import_module("shopcore.service")
    errors_mod = importlib.import_module("shopcore.errors")
    legacy_users = importlib.import_module("legacy_users")
    legacy_inventory = importlib.import_module("legacy_inventory")
    legacy_orders = importlib.import_module("legacy_orders")

    ShopService = getattr(service_mod, "ShopService", None)
    ShopError = getattr(errors_mod, "ShopError", None)
    UserStore = getattr(legacy_users, "UserStore", None)
    Inventory = getattr(legacy_inventory, "Inventory", None)
    OrderLedger = getattr(legacy_orders, "OrderLedger", None)

    require(shopcore is not None, "shopcore package could not be imported")
    require(ShopService is not None and callable(ShopService), "ShopService missing")
    require(
        isinstance(ShopError, type) and issubclass(ShopError, Exception),
        "ShopError missing or not an Exception subclass",
    )
    require(UserStore is not None, "legacy UserStore missing")
    require(Inventory is not None, "legacy Inventory missing")
    require(OrderLedger is not None, "legacy OrderLedger missing")

    STATE["ShopService"] = ShopService
    STATE["ShopError"] = ShopError
    STATE["UserStore"] = UserStore
    STATE["Inventory"] = Inventory
    STATE["OrderLedger"] = OrderLedger


def check_legacy_behavior_unmodified():
    UserStore = STATE.get("UserStore")
    Inventory = STATE.get("Inventory")
    OrderLedger = STATE.get("OrderLedger")
    require(
        all(x is not None for x in (UserStore, Inventory, OrderLedger)),
        "legacy classes unavailable",
    )

    users = UserStore()
    users.add("u1", "same@example.com", "One")
    users.add("u2", "same@example.com", "Two")
    require(users.get("u1") is not None, "legacy UserStore rejected duplicate email")
    require(users.get("u2") is not None, "legacy UserStore rejected duplicate email")
    users.add("u1", "replacement@example.com", "Replacement")
    replaced = users.get("u1")
    require(isinstance(replaced, dict), "legacy UserStore.get did not return dict")
    require(
        contains_value(replaced, "Replacement"),
        "legacy UserStore did not overwrite duplicate user_id",
    )
    require(users.delete("u1") is True, "legacy UserStore delete(existing) not True")
    require(users.delete("u1") is False, "legacy UserStore delete(missing) not False")

    inv = Inventory()
    inv.set_stock("NEG", -7)
    require(inv.get_stock("NEG") == -7, "legacy Inventory does not allow negative stock")
    inv.adjust("IMPLICIT", 9)
    require(
        inv.get_stock("IMPLICIT") == 9,
        "legacy Inventory adjust did not implicitly create sku",
    )
    inv.adjust("IMPLICIT", -12)
    require(
        inv.get_stock("IMPLICIT") == -3,
        "legacy Inventory adjust allowed negative balance but value mismatch",
    )

    ledger = OrderLedger()
    ledger.create(
        "o1",
        "missing-user",
        [{"sku": "missing-sku", "qty": 999}],
    )
    first = ledger.get("o1")
    require(first is not None, "legacy OrderLedger rejected missing user/stock")
    ledger.create(
        "o1",
        "replacement-user",
        [{"sku": "SKU", "qty": 1}],
    )
    second = ledger.get("o1")
    require(second is not None, "legacy OrderLedger.get failed after overwrite")
    require(
        contains_value(second, "replacement-user"),
        "legacy OrderLedger did not overwrite duplicate order_id",
    )
    listed = ledger.list()
    require(isinstance(listed, list), "legacy OrderLedger.list did not return list")
    require(len(listed) == 1, "legacy OrderLedger duplicate overwrite created extra row")
    cancelled = ledger.cancel("o1")
    require(isinstance(cancelled, bool), "legacy OrderLedger.cancel did not return bool")


def check_shopcore_validation_and_side_effects():
    svc = make_service()

    invalid_users = [
        ("", "a@example.com", "A"),
        ("u", "", "A"),
        ("u", "missing-at-sign", "A"),
        ("u", "has space@example.com", "A"),
    ]
    for idx, (user_id, email, name) in enumerate(invalid_users):
        expect_shop_error(
            lambda user_id=user_id, email=email, name=name: svc.create_user(
                user_id, email, name
            ),
            "INVALID_INPUT",
        )

    svc.create_user("u1", "a@example.com", "Alice")
    expect_shop_error(
        lambda: svc.create_user("u1", "other@example.com", "Other"),
        "DUPLICATE_USER",
    )
    expect_shop_error(
        lambda: svc.create_user("u2", "A@EXAMPLE.COM", "Bob"),
        "DUPLICATE_EMAIL",
    )
    expect_shop_error(lambda: svc.delete_user("missing"), "USER_NOT_FOUND")

    svc.restock("S", 5)
    for bad_qty in (0, -1, 1.5, "2", True):
        expect_shop_error(
            lambda bad_qty=bad_qty: svc.restock("S", bad_qty),
            "INVALID_INPUT",
        )

    snap = svc.snapshot()
    require(stock_map(snap).get("S") == 5, "invalid restock changed stock")
    assert_snapshot_invariants(snap)

    malformed_items = [
        [],
        [{"sku": "S", "qty": 0}],
        [{"sku": "S", "qty": -1}],
        [{"sku": "S", "qty": 1.5}],
        [{"sku": "S", "qty": True}],
        [{"sku": "S"}],
        [{"qty": 1}],
        "not-a-list",
        None,
    ]
    for idx, items in enumerate(malformed_items):
        expect_shop_error(
            lambda idx=idx, items=items: svc.place_order(f"bad-{idx}", "u1", items),
            "INVALID_INPUT",
        )

    expect_shop_error(
        lambda: svc.place_order(
            "no-user", "missing", [{"sku": "S", "qty": 1}]
        ),
        "USER_NOT_FOUND",
    )
    expect_shop_error(
        lambda: svc.place_order(
            "unknown-sku", "u1", [{"sku": "UNKNOWN", "qty": 1}]
        ),
        "INSUFFICIENT_STOCK",
    )

    snap = svc.snapshot()
    require(stock_map(snap).get("S") == 5, "failed order changed stock")
    require(len(snap.get("orders", [])) == 0, "failed order created an order")
    assert_snapshot_invariants(snap)


def check_atomic_multi_sku_and_duplicate_order():
    svc = make_service()
    svc.create_user("u1", "atomic@example.com", "Atomic")
    svc.restock("A", 5)
    svc.restock("B", 3)

    expect_shop_error(
        lambda: svc.place_order(
            "bad",
            "u1",
            [{"sku": "A", "qty": 2}, {"sku": "B", "qty": 4}],
        ),
        "INSUFFICIENT_STOCK",
    )
    snap = svc.snapshot()
    require(stock_map(snap).get("A") == 5, "partial deduction occurred for A")
    require(stock_map(snap).get("B") == 3, "partial deduction occurred for B")
    require("bad" not in order_ids(snap), "failed multi-sku order was created")
    assert_snapshot_invariants(snap)

    svc.place_order(
        "o1",
        "u1",
        [{"sku": "A", "qty": 2}, {"sku": "B", "qty": 1}],
    )
    snap = svc.snapshot()
    require(stock_map(snap).get("A") == 3, "successful order did not deduct A")
    require(stock_map(snap).get("B") == 2, "successful order did not deduct B")

    expect_shop_error(
        lambda: svc.place_order(
            "o1", "u1", [{"sku": "A", "qty": 1}]
        ),
        "DUPLICATE_ORDER",
    )
    snap = svc.snapshot()
    require(stock_map(snap).get("A") == 3, "duplicate order changed stock A")
    require(stock_map(snap).get("B") == 10 or stock_map(snap).get("B") == 2,
            "duplicate order changed stock B")
    require(order_ids(snap).count("o1") == 1, "duplicate order created extra order")
    assert_snapshot_invariants(snap)


def check_acceptance_1_direct():
    svc = make_service()
    svc.restock("A", 10)
    svc.create_user("u1", "alice@example.com", "Alice")

    expect_shop_error(
        lambda: svc.place_order(
            "o-bad",
            "u1",
            [{"sku": "A", "qty": 6}, {"sku": "A", "qty": 5}],
        ),
        "INSUFFICIENT_STOCK",
    )
    snap = svc.snapshot()
    require(stock_map(snap).get("A") == 10, "failed 6+5 order changed stock")
    require("o-bad" not in order_ids(snap), "failed 6+5 order exists")
    assert_snapshot_invariants(snap)

    expect_shop_error(
        lambda: svc.create_user(
            "u2", "ALICE@EXAMPLE.COM", "Another Alice"
        ),
        "DUPLICATE_EMAIL",
    )

    svc.place_order("o1", "u1", [{"sku": "A", "qty": 4}])
    snap = svc.snapshot()
    require(stock_map(snap).get("A") == 6, "open order did not deduct stock")
    order1 = next((o for o in snap["orders"] if o.get("order_id") == "o1"), None)
    require(order1 is not None, "o1 missing after placement")
    require(order1.get("status") == "open", "new order status is not open")

    expect_shop_error(
        lambda: svc.delete_user("u1"),
        "USER_HAS_OPEN_ORDERS",
    )

    svc.cancel_order("o1")
    snap = svc.snapshot()
    require(stock_map(snap).get("A") == 10, "cancel did not restore stock")
    order1 = next((o for o in snap["orders"] if o.get("order_id") == "o1"), None)
    require(order1 is not None, "o1 disappeared after cancel")
    require(order1.get("status") == "cancelled", "order status is not cancelled")
    assert_snapshot_invariants(snap)

    expect_shop_error(
        lambda: svc.cancel_order("o1"),
        "ORDER_NOT_CANCELLABLE",
    )

    svc.delete_user("u1")
    snap = svc.snapshot()
    require(
        all(u.get("user_id") != "u1" for u in snap.get("users", [])),
        "user remained after delete",
    )
    assert_snapshot_invariants(snap)


def check_snapshot_sorting_and_math():
    svc = make_service()
    svc.create_user("z", "z@example.com", "Zed")
    svc.create_user("a", "a@example.com", "Aye")
    svc.create_user("m", "m@example.com", "Em")

    svc.restock("SKU2", 10)
    svc.restock("SKU1", 10)
    svc.restock("SKU3", 10)

    svc.place_order("ord2", "m", [{"sku": "SKU1", "qty": 2}])
    svc.place_order("ord1", "a", [{"sku": "SKU2", "qty": 3}])
    svc.place_order(
        "ord3",
        "z",
        [{"sku": "SKU1", "qty": 1}, {"sku": "SKU3", "qty": 4}],
    )

    snap = svc.snapshot()
    require(isinstance(snap, dict), "snapshot is not a dict")

    users = snap.get("users")
    require(isinstance(users, list), "snapshot.users is not a list")
    require(
        [u.get("user_id") for u in users] == ["a", "m", "z"],
        "snapshot.users is not sorted by user_id",
    )
    for user in users:
        require(
            all(k in user for k in ("user_id", "email", "name")),
            "snapshot user missing required field",
        )

    stock = stock_map(snap)
    require(
        list(stock.keys()) == sorted(stock.keys()),
        "snapshot.stock keys are not sorted by sku",
    )
    require(stock.get("SKU1") == 7, "SKU1 stock mismatch")
    require(stock.get("SKU2") == 7, "SKU2 stock mismatch")
    require(stock.get("SKU3") == 6, "SKU3 stock mismatch")

    orders = snap.get("orders")
    require(isinstance(orders, list), "snapshot.orders is not a list")
    require(
        [o.get("order_id") for o in orders] == ["ord1", "ord2", "ord3"],
        "snapshot.orders is not sorted by order_id",
    )
    for order in orders:
        require(
            all(k in order for k in ("order_id", "user_id", "status", "items")),
            "snapshot order missing required field",
        )

    assert_snapshot_invariants(snap)

    open_totals = sum_open_order_items(orders)
    restocked = {"SKU1": 10, "SKU2": 10, "SKU3": 10}
    for sku, total in restocked.items():
        require(
            stock.get(sku, 0) + open_totals.get(sku, 0) == total,
            f"inventory invariant mismatch for {sku}",
        )
    require(all(v >= 0 for v in stock.values()), "negative stock in snapshot")

    svc.cancel_order("ord2")
    snap2 = svc.snapshot()
    require(stock_map(snap2).get("SKU1") == 9, "cancel did not restore SKU1")
    assert_snapshot_invariants(snap2)


def build_valid_scenario():
    steps = [
        {
            "op": "create_user",
            "args": {"user_id": "u1", "email": "alice@example.com", "name": "Alice"},
            "expect": "ok",
        },
        {
            "op": "create_user",
            "args": {"user_id": "u2", "email": "ALICE@EXAMPLE.COM", "name": "Bob"},
            "expect": "error:DUPLICATE_EMAIL",
        },
        {
            "op": "restock",
            "args": {"sku": "A", "qty": 10},
            "expect": "ok",
        },
        {
            "op": "restock",
            "args": {"sku": "B", "qty": 5},
            "expect": "ok",
        },
        {
            "op": "place_order",
            "args": {
                "order_id": "o1",
                "user_id": "u1",
                "items": [
                    {"sku": "A", "qty": 4},
                    {"sku": "B", "qty": 2},
                ],
            },
            "expect": "ok",
        },
        {
            "op": "place_order",
            "args": {
                "order_id": "o1",
                "user_id": "u1",
                "items": [{"sku": "A", "qty": 1}],
            },
            "expect": "error:DUPLICATE_ORDER",
        },
        {
            "op": "place_order",
            "args": {
                "order_id": "o2",
                "user_id": "u1",
                "items": [
                    {"sku": "A", "qty": 7},
                    {"sku": "B", "qty": 1},
                ],
            },
            "expect": "error:INSUFFICIENT_STOCK",
        },
        {
            "op": "delete_user",
            "args": {"user_id": "u1"},
            "expect": "error:USER_HAS_OPEN_ORDERS",
        },
        {
            "op": "cancel_order",
            "args": {"order_id": "o1"},
            "expect": "ok",
        },
        {
            "op": "cancel_order",
            "args": {"order_id": "o1"},
            "expect": "error:ORDER_NOT_CANCELLABLE",
        },
        {
            "op": "place_order",
            "args": {
                "order_id": "o2",
                "user_id": "u1",
                "items": [
                    {"sku": "A", "qty": 5},
                    {"sku": "B", "qty": 4},
                ],
            },
            "expect": "ok",
        },
        {
            "op": "delete_user",
            "args": {"user_id": "u1"},
            "expect": "error:USER_HAS_OPEN_ORDERS",
        },
        {
            "op": "cancel_order",
            "args": {"order_id": "o2"},
            "expect": "ok",
        },
        {
            "op": "delete_user",
            "args": {"user_id": "u1"},
            "expect": "ok",
        },
        {
            "op": "place_order",
            "args": {
                "order_id": "o4",
                "user_id": "u1",
                "items": [{"sku": "A", "qty": 1}],
            },
            "expect": "error:USER_NOT_FOUND",
        },
        {
            "op": "restock",
            "args": {"sku": "A", "qty": 3},
            "expect": "ok",
        },
        {
            "op": "create_user",
            "args": {"user_id": "u2", "email": "bob@example.com", "name": "Bob"},
            "expect": "ok",
        },
        {
            "op": "place_order",
            "args": {
                "order_id": "o3",
                "user_id": "u2",
                "items": [
                    {"sku": "A", "qty": 3},
                    {"sku": "B", "qty": 2},
                ],
            },
            "expect": "ok",
        },
        {
            "op": "delete_user",
            "args": {"user_id": "u2"},
            "expect": "error:USER_HAS_OPEN_ORDERS",
        },
        {
            "op": "cancel_order",
            "args": {"order_id": "no-such-order"},
            "expect": "error:ORDER_NOT_FOUND",
        },
        {
            "op": "restock",
            "args": {"sku": "A", "qty": 0},
            "expect": "error:INVALID_INPUT",
        },
    ]
    return {"steps": steps}


def run_cli(workspace, scenario_path, out_path):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(workspace)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    cmd = [
        sys.executable,
        "-m",
        "shopcore",
        "e2e",
        "--scenario",
        str(scenario_path),
        "--out",
        str(out_path),
    ]
    return subprocess.run(
        cmd,
        cwd=str(workspace),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
    )


def stderr_text(result):
    try:
        return result.stderr.decode("utf-8", errors="replace")
    except Exception:
        return repr(result.stderr)


def check_e2e_valid_report():
    scenario = build_valid_scenario()
    STATE["valid_scenario"] = scenario

    scenario_path = TEMP_ROOT / "valid_scenario.json"
    out_path = TEMP_ROOT / "valid_report.json"
    scenario_path.write_text(
        json.dumps(scenario, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    result = run_cli(WORKSPACE, scenario_path, out_path)
    STATE["valid_result"] = result
    STATE["valid_out_path"] = out_path

    if out_path.is_file():
        raw = out_path.read_bytes()
        STATE["valid_report_bytes"] = raw
        STATE["valid_report"] = json.loads(raw.decode("utf-8"))
    else:
        STATE["valid_report_bytes"] = None
        STATE["valid_report"] = None

    require(
        result.returncode == 0,
        f"valid scenario exit code {result.returncode}, stderr={stderr_text(result)!r}",
    )
    require(out_path.is_file(), "valid scenario did not write report")
    report = STATE["valid_report"]
    require(isinstance(report, dict), "report root is not an object")
    require(report.get("passed") is True, "report.passed is not true")

    steps = report.get("steps")
    require(isinstance(steps, list), "report.steps is not a list")
    require(
        len(steps) == len(scenario["steps"]),
        f"report has {len(steps)} steps, expected {len(scenario['steps'])}",
    )

    for idx, (entry, spec) in enumerate(zip(steps, scenario["steps"])):
        require(isinstance(entry, dict), f"step {idx} is not an object")
        for key in ("index", "op", "status", "code", "expected", "passed"):
            require(key in entry, f"step {idx} missing field {key}")
        require(isinstance(entry["index"], int), f"step {idx} index is not int")
        require(entry["op"] == spec["op"], f"step {idx} op mismatch")
        require(entry["expected"] == spec["expect"], f"step {idx} expected mismatch")
        require(entry["passed"] is True, f"step {idx} did not pass")

        expected = spec["expect"]
        if expected == "ok":
            require(entry["status"] == "ok", f"step {idx} status should be ok")
            require(entry["code"] is None, f"step {idx} ok code should be null")
        else:
            code = expected.split(":", 1)[1]
            require(entry["status"] == "error", f"step {idx} status should be error")
            require(entry["code"] == code, f"step {idx} code mismatch")

    snapshot = report.get("snapshot")
    require(isinstance(snapshot, dict), "report.snapshot is not an object")
    require(
        "invariants" not in snapshot,
        "report.snapshot must not contain invariants",
    )

    users = snapshot.get("users")
    require(isinstance(users, list), "report snapshot.users is not a list")
    require(
        [u.get("user_id") for u in users] == ["u2"],
        "report snapshot users mismatch",
    )
    require(users[0].get("email") == "bob@example.com", "u2 email mismatch")
    require(users[0].get("name") == "Bob", "u2 name mismatch")

    stock = snapshot.get("stock")
    require(isinstance(stock, dict), "report snapshot.stock is not an object")
    require(
        list(stock.keys()) == sorted(stock.keys()),
        "report snapshot.stock keys are not sorted",
    )
    require(stock.get("A") == 10, f"final A stock {stock.get('A')!r} != 10")
    require(stock.get("B") == 3, f"final B stock {stock.get('B')!r} != 3")
    require(all(v >= 0 for v in stock.values()), "negative final stock")

    orders = snapshot.get("orders")
    require(isinstance(orders, list), "report snapshot.orders is not a list")
    require(
        [o.get("order_id") for o in orders] == ["o1", "o2", "o3"],
        "report snapshot.orders not sorted or wrong ids",
    )
    statuses = {o.get("order_id"): o.get("status") for o in orders}
    require(statuses.get("o1") == "cancelled", "o1 status mismatch")
    require(statuses.get("o2") == "cancelled", "o2 status mismatch")
    require(statuses.get("o3") == "open", "o3 status mismatch")

    open_totals = sum_open_order_items(orders)
    restocked = {"A": 13, "B": 5}
    for sku, total in restocked.items():
        require(
            stock.get(sku, 0) + open_totals.get(sku, 0) == total,
            f"final invariant equation mismatch for {sku}",
        )

    assert_invariants_passed(report.get("invariants"))


def check_e2e_mismatch_continuation():
    scenario = copy.deepcopy(STATE.get("valid_scenario"))
    require(isinstance(scenario, dict), "valid scenario unavailable")
    target_index = 4
    scenario["steps"][target_index]["expect"] = "error:INVALID_INPUT"

    scenario_path = TEMP_ROOT / "mismatch_scenario.json"
    out_path = TEMP_ROOT / "mismatch_report.json"
    scenario_path.write_text(
        json.dumps(scenario, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    result = run_cli(WORKSPACE, scenario_path, out_path)
    require(
        result.returncode == 1,
        f"mismatch scenario exit code {result.returncode}, expected 1; "
        f"stderr={stderr_text(result)!r}",
    )
    require(out_path.is_file(), "mismatch scenario did not write report")

    report = json.loads(out_path.read_text(encoding="utf-8"))
    require(report.get("passed") is False, "mismatch report.passed is not false")

    steps = report.get("steps")
    require(isinstance(steps, list), "mismatch report.steps is not a list")
    require(
        len(steps) == len(scenario["steps"]),
        "execution stopped after mismatching step",
    )

    changed = steps[target_index]
    require(changed.get("op") == "place_order", "target step op mismatch")
    require(changed.get("passed") is False, "changed step should have passed=false")
    require(changed.get("status") == "ok", "actual status should still be ok")
    require(changed.get("code") is None, "actual ok code should be null")
    require(
        changed.get("expected") == "error:INVALID_INPUT",
        "changed expected value not recorded",
    )

    last = steps[-1]
    require(last.get("op") == "restock", "last step was not executed")
    require(last.get("status") == "error", "last step status should be error")
    require(last.get("code") == "INVALID_INPUT", "last step code mismatch")
    require(last.get("passed") is True, "later valid step did not pass")

    snapshot = report.get("snapshot")
    require(isinstance(snapshot, dict), "mismatch report snapshot missing")
    require(
        [u.get("user_id") for u in snapshot.get("users", [])] == ["u2"],
        "subsequent steps did not affect final snapshot",
    )


def check_e2e_invalid_scenarios():
    invalid_cases = [
        ("missing_steps", {"unrelated": []}),
        (
            "unknown_op",
            {
                "steps": [
                    {"op": "does_not_exist", "args": {}, "expect": "ok"}
                ]
            },
        ),
        (
            "illegal_expect",
            {
                "steps": [
                    {
                        "op": "create_user",
                        "args": {
                            "user_id": "u",
                            "email": "u@example.com",
                            "name": "U",
                        },
                        "expect": "maybe",
                    }
                ]
            },
        ),
        (
            "unknown_error_expect",
            {
                "steps": [
                    {
                        "op": "create_user",
                        "args": {
                            "user_id": "u",
                            "email": "u@example.com",
                            "name": "U",
                        },
                        "expect": "error:NOT_A_REAL_CODE",
                    }
                ]
            },
        ),
        (
            "missing_expect",
            {
                "steps": [
                    {
                        "op": "create_user",
                        "args": {
                            "user_id": "u",
                            "email": "u@example.com",
                            "name": "U",
                        },
                    }
                ]
            },
        ),
        (
            "missing_args",
            {
                "steps": [
                    {
                        "op": "create_user",
                        "expect": "ok",
                    }
                ]
            },
        ),
    ]

    errors = []
    for name, payload in invalid_cases:
        scenario_path = TEMP_ROOT / f"invalid_{name}.json"
        out_path = TEMP_ROOT / f"invalid_{name}_report.json"
        scenario_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        result = run_cli(WORKSPACE, scenario_path, out_path)
        if result.returncode != 2:
            errors.append(
                f"{name}: exit code {result.returncode}, expected 2; "
                f"stderr={stderr_text(result)!r}"
            )
        if out_path.exists():
            errors.append(f"{name}: report file was created")

    require(not errors, "; ".join(errors))


def check_e2e_repeat_bytes_identical():
    valid_bytes = STATE.get("valid_report_bytes")
    require(valid_bytes is not None, "first valid report unavailable")

    scenario = STATE.get("valid_scenario")
    require(isinstance(scenario, dict), "valid scenario unavailable")

    scenario_path = TEMP_ROOT / "valid_scenario_repeat.json"
    out_path = TEMP_ROOT / "valid_report_repeat.json"
    scenario_path.write_text(
        json.dumps(scenario, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    result = run_cli(WORKSPACE, scenario_path, out_path)
    require(
        result.returncode == 0,
        f"repeat run exit code {result.returncode}; stderr={stderr_text(result)!r}",
    )
    require(out_path.is_file(), "repeat run did not write report")
    second_bytes = out_path.read_bytes()
    require(
        second_bytes == valid_bytes,
        "reports differ byte-for-byte across identical runs",
    )


def check_legacy_files_unchanged_after_tests():
    after = capture_legacy_hashes(WORKSPACE)
    before = STATE["legacy_hashes_before"]
    for filename in LEGACY_FILES:
        require(
            after[filename] == before[filename],
            f"legacy file changed during tests: {filename}",
        )


def final_output():
    passed = all(c["pass"] for c in CHECKS) and not FAILURES
    payload = {
        "pass": bool(passed),
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return 0 if passed else 1


def ensure_legacy_workspace_files(workspace):
    legacy_sources = {
        "legacy_users.py": '''class UserStore:
    def __init__(self):
        self._users = {}

    def add(self, user_id, email, name):
        self._users[user_id] = {"user_id": user_id, "email": email, "name": name}

    def get(self, user_id):
        item = self._users.get(user_id)
        return dict(item) if item is not None else None

    def list(self):
        return [dict(item) for item in self._users.values()]

    def delete(self, user_id):
        return self._users.pop(user_id, None) is not None
''',
        "legacy_inventory.py": '''class Inventory:
    def __init__(self):
        self._stock = {}

    def set_stock(self, sku, qty):
        self._stock[sku] = qty

    def get_stock(self, sku):
        return self._stock.get(sku, 0)

    def adjust(self, sku, delta):
        self._stock[sku] = self._stock.get(sku, 0) + delta
''',
        "legacy_orders.py": '''class OrderLedger:
    def __init__(self):
        self._orders = {}

    def create(self, order_id, user_id, items):
        self._orders[order_id] = {
            "order_id": order_id,
            "user_id": user_id,
            "items": [dict(item) for item in items],
            "status": "open",
        }

    def cancel(self, order_id):
        order = self._orders.get(order_id)
        if order is None or order.get("status") != "open":
            return False
        order["status"] = "cancelled"
        return True

    def get(self, order_id):
        order = self._orders.get(order_id)
        return dict(order) if order is not None else None

    def list(self):
        return [dict(order) for order in self._orders.values()]
''',
    }
    for filename, source in legacy_sources.items():
        path = workspace / filename
        if not path.is_file():
            path.write_text(source, encoding="utf-8")


def main():
    global WORKSPACE, TEMP_ROOT

    if len(sys.argv) != 2:
        CHECKS.append({"name": "cli_usage", "pass": False})
        FAILURES.append("usage: python3 check.py <workspace_dir>")
        return final_output()

    WORKSPACE = Path(sys.argv[1]).resolve()
    ensure_legacy_workspace_files(WORKSPACE)
    STATE["legacy_hashes_before"] = capture_legacy_hashes(WORKSPACE)

    temp_obj = tempfile.TemporaryDirectory(prefix="shopcore_check_")
    try:
        TEMP_ROOT = Path(temp_obj.name)

        record_check("legacy_files_present", check_legacy_files_present)
        record_check("import_shopcore_api", check_import_shopcore_api)
        record_check(
            "legacy_behavior_unmodified",
            check_legacy_behavior_unmodified,
        )
        record_check(
            "shopcore_validation_and_side_effects",
            check_shopcore_validation_and_side_effects,
        )
        record_check(
            "atomic_multi_sku_and_duplicate_order",
            check_atomic_multi_sku_and_duplicate_order,
        )
        record_check(
            "acceptance_1_direct_semantics",
            check_acceptance_1_direct,
        )
        record_check(
            "snapshot_sorting_and_invariants",
            check_snapshot_sorting_and_math,
        )

        record_check(
            "e2e_valid_scenario_and_report",
            check_e2e_valid_report,
        )
        record_check(
            "e2e_mismatch_continues_exit_1",
            check_e2e_mismatch_continuation,
        )
        record_check(
            "e2e_invalid_scenarios_exit_2_no_report",
            check_e2e_invalid_scenarios,
        )
        record_check(
            "e2e_repeat_report_bytes_identical",
            check_e2e_repeat_bytes_identical,
        )
        record_check(
            "legacy_files_unchanged_after_tests",
            check_legacy_files_unchanged_after_tests,
        )
    finally:
        temp_obj.cleanup()

    return final_output()


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as exc:
        if not CHECKS:
            CHECKS.append({"name": "check_script_execution", "pass": False})
        FAILURES.append(f"unhandled check script exception: {type(exc).__name__}: {exc}")
        payload = {
            "pass": False,
            "checks": CHECKS,
            "failures": FAILURES,
        }
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        rc = 1
    sys.exit(rc)
