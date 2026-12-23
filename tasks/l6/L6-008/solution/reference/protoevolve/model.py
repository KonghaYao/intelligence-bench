from collections import deque

from .errors import ProtoEvolveError


def _is_int(value):
    return type(value) is int


def _require_dict(value, name):
    if not isinstance(value, dict):
        raise ProtoEvolveError("INVALID_INPUT", name + " must be a JSON object")
    return value


def _require_positive_int(value, name):
    if not _is_int(value) or value < 1:
        raise ProtoEvolveError("INVALID_INPUT", name + " must be a positive integer")
    return value


def _require_nonnegative_int(value, name):
    if not _is_int(value) or value < 0:
        raise ProtoEvolveError("INVALID_INPUT", name + " must be a non-negative integer")
    return value


def _parse_version_list(value, name):
    if not isinstance(value, list):
        raise ProtoEvolveError("INVALID_INPUT", name + " must be an array")
    result = []
    for index, item in enumerate(value):
        _require_positive_int(item, name + "[" + str(index) + "]")
        result.append(item)
    return sorted(set(result))


def validate_inputs(protocols_raw, fleet_raw, policy_raw):
    protocols_obj = _require_dict(protocols_raw, "protocols.json")
    fleet_obj = _require_dict(fleet_raw, "fleet.json")
    policy_obj = _require_dict(policy_raw, "policy.json")

    versions_value = protocols_obj.get("versions")
    if not isinstance(versions_value, list) or not versions_value:
        raise ProtoEvolveError("INVALID_INPUT", "protocols.versions must be a non-empty array")

    protocols = {}
    for index, item in enumerate(versions_value):
        where = "protocols.versions[" + str(index) + "]"
        if not isinstance(item, dict):
            raise ProtoEvolveError("INVALID_INPUT", where + " must be an object")
        if "version" not in item or "upgrade_to" not in item or "rollback_to" not in item:
            raise ProtoEvolveError("INVALID_INPUT", where + " is missing required fields")
        version = _require_positive_int(item.get("version"), where + ".version")
        if version in protocols:
            raise ProtoEvolveError("INVALID_INPUT", "duplicate protocol version " + str(version))
        upgrade_to = _parse_version_list(item.get("upgrade_to"), where + ".upgrade_to")
        rollback_to = _parse_version_list(item.get("rollback_to"), where + ".rollback_to")
        protocols[version] = {
            "upgrade_to": upgrade_to,
            "rollback_to": rollback_to,
        }

    clients_value = fleet_obj.get("clients")
    if not isinstance(clients_value, list) or not clients_value:
        raise ProtoEvolveError("INVALID_INPUT", "fleet.clients must be a non-empty array")

    clients = []
    seen_ids = set()
    for index, item in enumerate(clients_value):
        where = "fleet.clients[" + str(index) + "]"
        if not isinstance(item, dict):
            raise ProtoEvolveError("INVALID_INPUT", where + " must be an object")
        required = ("id", "version", "upgradable", "deadline_window")
        for field in required:
            if field not in item:
                raise ProtoEvolveError("INVALID_INPUT", where + " is missing " + field)
        client_id = item.get("id")
        if not isinstance(client_id, str) or not client_id.strip():
            raise ProtoEvolveError("INVALID_INPUT", where + ".id must be a non-empty string")
        if client_id in seen_ids:
            raise ProtoEvolveError("INVALID_INPUT", "duplicate client id " + client_id)
        seen_ids.add(client_id)
        version = _require_positive_int(item.get("version"), where + ".version")
        upgradable = item.get("upgradable")
        if type(upgradable) is not bool:
            raise ProtoEvolveError("INVALID_INPUT", where + ".upgradable must be a boolean")
        deadline = _require_positive_int(item.get("deadline_window"), where + ".deadline_window")
        clients.append({
            "id": client_id,
            "version": version,
            "upgradable": upgradable,
            "deadline_window": deadline,
        })
    clients.sort(key=lambda entry: entry["id"])

    policy_required = (
        "windows",
        "target_version",
        "max_upgrades_per_window",
        "max_downgrades_per_window",
    )
    for field in policy_required:
        if field not in policy_obj:
            raise ProtoEvolveError("INVALID_INPUT", "policy.json is missing " + field)

    windows_count = _require_positive_int(policy_obj.get("windows"), "policy.windows")
    target_version = _require_positive_int(policy_obj.get("target_version"), "policy.target_version")
    max_upgrades = _require_nonnegative_int(
        policy_obj.get("max_upgrades_per_window"),
        "policy.max_upgrades_per_window",
    )
    max_downgrades = _require_nonnegative_int(
        policy_obj.get("max_downgrades_per_window"),
        "policy.max_downgrades_per_window",
    )
    policy = {
        "windows": windows_count,
        "target_version": target_version,
        "max_upgrades_per_window": max_upgrades,
        "max_downgrades_per_window": max_downgrades,
    }

    known_versions = set(protocols.keys())
    for version in sorted(protocols.keys()):
        protocol = protocols[version]
        for edge in protocol["upgrade_to"]:
            if edge not in known_versions:
                raise ProtoEvolveError(
                    "UNKNOWN_VERSION",
                    "protocol " + str(version) + " upgrade_to references unknown version " + str(edge),
                )
        for edge in protocol["rollback_to"]:
            if edge not in known_versions:
                raise ProtoEvolveError(
                    "UNKNOWN_VERSION",
                    "protocol " + str(version) + " rollback_to references unknown version " + str(edge),
                )

    if target_version not in known_versions:
        raise ProtoEvolveError(
            "UNKNOWN_VERSION",
            "target_version " + str(target_version) + " is not defined in protocols",
        )

    for client in clients:
        if client["version"] not in known_versions:
            raise ProtoEvolveError(
                "UNKNOWN_VERSION",
                "client " + client["id"] + " references unknown protocol version " + str(client["version"]),
            )

    protocol_list = []
    for version in sorted(protocols.keys()):
        protocol_list.append({
            "version": version,
            "upgrade_to": list(protocols[version]["upgrade_to"]),
            "rollback_to": list(protocols[version]["rollback_to"]),
        })

    return {
        "protocols": protocols,
        "protocol_list": protocol_list,
        "clients": clients,
        "policy": policy,
    }


def shortest_upgrade_path(protocols, start_version, target_version):
    if start_version == target_version:
        return []
    queue = deque([start_version])
    predecessor = {start_version: None}
    while queue:
        current = queue.popleft()
        for next_version in protocols[current]["upgrade_to"]:
            if next_version in predecessor:
                continue
            predecessor[next_version] = current
            if next_version == target_version:
                path = []
                node = target_version
                while node != start_version:
                    path.append(node)
                    node = predecessor[node]
                path.reverse()
                return path
            queue.append(next_version)
    return None
