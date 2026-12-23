from typing import Tuple

from .errors import PlannerError

VersionTuple = Tuple[int, int, int]

VALID_CHANGES = frozenset({"none", "patch", "minor", "major"})


def parse_version(value: object, field_name: str = "version") -> VersionTuple:
    if not isinstance(value, str):
        raise PlannerError("INVALID_VERSION", f"{field_name} must be a string")

    parts = value.split(".")
    if len(parts) != 3:
        raise PlannerError(
            "INVALID_VERSION",
            f"{field_name}={value!r} must have three numeric segments",
        )

    numbers = []
    for part in parts:
        if not part or any(ch < "0" or ch > "9" for ch in part):
            raise PlannerError(
                "INVALID_VERSION",
                f"{field_name}={value!r} contains a non-integer segment",
            )
        if len(part) > 1 and part[0] == "0":
            raise PlannerError(
                "INVALID_VERSION",
                f"{field_name}={value!r} must not contain leading zeroes",
            )
        numbers.append(int(part))

    return numbers[0], numbers[1], numbers[2]


def format_version(version: VersionTuple) -> str:
    return f"{version[0]}.{version[1]}.{version[2]}"


def bump_version(version: VersionTuple, change: str) -> VersionTuple:
    major, minor, patch = version

    if change == "none":
        return major, minor, patch
    if change == "patch":
        return major, minor, patch + 1
    if change == "minor":
        return major, minor + 1, 0
    if change == "major":
        return major + 1, 0, 0

    raise PlannerError("INVALID_INPUT", f"unsupported change type: {change!r}")
