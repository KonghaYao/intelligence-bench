from .common import RequestError, is_int


ALLOWED_KINDS = {"api", "schema", "storage", "auth"}


def _valid_identifier(value):
    if not isinstance(value, str) or value == "":
        return False
    if value.strip() != value:
        return False
    if any(ch.isspace() for ch in value):
        return False
    if value.startswith("bridge:"):
        return False
    return True


def _require_fields(mapping, fields, context):
    if not isinstance(mapping, dict):
        raise RequestError(f"{context} must be an object")
    for field in fields:
        if field not in mapping:
            raise RequestError(f"{context} is missing field {field!r}")


def parse_request(raw):
    _require_fields(
        raw,
        ["current_version", "target_version", "release_capacity", "changes"],
        "request",
    )

    current_version = raw["current_version"]
    target_version = raw["target_version"]
    release_capacity = raw["release_capacity"]

    if not is_int(current_version) or current_version <= 0:
        raise RequestError("current_version must be a positive integer")
    if not is_int(target_version) or target_version <= current_version:
        raise RequestError("target_version must be an integer greater than current_version")
    if not is_int(release_capacity) or release_capacity <= 0:
        raise RequestError("release_capacity must be a positive integer")

    raw_changes = raw["changes"]
    if not isinstance(raw_changes, list) or not raw_changes:
        raise RequestError("changes must be a non-empty array")

    parsed = []
    seen_ids = set()

    for index, change in enumerate(raw_changes):
        context = f"changes[{index}]"
        _require_fields(
            change,
            ["id", "kind", "window", "requires", "breaking", "cost", "replacement"],
            context,
        )

        change_id = change["id"]
        if not _valid_identifier(change_id):
            raise RequestError(f"{context}.id must be a non-empty slug")
        if change_id in seen_ids:
            raise RequestError(f"duplicate change id {change_id!r}")
        seen_ids.add(change_id)

        kind = change["kind"]
        if kind not in ALLOWED_KINDS:
            raise RequestError(f"{context}.kind is invalid")

        window = change["window"]
        if (
            not isinstance(window, list)
            or len(window) != 2
            or not is_int(window[0])
            or not is_int(window[1])
        ):
            raise RequestError(f"{context}.window must be two integers")

        earliest, latest = window
        if earliest > latest:
            raise RequestError(f"{context}.window has earliest greater than latest")
        if earliest < current_version:
            raise RequestError(f"{context}.window is outside the allowed version range")
        if latest > target_version:
            raise RequestError(f"{context}.window is outside the allowed version range")
        if max(earliest, current_version + 1) > latest:
            raise RequestError(f"{context}.window has no schedulable future version")

        requires = change["requires"]
        if not isinstance(requires, list):
            raise RequestError(f"{context}.requires must be an array")
        parsed_requires = []
        for dep in requires:
            if not isinstance(dep, str) or not dep:
                raise RequestError(f"{context}.requires contains an invalid id")
            parsed_requires.append(dep)
        if len(set(parsed_requires)) != len(parsed_requires):
            raise RequestError(f"{context}.requires contains duplicate ids")

        breaking = change["breaking"]
        if not isinstance(breaking, bool):
            raise RequestError(f"{context}.breaking must be a boolean")

        cost = change["cost"]
        if not is_int(cost) or cost < 1 or cost > 4:
            raise RequestError(f"{context}.cost must be an integer from 1 to 4")

        replacement = change["replacement"]
        if breaking:
            if not isinstance(replacement, str) or replacement == "":
                raise RequestError(
                    f"{context}.replacement must reference another change when breaking is true"
                )
        else:
            if replacement is not None:
                if not isinstance(replacement, str) or replacement == "":
                    raise RequestError(f"{context}.replacement must be null or a change id")

        parsed.append(
            {
                "id": change_id,
                "kind": kind,
                "window": [earliest, latest],
                "requires": parsed_requires,
                "breaking": breaking,
                "cost": cost,
                "replacement": replacement,
            }
        )

    for change in parsed:
        for dep in change["requires"]:
            if dep not in seen_ids:
                raise RequestError(
                    f"change {change['id']!r} requires unknown change {dep!r}"
                )
        replacement = change["replacement"]
        if replacement is not None and replacement not in seen_ids:
            raise RequestError(
                f"change {change['id']!r} references unknown replacement {replacement!r}"
            )

    normalized_changes = []
    for change in sorted(parsed, key=lambda item: item["id"]):
        normalized_changes.append(
            {
                "id": change["id"],
                "kind": change["kind"],
                "window": list(change["window"]),
                "requires": sorted(change["requires"]),
                "breaking": change["breaking"],
                "cost": change["cost"],
                "replacement": change["replacement"],
            }
        )

    return {
        "current_version": current_version,
        "target_version": target_version,
        "release_capacity": release_capacity,
        "changes": normalized_changes,
    }
