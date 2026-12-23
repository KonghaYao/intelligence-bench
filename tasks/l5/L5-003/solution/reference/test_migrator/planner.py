from .errors import ConcurrencyError
from .scheduler import schedule_waves


def _make_task(
    task_id,
    kind,
    owner,
    depends_on,
    acceptance,
    rollback_hint,
):
    return {
        "id": task_id,
        "kind": kind,
        "owner": owner,
        "depends_on": depends_on,
        "acceptance": acceptance,
        "rollback_hint": rollback_hint,
    }


def _build_tasks(inventory):
    fixtures = sorted(
        inventory["fixtures"], key=lambda entry: entry["name"]
    )
    files = sorted(
        inventory["files"], key=lambda entry: entry["path"]
    )

    tasks = []
    build_sequence = []

    for fixture in fixtures:
        name = fixture["name"]
        task_id = f"fixture:{name}"
        dependencies = sorted(
            {f"fixture:{dep}" for dep in fixture["deps"]}
        )
        tasks.append(
            _make_task(
                task_id=task_id,
                kind="fixture",
                owner=fixture["owner"],
                depends_on=dependencies,
                acceptance=[
                    f"fixture {name} is ready",
                    "all fixture dependencies are complete",
                ],
                rollback_hint=(
                    "Rollback intent: restore the original fixture file names "
                    "and command, or revert this migration commit."
                ),
            )
        )
        build_sequence.append(task_id)

    verify_ids = []

    for file_entry in files:
        path = file_entry["path"]
        owner = file_entry["owner"]
        fixture_depends = sorted(
            {
                f"fixture:{fixture_name}"
                for fixture_name in file_entry["fixtures"]
            }
        )

        mock_id = None
        if file_entry["network"]:
            mock_id = f"mock:{path}"
            tasks.append(
                _make_task(
                    task_id=mock_id,
                    kind="mock",
                    owner=owner,
                    depends_on=list(fixture_depends),
                    acceptance=[
                        f"network calls in {path} are replaced by mocks"
                    ],
                    rollback_hint=(
                        "Rollback intent: restore the original test file name "
                        "and command, or revert this migration commit."
                    ),
                )
            )
            build_sequence.append(mock_id)

        convert_depends = set(fixture_depends)
        if mock_id is not None:
            convert_depends.add(mock_id)
        convert_id = f"convert:{path}"

        tasks.append(
            _make_task(
                task_id=convert_id,
                kind="convert",
                owner=owner,
                depends_on=sorted(convert_depends),
                acceptance=[f"migrate {path} to pytest"],
                rollback_hint=(
                    "Rollback intent: restore the original test file name "
                    "and command, or revert this migration commit."
                ),
            )
        )
        build_sequence.append(convert_id)

        verify_id = f"verify:{path}"
        tasks.append(
            _make_task(
                task_id=verify_id,
                kind="verify",
                owner=owner,
                depends_on=[convert_id],
                acceptance=[
                    f"pytest {path} -q",
                    f"assert passed tests == {file_entry['tests']}",
                ],
                rollback_hint=(
                    "Rollback intent: restore the original test file name "
                    "and command, or revert this migration commit."
                ),
            )
        )
        build_sequence.append(verify_id)
        verify_ids.append(verify_id)

    ci_command = inventory["ci"]["command"]
    legacy_command = inventory["ci"]["legacy_command"]

    ci_gate_id = "ci-gate"
    tasks.append(
        _make_task(
            task_id=ci_gate_id,
            kind="ci-gate",
            owner="ci-maintainer",
            depends_on=sorted(verify_ids),
            acceptance=[ci_command, "all verify tasks passed"],
            rollback_hint=(
                "Rollback intent: restore the original CI command, or revert "
                "this migration commit."
            ),
        )
    )
    build_sequence.append(ci_gate_id)

    cleanup_id = f"cleanup:{inventory['repo']}"
    tasks.append(
        _make_task(
            task_id=cleanup_id,
            kind="cleanup",
            owner="ci-maintainer",
            depends_on=[ci_gate_id],
            acceptance=[f"remove legacy CI command: {legacy_command}"],
            rollback_hint=(
                f"Rollback intent: restore the original CI command "
                f"{legacy_command!r}, or revert this migration commit."
            ),
        )
    )
    build_sequence.append(cleanup_id)

    return tasks, build_sequence, len(files)


def build_plan(inventory, max_parallel):
    if (
        not isinstance(max_parallel, int)
        or isinstance(max_parallel, bool)
        or max_parallel < 1
    ):
        raise ConcurrencyError("max-parallel must be at least 1")

    tasks, build_sequence, file_count = _build_tasks(inventory)
    waves = schedule_waves(tasks, build_sequence, max_parallel)
    sorted_tasks = sorted(tasks, key=lambda task: task["id"])

    return {
        "repo": inventory["repo"],
        "max_parallel": max_parallel,
        "tasks": sorted_tasks,
        "waves": waves,
        "summary": {
            "task_count": len(tasks),
            "wave_count": len(waves),
            "file_count": file_count,
        },
    }
