import json
import os
import sys
import tempfile
from collections import defaultdict, deque


class PlanError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class ScheduleError(Exception):
    pass


class CommandError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_string_list(value):
    return isinstance(value, list) and all(
        isinstance(item, str) and item != "" for item in value
    )


def _json_text(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def _atomic_write_json(path, obj):
    text = _json_text(obj)
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".otatrain-", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _read_json_raw(path):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _read_input_json(path):
    try:
        return _read_json_raw(path)
    except Exception as exc:
        raise PlanError("INVALID_INPUT", f"cannot read JSON file {path}: {exc}")


def _read_command_json(path, code):
    try:
        return _read_json_raw(path)
    except Exception as exc:
        raise CommandError(code, f"cannot read JSON file {path}: {exc}")


def _require_input(condition, message):
    if not condition:
        raise PlanError("INVALID_INPUT", message)


def validate_inputs(fleet_raw, firmware_raw, policy_raw):
    _require_input(isinstance(firmware_raw, dict), "firmware root must be an object")
    _require_input(isinstance(fleet_raw, dict), "fleet root must be an object")
    _require_input(isinstance(policy_raw, dict), "policy root must be an object")

    releases_raw = firmware_raw.get("releases")
    _require_input(isinstance(releases_raw, list), "firmware.releases must be an array")

    releases = {}
    for index, item in enumerate(releases_raw):
        _require_input(isinstance(item, dict), f"firmware release {index} must be an object")
        version = item.get("version")
        _require_input(isinstance(version, str) and version != "", "release version must be a non-empty string")
        _require_input(version not in releases, f"duplicate firmware version: {version}")
        upgrade_to = item.get("upgrade_to")
        rollback_to = item.get("rollback_to")
        _require_input(_is_string_list(upgrade_to), f"upgrade_to for {version} must be an array of strings")
        _require_input(_is_string_list(rollback_to), f"rollback_to for {version} must be an array of strings")
        releases[version] = {
            "upgrade_to": list(upgrade_to),
            "rollback_to": list(rollback_to),
        }

    devices_raw = fleet_raw.get("devices")
    _require_input(isinstance(devices_raw, list), "fleet.devices must be an array")
    devices = {}
    for index, item in enumerate(devices_raw):
        _require_input(isinstance(item, dict), f"fleet device {index} must be an object")
        device_id = item.get("id")
        region = item.get("region")
        version = item.get("version")
        target_version = item.get("target_version")
        deadline_window = item.get("deadline_window")
        critical = item.get("critical")
        _require_input(isinstance(device_id, str) and device_id != "", "device id must be a non-empty string")
        _require_input(device_id not in devices, f"duplicate device id: {device_id}")
        _require_input(isinstance(region, str) and region != "", f"region for {device_id} must be a non-empty string")
        _require_input(isinstance(version, str) and version != "", f"version for {device_id} must be a non-empty string")
        _require_input(isinstance(target_version, str) and target_version != "", f"target_version for {device_id} must be a non-empty string")
        _require_input(isinstance(deadline_window, str) and deadline_window != "", f"deadline_window for {device_id} must be a non-empty string")
        _require_input(isinstance(critical, bool), f"critical for {device_id} must be boolean")
        devices[device_id] = {
            "id": device_id,
            "region": region,
            "version": version,
            "target_version": target_version,
            "deadline_window": deadline_window,
            "critical": critical,
        }

    windows = policy_raw.get("windows")
    _require_input(_is_string_list(windows) and len(windows) > 0, "policy.windows must be a non-empty string array")
    _require_input(windows == sorted(windows), "policy.windows must be sorted in ascending order")
    _require_input(len(set(windows)) == len(windows), "policy.windows must not contain duplicates")
    max_upgrades = policy_raw.get("max_upgrades_per_window_per_region")
    _require_input(_is_int(max_upgrades) and max_upgrades > 0, "max_upgrades_per_window_per_region must be a positive integer")
    if "require_rollback_for_critical" in policy_raw:
        require_rollback = policy_raw.get("require_rollback_for_critical")
        _require_input(isinstance(require_rollback, bool), "require_rollback_for_critical must be boolean")
    else:
        require_rollback = True

    all_versions = set(releases.keys())
    for version, item in releases.items():
        for target in item["upgrade_to"]:
            if target not in all_versions:
                raise PlanError("UNKNOWN_VERSION", f"release {version} upgrade_to references unknown version {target}")
        for target in item["rollback_to"]:
            if target not in all_versions:
                raise PlanError("UNKNOWN_VERSION", f"release {version} rollback_to references unknown version {target}")

    for device_id, device in devices.items():
        if device["version"] not in all_versions:
            raise PlanError("UNKNOWN_VERSION", f"device {device_id} references unknown version {device['version']}")
        if device["target_version"] not in all_versions:
            raise PlanError("UNKNOWN_VERSION", f"device {device_id} references unknown target version {device['target_version']}")
        if device["deadline_window"] not in windows:
            raise PlanError("INVALID_INPUT", f"device {device_id} has unknown deadline_window {device['deadline_window']}")

    return {
        "releases": releases,
        "devices": devices,
        "policy": {
            "windows": list(windows),
            "max_upgrades_per_window_per_region": max_upgrades,
            "require_rollback_for_critical": require_rollback,
        },
    }


def load_inputs(fleet_path, firmware_path, policy_path):
    fleet_raw = _read_input_json(fleet_path)
    firmware_raw = _read_input_json(firmware_path)
    policy_raw = _read_input_json(policy_path)
    return validate_inputs(fleet_raw, firmware_raw, policy_raw)


def _shortest_upgrade_path(start, target, releases, protect_critical):
    if start == target:
        return [start]

    queue = deque([start])
    parent = {start: None}
    while queue:
        current = queue.popleft()
        neighbors = sorted(set(releases[current]["upgrade_to"]))
        for nxt in neighbors:
            if protect_critical and current not in releases[nxt]["rollback_to"]:
                continue
            if nxt in parent:
                continue
            parent[nxt] = current
            if nxt == target:
                queue.clear()
                break
            queue.append(nxt)

    if target not in parent:
        return None

    path = []
    node = target
    while node is not None:
        path.append(node)
        node = parent[node]
    path.reverse()
    return path


def _batch_id(window, region, source, target):
    safe_source = source.replace(".", "_")
    safe_target = target.replace(".", "_")
    return f"b-{window}-{region}-{safe_source}-{safe_target}"


def make_plan(data):
    releases = data["releases"]
    devices = data["devices"]
    policy = data["policy"]
    windows = policy["windows"]
    window_index = {name: index for index, name in enumerate(windows)}
    max_per_region = policy["max_upgrades_per_window_per_region"]
    require_rollback = policy["require_rollback_for_critical"]

    paths = {}
    for device_id in sorted(devices):
        device = devices[device_id]
        protect = device["critical"] and require_rollback
        path = _shortest_upgrade_path(
            device["version"],
            device["target_version"],
            releases,
            protect,
        )
        if path is None:
            raise PlanError(
                "UNREACHABLE_VERSION",
                f"device {device_id} cannot reach {device['target_version']} from {device['version']}",
            )
        hops = len(path) - 1
        deadline_index = window_index[device["deadline_window"]]
        if hops > deadline_index + 1:
            raise PlanError(
                "UNREACHABLE_VERSION",
                f"device {device_id} needs {hops} hops but deadline {device['deadline_window']} allows {deadline_index + 1}",
            )
        paths[device_id] = path

    usage = defaultdict(lambda: [0] * len(windows))
    assigned_windows = {}

    ordered_devices = sorted(
        devices.values(),
        key=lambda item: (window_index[item["deadline_window"]], item["id"]),
    )

    for device in ordered_devices:
        device_id = device["id"]
        region = device["region"]
        deadline_index = window_index[device["deadline_window"]]
        needed = len(paths[device_id]) - 1
        selected = []
        for wi in range(deadline_index + 1):
            if usage[region][wi] < max_per_region:
                selected.append(wi)
                usage[region][wi] += 1
                if len(selected) == needed:
                    break
        if len(selected) != needed:
            raise PlanError(
                "INFEASIBLE_SCHEDULE",
                f"capacity in region {region} cannot schedule device {device_id} before {device['deadline_window']}",
            )
        assigned_windows[device_id] = selected

    groups = defaultdict(list)
    for device_id in sorted(devices):
        device = devices[device_id]
        path = paths[device_id]
        slots = assigned_windows[device_id]
        for step_index, wi in enumerate(slots):
            source = path[step_index]
            target = path[step_index + 1]
            key = (wi, device["region"], source, target)
            groups[key].append(device_id)

    batches_by_window = [[] for _ in windows]
    seen_batch_ids = {}
    for (wi, region, source, target), member_ids in groups.items():
        window_name = windows[wi]
        batch_id = _batch_id(window_name, region, source, target)
        if batch_id in seen_batch_ids:
            raise PlanError("INVALID_INPUT", f"batch id collision: {batch_id}")
        seen_batch_ids[batch_id] = True
        eligible = source in releases[target]["rollback_to"]
        if eligible:
            if wi + 1 < len(windows):
                until = windows[wi + 1]
            else:
                until = windows[wi]
        else:
            until = None
        batch = {
            "id": batch_id,
            "window": window_name,
            "region": region,
            "from": source,
            "to": target,
            "devices": sorted(member_ids),
            "rollback_eligible": eligible,
            "rollback_until_window": until,
        }
        batches_by_window[wi].append(batch)

    windows_output = []
    for wi, window_name in enumerate(windows):
        batches = sorted(batches_by_window[wi], key=lambda item: item["id"])
        windows_output.append(
            {
                "window": window_name,
                "batches": batches,
                "checkpoint": "ota-" + window_name,
            }
        )

    devices_output = []
    total_upgrades = 0
    for device_id in sorted(devices):
        path = paths[device_id]
        total_upgrades += len(path) - 1
        devices_output.append(
            {
                "id": device_id,
                "final_version": path[-1],
                "path": list(path),
            }
        )

    firmware_metadata = {}
    for version in sorted(releases):
        firmware_metadata[version] = {
            "upgrade_to": sorted(set(releases[version]["upgrade_to"])),
            "rollback_to": sorted(set(releases[version]["rollback_to"])),
        }

    total_batches = sum(len(item["batches"]) for item in windows_output)
    return {
        "windows": windows_output,
        "devices": devices_output,
        "summary": {
            "total_batches": total_batches,
            "total_upgrades": total_upgrades,
        },
        "firmware": firmware_metadata,
    }


def _sched_require(condition, message):
    if not condition:
        raise ScheduleError(message)


def validate_schedule(schedule, data):
    releases = data["releases"]
    fleet = data["devices"]
    policy = data["policy"]
    policy_windows = policy["windows"]
    window_index = {name: index for index, name in enumerate(policy_windows)}
    max_per_region = policy["max_upgrades_per_window_per_region"]
    require_rollback = policy["require_rollback_for_critical"]

    _sched_require(isinstance(schedule, dict), "schedule root must be an object")
    _sched_require(isinstance(schedule.get("windows"), list), "schedule.windows must be an array")
    _sched_require(isinstance(schedule.get("devices"), list), "schedule.devices must be an array")
    _sched_require(isinstance(schedule.get("summary"), dict), "schedule.summary must be an object")

    schedule_windows = schedule["windows"]
    _sched_require(len(schedule_windows) == len(policy_windows), "schedule window count does not match policy")

    events_by_device = {device_id: [] for device_id in fleet}
    capacity_counts = defaultdict(int)
    seen_batch_ids = set()
    total_batches = 0
    total_upgrades = 0

    for wi, window_name in enumerate(policy_windows):
        window_item = schedule_windows[wi]
        _sched_require(isinstance(window_item, dict), f"window entry {wi} must be an object")
        _sched_require(window_item.get("window") == window_name, f"window {wi} must be {window_name}")
        _sched_require(window_item.get("checkpoint") == "ota-" + window_name, f"checkpoint for {window_name} is invalid")
        batches = window_item.get("batches")
        _sched_require(isinstance(batches, list), f"batches for {window_name} must be an array")

        batch_ids_this_window = []
        devices_this_window = set()

        for batch in batches:
            _sched_require(isinstance(batch, dict), f"batch in {window_name} must be an object")
            required = {
                "id",
                "window",
                "region",
                "from",
                "to",
                "devices",
                "rollback_eligible",
                "rollback_until_window",
            }
            _sched_require(required.issubset(batch.keys()), f"batch in {window_name} is missing required fields")
            batch_id = batch.get("id")
            _sched_require(isinstance(batch_id, str) and batch_id != "", "batch id must be a non-empty string")
            _sched_require(batch_id not in seen_batch_ids, f"duplicate batch id: {batch_id}")
            seen_batch_ids.add(batch_id)
            batch_ids_this_window.append(batch_id)

            _sched_require(batch.get("window") == window_name, f"batch {batch_id} has wrong window")
            region = batch.get("region")
            _sched_require(isinstance(region, str) and region != "", f"batch {batch_id} region is invalid")
            source = batch.get("from")
            target = batch.get("to")
            _sched_require(isinstance(source, str) and source in releases, f"batch {batch_id} has unknown from version")
            _sched_require(isinstance(target, str) and target in releases, f"batch {batch_id} has unknown to version")
            _sched_require(target in releases[source]["upgrade_to"], f"batch {batch_id} is not a legal single-hop upgrade")

            expected_id = _batch_id(window_name, region, source, target)
            _sched_require(batch_id == expected_id, f"batch id {batch_id} must be {expected_id}")

            member_ids = batch.get("devices")
            _sched_require(isinstance(member_ids, list) and len(member_ids) > 0, f"batch {batch_id} devices must be a non-empty array")
            _sched_require(all(isinstance(item, str) for item in member_ids), f"batch {batch_id} devices must be strings")
            _sched_require(member_ids == sorted(member_ids), f"batch {batch_id} devices must be sorted")
            _sched_require(len(set(member_ids)) == len(member_ids), f"batch {batch_id} contains duplicate devices")

            eligible_value = batch.get("rollback_eligible")
            _sched_require(isinstance(eligible_value, bool), f"batch {batch_id} rollback_eligible must be boolean")
            expected_eligible = source in releases[target]["rollback_to"]
            _sched_require(eligible_value == expected_eligible, f"batch {batch_id} rollback_eligible is incorrect")

            if expected_eligible:
                if wi + 1 < len(policy_windows):
                    expected_until = policy_windows[wi + 1]
                else:
                    expected_until = policy_windows[wi]
            else:
                expected_until = None
            _sched_require(
                batch.get("rollback_until_window") == expected_until,
                f"batch {batch_id} rollback_until_window is incorrect",
            )

            for device_id in member_ids:
                _sched_require(device_id in fleet, f"batch {batch_id} references unknown device {device_id}")
                device = fleet[device_id]
                _sched_require(device["region"] == region, f"batch {batch_id} region does not match device {device_id}")
                _sched_require(device_id not in devices_this_window, f"device {device_id} upgraded more than once in {window_name}")
                devices_this_window.add(device_id)
                if device["critical"] and require_rollback:
                    _sched_require(eligible_value, f"critical device {device_id} is in a batch without rollback eligibility")
                events_by_device[device_id].append((wi, source, target))

            capacity_key = (window_name, region)
            capacity_counts[capacity_key] += len(member_ids)
            _sched_require(
                capacity_counts[capacity_key] <= max_per_region,
                f"capacity exceeded in window {window_name} region {region}",
            )

            total_batches += 1
            total_upgrades += len(member_ids)

        _sched_require(
            batch_ids_this_window == sorted(batch_ids_this_window),
            f"batches in {window_name} must be sorted by id",
        )

    derived = {}
    for device_id in sorted(fleet):
        device = fleet[device_id]
        deadline_index = window_index[device["deadline_window"]]
        current = device["version"]
        path = [current]
        events = sorted(events_by_device[device_id], key=lambda item: item[0])
        for wi, source, target in events:
            _sched_require(wi <= deadline_index, f"device {device_id} has an upgrade after its deadline")
            _sched_require(source == current, f"device {device_id} path does not start from its current firmware at window index {wi}")
            current = target
            path.append(current)
        _sched_require(current == device["target_version"], f"device {device_id} does not finish at target version")
        derived[device_id] = path

    device_records = schedule["devices"]
    _sched_require(len(device_records) == len(fleet), "schedule device count does not match fleet")
    seen_devices = set()
    for record in device_records:
        _sched_require(isinstance(record, dict), "schedule device entry must be an object")
        device_id = record.get("id")
        _sched_require(isinstance(device_id, str) and device_id in fleet, f"schedule has unknown device {device_id}")
        _sched_require(device_id not in seen_devices, f"duplicate schedule device {device_id}")
        seen_devices.add(device_id)
        final_version = record.get("final_version")
        path = record.get("path")
        _sched_require(isinstance(final_version, str), f"final_version for {device_id} must be a string")
        _sched_require(isinstance(path, list) and all(isinstance(item, str) for item in path), f"path for {device_id} must be a string array")
        expected_path = derived[device_id]
        _sched_require(final_version == fleet[device_id]["target_version"], f"final_version for {device_id} is wrong")
        _sched_require(final_version == expected_path[-1], f"final_version for {device_id} does not match its batches")
        _sched_require(
            path == expected_path or path == expected_path[1:],
            f"path for {device_id} does not match its batches",
        )

    summary = schedule["summary"]
    _sched_require(_is_int(summary.get("total_batches")), "summary.total_batches must be an integer")
    _sched_require(_is_int(summary.get("total_upgrades")), "summary.total_upgrades must be an integer")
    _sched_require(summary.get("total_batches") == total_batches, "summary.total_batches is incorrect")
    _sched_require(summary.get("total_upgrades") == total_upgrades, "summary.total_upgrades is incorrect")

    return True


def run_plan(args):
    try:
        data = load_inputs(args.fleet, args.firmware, args.policy)
        schedule = make_plan(data)
        _atomic_write_json(args.out, schedule)
        return 0
    except PlanError as exc:
        print(f"{exc.code}: {exc.message}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"INVALID_INPUT: cannot write output: {exc}", file=sys.stderr)
        return 2


def run_validate(args):
    try:
        data = load_inputs(args.fleet, args.firmware, args.policy)
    except PlanError as exc:
        print(f"{exc.code}: {exc.message}", file=sys.stderr)
        return 2

    try:
        schedule = _read_json_raw(args.schedule)
    except Exception as exc:
        print(f"INVALID_SCHEDULE: cannot read schedule: {exc}", file=sys.stderr)
        return 1

    try:
        validate_schedule(schedule, data)
    except ScheduleError as exc:
        print(f"INVALID_SCHEDULE: {exc}", file=sys.stderr)
        return 1

    print("VALID")
    return 0


def _extract_schedule_windows(schedule):
    if not isinstance(schedule, dict):
        raise CommandError("INVALID_SCHEDULE", "schedule root must be an object")
    windows = schedule.get("windows")
    if not isinstance(windows, list) or not windows:
        raise CommandError("INVALID_SCHEDULE", "schedule.windows must be a non-empty array")
    result = []
    names = []
    for item in windows:
        if not isinstance(item, dict) or not isinstance(item.get("window"), str):
            raise CommandError("INVALID_SCHEDULE", "invalid schedule window entry")
        batches = item.get("batches")
        if not isinstance(batches, list):
            raise CommandError("INVALID_SCHEDULE", "schedule window batches must be an array")
        name = item["window"]
        if name in names:
            raise CommandError("INVALID_SCHEDULE", f"duplicate schedule window {name}")
        names.append(name)
        result.append((name, batches))
    return result


def _derive_initial_versions(schedule):
    windows = _extract_schedule_windows(schedule)
    earliest_from = {}
    for _, batches in windows:
        for batch in batches:
            if not isinstance(batch, dict):
                raise CommandError("INVALID_SCHEDULE", "invalid batch entry")
            source = batch.get("from")
            members = batch.get("devices")
            if not isinstance(source, str) or not isinstance(members, list):
                raise CommandError("INVALID_SCHEDULE", "invalid batch fields")
            for device_id in members:
                if isinstance(device_id, str) and device_id not in earliest_from:
                    earliest_from[device_id] = source

    devices = schedule.get("devices")
    if not isinstance(devices, list):
        raise CommandError("INVALID_SCHEDULE", "schedule.devices must be an array")
    versions = {}
    for record in devices:
        if not isinstance(record, dict) or not isinstance(record.get("id"), str):
            raise CommandError("INVALID_SCHEDULE", "invalid schedule device entry")
        device_id = record["id"]
        if device_id in earliest_from:
            versions[device_id] = earliest_from[device_id]
            continue
        path = record.get("path")
        if isinstance(path, list) and path and isinstance(path[0], str):
            versions[device_id] = path[0]
        elif isinstance(record.get("final_version"), str):
            versions[device_id] = record["final_version"]
        else:
            raise CommandError("INVALID_SCHEDULE", f"cannot determine initial version for {device_id}")
    return versions


def _ensure_journal_shape(journal):
    if not isinstance(journal, dict):
        raise CommandError("INVALID_JOURNAL", "journal root must be an object")
    for key, expected_type in (
        ("applied_windows", list),
        ("applied_batches", list),
        ("device_versions", dict),
        ("events", dict),
        ("history", list),
    ):
        if key in journal and not isinstance(journal[key], expected_type):
            raise CommandError("INVALID_JOURNAL", f"journal.{key} has invalid type")
    journal.setdefault("applied_windows", [])
    journal.setdefault("applied_batches", [])
    journal.setdefault("device_versions", {})
    journal.setdefault("events", {})
    journal.setdefault("history", [])
    return journal


def _create_journal(initial_versions):
    return {
        "applied_windows": [],
        "applied_batches": [],
        "device_versions": dict(initial_versions),
        "events": {},
        "history": [],
    }


def run_apply(args):
    try:
        schedule = _read_command_json(args.schedule, "INVALID_SCHEDULE")
        window_entries = _extract_schedule_windows(schedule)
        window_names = [item[0] for item in window_entries]
        batches_by_name = {name: batches for name, batches in window_entries}

        if args.window not in batches_by_name:
            raise CommandError("INVALID_WINDOW", f"unknown window {args.window}")

        initial_versions = _derive_initial_versions(schedule)

        if os.path.exists(args.journal):
            journal = _read_command_json(args.journal, "INVALID_JOURNAL")
            _ensure_journal_shape(journal)
        else:
            journal = _create_journal(initial_versions)

        for device_id, version in initial_versions.items():
            journal["device_versions"].setdefault(device_id, version)

        applied_windows = journal["applied_windows"]
        if len(applied_windows) > len(window_names) or applied_windows != window_names[: len(applied_windows)]:
            raise CommandError("INVALID_JOURNAL", "applied_windows is not a valid prefix of schedule windows")

        if args.window in applied_windows:
            event = journal["events"].get(args.window)
            if not isinstance(event, dict):
                raise CommandError("INVALID_JOURNAL", f"recorded event for {args.window} is missing")
            _atomic_write_json(args.out, event)
            return 0

        next_index = len(applied_windows)
        if next_index >= len(window_names) or args.window != window_names[next_index]:
            expected = window_names[next_index] if next_index < len(window_names) else "<none>"
            raise CommandError("OUT_OF_ORDER", f"next executable window is {expected}, got {args.window}")

        batch_ids = []
        for batch in batches_by_name[args.window]:
            if not isinstance(batch, dict) or not isinstance(batch.get("id"), str):
                raise CommandError("INVALID_SCHEDULE", "invalid batch in scheduled window")
            batch_id = batch["id"]
            batch_ids.append(batch_id)
            record = {
                "id": batch_id,
                "window": batch.get("window"),
                "devices": list(batch.get("devices", [])),
                "from": batch.get("from"),
                "to": batch.get("to"),
                "rollback_eligible": batch.get("rollback_eligible"),
                "rollback_until_window": batch.get("rollback_until_window"),
            }
            journal["applied_batches"].append(record)
            target_version = record["to"]
            for device_id in record["devices"]:
                journal["device_versions"][device_id] = target_version

        applied_windows.append(args.window)
        versions_after = dict(journal["device_versions"])
        status = "COMPLETE" if len(applied_windows) == len(window_names) else "RUNNING"
        event = {
            "window": args.window,
            "batch_ids": batch_ids,
            "versions_after": versions_after,
            "status": status,
        }
        journal["events"][args.window] = event

        _atomic_write_json(args.journal, journal)
        _atomic_write_json(args.out, event)
        return 0
    except CommandError as exc:
        print(f"{exc.code}: {exc.message}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"INVALID_INPUT: file operation failed: {exc}", file=sys.stderr)
        return 1


def _rollback_reachable(start, target, firmware_metadata):
    if start == target:
        return True
    queue = deque([start])
    visited = {start}
    while queue:
        current = queue.popleft()
        release = firmware_metadata.get(current)
        if not isinstance(release, dict):
            continue
        neighbors = release.get("rollback_to")
        if not isinstance(neighbors, list):
            continue
        for nxt in sorted(set(item for item in neighbors if isinstance(item, str))):
            if nxt == target:
                return True
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return False


def run_rollback(args):
    try:
        schedule = _read_command_json(args.schedule, "INVALID_SCHEDULE")
        window_entries = _extract_schedule_windows(schedule)
        window_names = [item[0] for item in window_entries]
        window_index = {name: index for index, name in enumerate(window_names)}

        if not os.path.exists(args.journal):
            raise CommandError("INVALID_BATCH", f"batch {args.batch} is not recorded in journal")
        journal = _read_command_json(args.journal, "INVALID_JOURNAL")
        _ensure_journal_shape(journal)

        batch_record = None
        for record in journal["applied_batches"]:
            if isinstance(record, dict) and record.get("id") == args.batch:
                batch_record = record
                break
        if batch_record is None:
            raise CommandError("INVALID_BATCH", f"batch {args.batch} is not recorded in journal")

        if args.current_window not in window_index:
            raise CommandError("INVALID_WINDOW", f"unknown current window {args.current_window}")

        if batch_record.get("rollback_eligible") is not True:
            raise CommandError("ROLLBACK_UNSUPPORTED", f"batch {args.batch} is not rollback eligible")

        until = batch_record.get("rollback_until_window")
        if not isinstance(until, str) or until not in window_index:
            raise CommandError("ROLLBACK_EXPIRED", f"rollback window for batch {args.batch} has expired")
        if window_index[args.current_window] > window_index[until]:
            raise CommandError("ROLLBACK_EXPIRED", f"batch {args.batch} can only be rolled back through {until}")

        source = batch_record.get("from")
        members = batch_record.get("devices")
        if not isinstance(source, str) or not isinstance(members, list):
            raise CommandError("INVALID_JOURNAL", f"batch {args.batch} journal record is invalid")

        firmware_metadata = schedule.get("firmware")
        if not isinstance(firmware_metadata, dict):
            firmware_metadata = {}

        last_applied_index = -1
        applied_windows = journal.get("applied_windows", [])
        if applied_windows and isinstance(applied_windows[-1], str) and applied_windows[-1] in window_index:
            last_applied_index = window_index[applied_windows[-1]]
        current_index = window_index[args.current_window]

        device_versions = journal["device_versions"]
        for device_id in members:
            current_version = device_versions.get(device_id)
            if not isinstance(current_version, str):
                raise CommandError("ROLLBACK_UNSUPPORTED", f"device {device_id} has no current firmware version")

            direct_supported = False
            release = firmware_metadata.get(current_version)
            if isinstance(release, dict):
                rollback_to = release.get("rollback_to")
                if isinstance(rollback_to, list) and source in rollback_to:
                    direct_supported = True
            elif current_version == batch_record.get("to") and batch_record.get("rollback_eligible") is True:
                direct_supported = True

            if not direct_supported:
                retroactive_chain = (
                    current_index < last_applied_index
                    and _rollback_reachable(current_version, source, firmware_metadata)
                )
                if not retroactive_chain:
                    raise CommandError(
                        "ROLLBACK_UNSUPPORTED",
                        f"firmware {current_version} on {device_id} cannot roll back to {source}",
                    )

        for device_id in members:
            device_versions[device_id] = source

        history_record = {
            "batch": args.batch,
            "restored_to": source,
            "devices": list(members),
            "current_window": args.current_window,
            "status": "ROLLED_BACK",
        }
        journal["history"].append(history_record)

        result = {
            "batch": args.batch,
            "restored_to": source,
            "devices": list(members),
            "status": "ROLLED_BACK",
        }

        _atomic_write_json(args.journal, journal)
        _atomic_write_json(args.out, result)
        return 0
    except CommandError as exc:
        print(f"{exc.code}: {exc.message}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"INVALID_INPUT: file operation failed: {exc}", file=sys.stderr)
        return 1
