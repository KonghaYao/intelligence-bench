from .common import (
    DependencyCycleError,
    PlanValidationError,
    RequestError,
    is_int,
)
from .planner import ensure_acyclic
from .request import ALLOWED_KINDS, parse_request


BRIDGE_PREFIX = "bridge:"


def _fail(message):
    raise PlanValidationError(message)


def _check_item(item, version, all_ids, positions):
    if not isinstance(item, dict):
        _fail(f"release {version} contains a non-object item")
    for field in ("id", "kind", "cost", "depends_on"):
        if field not in item:
            _fail(f"release {version} item is missing field {field!r}")

    item_id = item["id"]
    if not isinstance(item_id, str) or not item_id:
        _fail(f"release {version} contains an item with an invalid id")
    if item_id in all_ids:
        _fail(f"item id {item_id!r} appears more than once")
    all_ids.add(item_id)
    positions[item_id] = version

    kind = item["kind"]
    if kind not in ALLOWED_KINDS and kind != "bridge":
        _fail(f"item {item_id!r} has invalid kind {kind!r}")

    cost = item["cost"]
    if not is_int(cost):
        _fail(f"item {item_id!r} has a non-integer cost")
    if kind == "bridge":
        if cost != 0:
            _fail(f"bridge item {item_id!r} must have cost 0")
    else:
        if cost < 1 or cost > 4:
            _fail(f"item {item_id!r} has cost outside 1..4")

    depends_on = item["depends_on"]
    if not isinstance(depends_on, list):
        _fail(f"item {item_id!r} depends_on must be an array")
    for dep in depends_on:
        if not isinstance(dep, str) or not dep:
            _fail(f"item {item_id!r} contains an invalid dependency id")


def _check_dependencies_without_metadata(
    current_version,
    change_positions,
    positions,
    items_by_id,
):
    bridge_ids = []

    for item_id, version in positions.items():
        item = items_by_id[item_id]
        depends_on = item["depends_on"]

        if item["kind"] == "bridge":
            bridge_ids.append(item_id)
            if not item_id.startswith(BRIDGE_PREFIX) or len(item_id) <= len(BRIDGE_PREFIX):
                _fail(f"bridge item {item_id!r} has an invalid id")
            target_id = item_id[len(BRIDGE_PREFIX):]
            if target_id not in change_positions:
                _fail(f"bridge item {item_id!r} has no target change")
            target_version = change_positions[target_id]
            if target_version != version + 1:
                _fail(f"bridge item {item_id!r} is not immediately before its change")
            if target_version < current_version + 2:
                _fail(f"bridge item {item_id!r} is too early for a breaking change")
            if not depends_on:
                _fail(f"bridge item {item_id!r} has an empty depends_on")
            for dep in depends_on:
                if dep not in change_positions:
                    _fail(f"bridge item {item_id!r} depends on unknown change {dep!r}")
                if change_positions[dep] >= version:
                    _fail(
                        f"bridge item {item_id!r} dependency {dep!r} is not early enough"
                    )
        else:
            for dep in depends_on:
                if dep not in change_positions:
                    _fail(f"item {item_id!r} depends on unknown change {dep!r}")
                if change_positions[dep] >= version:
                    _fail(f"item {item_id!r} has dependency {dep!r} not scheduled earlier")


def validate_plan_obj(plan):
    if not isinstance(plan, dict):
        _fail("plan must be a JSON object")

    for field in ("current_version", "target_version", "releases", "summary"):
        if field not in plan:
            _fail(f"plan is missing field {field!r}")

    current_version = plan["current_version"]
    target_version = plan["target_version"]

    if not is_int(current_version) or current_version <= 0:
        _fail("current_version must be a positive integer")
    if not is_int(target_version) or target_version <= current_version:
        _fail("target_version must be greater than current_version")

    releases = plan["releases"]
    if not isinstance(releases, list):
        _fail("releases must be an array")

    expected_count = target_version - current_version
    if len(releases) != expected_count:
        _fail("releases do not cover every version exactly once")

    all_ids = set()
    positions = {}
    items_by_id = {}
    change_positions = {}
    bridge_items = []
    release_by_version = {}

    for index, release in enumerate(releases):
        if not isinstance(release, dict):
            _fail("each release must be an object")
        for field in ("version", "items", "used_capacity", "rollback_checkpoint"):
            if field not in release:
                _fail("release is missing a required field")

        expected_version = current_version + 1 + index
        version = release["version"]
        if not is_int(version) or version != expected_version:
            _fail("releases must be contiguous and sorted by version")

        checkpoint = release["rollback_checkpoint"]
        if checkpoint != f"cp-v{version}":
            _fail(f"release {version} has an invalid rollback_checkpoint")

        items = release["items"]
        if not isinstance(items, list):
            _fail(f"release {version} items must be an array")

        used_capacity = release["used_capacity"]
        if not is_int(used_capacity) or used_capacity < 0:
            _fail(f"release {version} has an invalid used_capacity")

        calculated_used = 0
        for item in items:
            _check_item(item, version, all_ids, positions)
            item_id = item["id"]
            items_by_id[item_id] = item
            if item["kind"] == "bridge":
                bridge_items.append(item_id)
            else:
                if item_id in change_positions:
                    _fail(f"change {item_id!r} appears more than once")
                change_positions[item_id] = version
                calculated_used += item["cost"]

        if used_capacity != calculated_used:
            _fail(f"release {version} used_capacity does not match its items")

        release_by_version[version] = release

    if not change_positions:
        _fail("plan contains no change items")

    has_metadata = "request" in plan

    if has_metadata:
        try:
            parsed_request = parse_request(plan["request"])
            ensure_acyclic(parsed_request)
        except (RequestError, DependencyCycleError) as exc:
            _fail(f"embedded request is invalid: {exc}")

        if parsed_request["current_version"] != current_version:
            _fail("embedded request current_version does not match plan")
        if parsed_request["target_version"] != target_version:
            _fail("embedded request target_version does not match plan")

        release_capacity = parsed_request["release_capacity"]
        expected_changes = {
            change["id"]: change for change in parsed_request["changes"]
        }

        if set(change_positions) != set(expected_changes):
            _fail("scheduled changes do not match the embedded request")

        for release in releases:
            if release["used_capacity"] > release_capacity:
                _fail(f"release {release['version']} exceeds release_capacity")

        for change_id, change in expected_changes.items():
            version = change_positions[change_id]
            item = items_by_id[change_id]

            effective_low = max(change["window"][0], current_version + 1)
            effective_high = change["window"][1]
            if version < effective_low or version > effective_high:
                _fail(f"change {change_id!r} is outside its window")

            if item["kind"] != change["kind"]:
                _fail(f"change {change_id!r} kind does not match request")
            if item["cost"] != change["cost"]:
                _fail(f"change {change_id!r} cost does not match request")

            item_deps = item["depends_on"]
            item_dep_set = set(item_deps)
            for required in change["requires"]:
                if required not in item_dep_set:
                    _fail(f"change {change_id!r} is missing required dependency {required!r}")

            for dep in item_deps:
                if dep not in change_positions:
                    _fail(f"change {change_id!r} depends on unknown change {dep!r}")
                if change_positions[dep] >= version:
                    _fail(f"change {change_id!r} dependency {dep!r} is not earlier")

            if change["breaking"]:
                if version < current_version + 2:
                    _fail(f"breaking change {change_id!r} is scheduled too early")
                replacement = change["replacement"]
                if change_positions[replacement] > version - 2:
                    _fail(
                        f"breaking change {change_id!r} replacement is not early enough"
                    )

        expected_bridge_ids = set()
        for change_id, change in expected_changes.items():
            if not change["breaking"]:
                continue
            version = change_positions[change_id]
            bridge_id = f"bridge:{change_id}"
            expected_bridge_ids.add(bridge_id)

            if bridge_id not in items_by_id:
                _fail(f"missing bridge item {bridge_id!r}")

            bridge = items_by_id[bridge_id]
            bridge_version = positions[bridge_id]
            if bridge["kind"] != "bridge":
                _fail(f"item {bridge_id!r} must have kind bridge")
            if bridge_version != version - 1:
                _fail(f"bridge item {bridge_id!r} is in the wrong release")
            if change["replacement"] not in bridge["depends_on"]:
                _fail(f"bridge item {bridge_id!r} is missing its replacement dependency")

        actual_bridge_ids = set(bridge_items)
        if actual_bridge_ids != expected_bridge_ids:
            _fail("plan contains missing or unexpected bridge items")

        for bridge_id in bridge_items:
            bridge = items_by_id[bridge_id]
            bridge_version = positions[bridge_id]
            for dep in bridge["depends_on"]:
                if dep not in change_positions:
                    _fail(f"bridge item {bridge_id!r} depends on unknown change {dep!r}")
                if change_positions[dep] >= bridge_version:
                    _fail(f"bridge item {bridge_id!r} dependency is not early enough")

    else:
        _check_dependencies_without_metadata(
            current_version,
            change_positions,
            positions,
            items_by_id,
        )

    summary = plan["summary"]
    if not isinstance(summary, dict):
        _fail("summary must be an object")
    if "total_cost" not in summary or "latest_change_version" not in summary:
        _fail("summary is missing required fields")

    total_cost = sum(
        items_by_id[item_id]["cost"] for item_id in change_positions
    )
    latest_change_version = max(change_positions.values())

    if not is_int(summary["total_cost"]) or summary["total_cost"] != total_cost:
        _fail("summary.total_cost does not match the plan")
    if (
        not is_int(summary["latest_change_version"])
        or summary["latest_change_version"] != latest_change_version
    ):
        _fail("summary.latest_change_version does not match the plan")

    return True
