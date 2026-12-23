from .errors import PlanValidationError, ProtoEvolveError
from .model import validate_inputs


def _is_int(value):
    return type(value) is int


def _fail(message):
    raise PlanValidationError(message)


def _require_integer_list(value, name):
    if not isinstance(value, list):
        _fail(name + " must be an array")
    result = []
    for item in value:
        if not _is_int(item):
            _fail(name + " must contain only integers")
        result.append(item)
    if len(set(result)) != len(result):
        _fail(name + " contains duplicate values")
    if result != sorted(result):
        _fail(name + " must be sorted ascending")
    return result


def validate_plan_data(plan):
    if not isinstance(plan, dict):
        _fail("plan must be a JSON object")
    metadata = plan.get("metadata")
    if not isinstance(metadata, dict):
        _fail("plan is missing metadata required for validation")

    try:
        normalized = validate_inputs(
            metadata.get("protocols"),
            metadata.get("fleet"),
            metadata.get("policy"),
        )
    except ProtoEvolveError as error:
        _fail("invalid plan metadata: " + error.message)

    protocols = normalized["protocols"]
    clients = normalized["clients"]
    policy = normalized["policy"]
    target_version = policy["target_version"]
    max_upgrades = policy["max_upgrades_per_window"]
    max_downgrades = policy["max_downgrades_per_window"]
    known_versions = set(protocols.keys())

    for client in clients:
        if not client["upgradable"] and client["version"] > target_version:
            _fail("non-upgradable client " + client["id"] + " exceeds target_version")

    windows = plan.get("windows")
    if not isinstance(windows, list):
        _fail("windows must be an array")
    if len(windows) != policy["windows"]:
        _fail("window count does not match policy")

    current = {client["id"]: client["version"] for client in clients}
    initial = dict(current)
    client_map = {client["id"]: client for client in clients}

    previous_supported = set(initial.values())
    quiet_counts = {version: 0 for version in previous_supported}

    for expected_window, window_obj in enumerate(windows, start=1):
        if not isinstance(window_obj, dict):
            _fail("window entry must be an object")
        window_number = window_obj.get("window")
        if not _is_int(window_number) or window_number != expected_window:
            _fail("window numbers must be consecutive starting at 1")
        checkpoint = window_obj.get("checkpoint")
        expected_checkpoint = "rollout-w" + str(expected_window)
        if checkpoint != expected_checkpoint:
            _fail("invalid checkpoint for window " + str(expected_window))

        upgrades = window_obj.get("upgrades")
        if not isinstance(upgrades, list):
            _fail("upgrades must be an array in window " + str(expected_window))

        client_order = []
        seen_clients = set()
        before_versions = set(current.values())
        reached_versions = set()
        upgrade_count = 0
        downgrade_count = 0

        for upgrade in upgrades:
            if not isinstance(upgrade, dict):
                _fail("upgrade entry must be an object")
            if "client" not in upgrade or "from" not in upgrade or "to" not in upgrade:
                _fail("upgrade entry is missing required fields")
            client_id = upgrade.get("client")
            from_version = upgrade.get("from")
            to_version = upgrade.get("to")
            if not isinstance(client_id, str) or client_id not in client_map:
                _fail("upgrade references unknown client")
            if client_id in seen_clients:
                _fail("client " + client_id + " appears more than once in one window")
            seen_clients.add(client_id)
            client_order.append(client_id)
            if not _is_int(from_version) or not _is_int(to_version):
                _fail("upgrade from/to versions must be integers")
            if from_version not in known_versions or to_version not in known_versions:
                _fail("upgrade references unknown protocol version")
            if from_version == to_version:
                _fail("upgrade must change the protocol version")
            if current[client_id] != from_version:
                _fail("client " + client_id + " version does not match from value")
            if not client_map[client_id]["upgradable"]:
                _fail("non-upgradable client " + client_id + " was changed")
            if to_version > from_version:
                if to_version not in protocols[from_version]["upgrade_to"]:
                    _fail("illegal upgrade edge " + str(from_version) + " -> " + str(to_version))
                upgrade_count += 1
            else:
                if to_version not in protocols[from_version]["rollback_to"]:
                    _fail("illegal rollback edge " + str(from_version) + " -> " + str(to_version))
                downgrade_count += 1
            current[client_id] = to_version
            reached_versions.add(to_version)

        if client_order != sorted(client_order):
            _fail("upgrades must be sorted by client in window " + str(expected_window))
        if upgrade_count > max_upgrades:
            _fail("upgrade capacity exceeded in window " + str(expected_window))
        if downgrade_count > max_downgrades:
            _fail("downgrade capacity exceeded in window " + str(expected_window))

        after_versions = set(current.values())
        used_now = before_versions | after_versions | reached_versions

        for client in clients:
            client_id = client["id"]
            if not client["upgradable"] and current[client_id] != initial[client_id]:
                _fail("non-upgradable client " + client_id + " changed version")

        supported_values = _require_integer_list(
            window_obj.get("supported"),
            "supported in window " + str(expected_window),
        )
        supported_set = set(supported_values)
        for version in supported_values:
            if version not in known_versions:
                _fail("supported contains unknown protocol version " + str(version))

        required_supported = before_versions | after_versions | reached_versions
        for version in sorted(required_supported):
            if version not in supported_set:
                _fail(
                    "supported does not cover protocol version "
                    + str(version)
                    + " in window "
                    + str(expected_window)
                )

        retired_values = _require_integer_list(
            window_obj.get("retired"),
            "retired in window " + str(expected_window),
        )
        retired_set = set(retired_values)
        removed_versions = previous_supported - supported_set
        if retired_set != removed_versions:
            _fail("retired list does not match removed supported versions")

        for version in retired_values:
            if version in used_now:
                _fail("protocol version " + str(version) + " was retired while still in use")
            if quiet_counts.get(version, 0) < 1:
                _fail("protocol version " + str(version) + " was retired without a quiet window")

        new_quiet_counts = {}
        for version in supported_set:
            if version in used_now:
                new_quiet_counts[version] = 0
            else:
                new_quiet_counts[version] = quiet_counts.get(version, 0) + 1
        quiet_counts = new_quiet_counts
        previous_supported = supported_set

        for client in clients:
            if not client["upgradable"]:
                continue
            if expected_window >= client["deadline_window"]:
                if current[client["id"]] != target_version:
                    _fail(
                        "client "
                        + client["id"]
                        + " has not reached target_version by its deadline"
                    )

    for client in clients:
        if client["upgradable"] and current[client["id"]] != target_version:
            _fail("client " + client["id"] + " does not finish at target_version")

    summary = plan.get("summary")
    if not isinstance(summary, dict):
        _fail("summary must be an object")
    if summary.get("target_version") != target_version:
        _fail("summary.target_version does not match policy")
    final_versions = summary.get("final_versions")
    if not isinstance(final_versions, dict):
        _fail("summary.final_versions must be an object")
    expected_final = {client_id: current[client_id] for client_id in sorted(current.keys())}
    if final_versions != expected_final:
        _fail("summary.final_versions does not match replayed final versions")

    return True
