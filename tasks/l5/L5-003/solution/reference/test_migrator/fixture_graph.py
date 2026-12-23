from collections import deque

from .errors import FixtureCycleError, UnknownFixtureError


def validate_fixture_references(fixtures, files):
    names = {fixture["name"] for fixture in fixtures}

    for fixture in fixtures:
        for dependency in fixture["deps"]:
            if dependency not in names:
                raise UnknownFixtureError(
                    f"fixture {fixture['name']!r} references unknown fixture {dependency!r}"
                )

    for file_entry in files:
        for fixture_name in file_entry["fixtures"]:
            if fixture_name not in names:
                raise UnknownFixtureError(
                    f"file {file_entry['path']!r} references unknown fixture {fixture_name!r}"
                )

    dependencies = {
        fixture["name"]: set(fixture["deps"])
        for fixture in fixtures
    }
    reverse = {name: [] for name in dependencies}
    remaining = {}

    for name in sorted(dependencies):
        remaining[name] = len(dependencies[name])
        for dependency in dependencies[name]:
            reverse[dependency].append(name)

    queue = deque(
        name for name in sorted(dependencies) if remaining[name] == 0
    )
    processed = 0

    while queue:
        current = queue.popleft()
        processed += 1
        for dependent in reverse[current]:
            remaining[dependent] -= 1
            if remaining[dependent] == 0:
                queue.append(dependent)

    if processed != len(dependencies):
        raise FixtureCycleError("fixture dependency cycle detected")
