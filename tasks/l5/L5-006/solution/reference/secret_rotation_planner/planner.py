import json

from .errors import SpecValidationError

_TASK_TEXT = {
    "prepare": ("create_pending_version", "pending_version_ready", "remove_pending_version"),
    "accept": ("accept_pending_version", "consumer_accept_ready", "reject_pending_version"),
    "activate": ("activate_pending_version", "active_version_ready", "restore_previous_version"),
    "use": ("use_active_version", "consumer_use_ready", "revert_to_previous_version"),
    "verify": ("verify_active_version", "verification_ready", "keep_previous_version"),
    "revoke": ("revoke_previous_version", "revocation_ready", "restore_previous_version"),
    "drain": ("drain_old_version", "consumer_drain_complete", "resume_old_version"),
    "cutover": ("cutover_version", "cutover_complete", "rollback_cutover"),
    "resume": ("resume_new_version", "consumer_resume_complete", "drain_new_version"),
}


def _make_task(task_id, credential, phase, service, owner, depends_on, maintenance_window=None):
    action, check, rollback = _TASK_TEXT[phase]
    task = {
        "id": task_id,
        "credential": credential,
        "phase": phase,
        "service": service if service is not None else "",
        "owner": owner,
        "depends_on": list(depends_on),
        "action": action,
        "check": check,
        "rollback": rollback,
        "secret_ref": f"credential/{credential}/version/{phase}",
    }
    if maintenance_window is not None:
        task["maintenance_window"] = {
            "start": maintenance_window["start"],
            "end": maintenance_window["end"],
        }
    return task


def _build_waves(ordered_tasks, max_parallel):
    scheduled = set()
    waves = []
    total = len(ordered_tasks)

    while len(scheduled) < total:
        available = []
        for task in ordered_tasks:
            task_id = task["id"]
            if task_id in scheduled:
                continue
            if all(dependency in scheduled for dependency in task["depends_on"]):
                available.append(task)

        if not available:
            raise SpecValidationError("INVALID_SPEC", "task dependencies contain a cycle")

        wave = []
        used_services = set()
        for task in available:
            if len(wave) >= max_parallel:
                break
            service = task["service"]
            if service and service in used_services:
                continue
            wave.append(task["id"])
            if service:
                used_services.add(service)

        if not wave:
            raise SpecValidationError("INVALID_SPEC", "unable to schedule any task into a wave")

        waves.append(wave)
        scheduled.update(wave)

    return waves


def build_plan(spec):
    ordered_tasks = []
    windows = {}

    for credential in spec["credentials"]:
        credential_id = credential["id"]
        credential_owner = credential["owner"]
        mode = credential["mode"]
        consumers = credential["consumers"]

        if mode == "dual-key":
            prepare_id = f"prepare:{credential_id}"
            ordered_tasks.append(
                _make_task(prepare_id, credential_id, "prepare", "", credential_owner, [])
            )

            accept_ids = []
            for consumer in consumers:
                accept_id = f"accept:{credential_id}:{consumer['name']}"
                ordered_tasks.append(
                    _make_task(
                        accept_id,
                        credential_id,
                        "accept",
                        consumer["name"],
                        consumer["owner"],
                        [prepare_id],
                    )
                )
                accept_ids.append(accept_id)

            activate_id = f"activate:{credential_id}"
            ordered_tasks.append(
                _make_task(
                    activate_id,
                    credential_id,
                    "activate",
                    "",
                    credential_owner,
                    accept_ids,
                )
            )

            use_ids = []
            for consumer in consumers:
                use_id = f"use:{credential_id}:{consumer['name']}"
                ordered_tasks.append(
                    _make_task(
                        use_id,
                        credential_id,
                        "use",
                        consumer["name"],
                        consumer["owner"],
                        [activate_id],
                    )
                )
                use_ids.append(use_id)

            verify_id = f"verify:{credential_id}"
            ordered_tasks.append(
                _make_task(
                    verify_id,
                    credential_id,
                    "verify",
                    "",
                    credential_owner,
                    use_ids,
                )
            )

            revoke_id = f"revoke:{credential_id}"
            ordered_tasks.append(
                _make_task(
                    revoke_id,
                    credential_id,
                    "revoke",
                    "",
                    credential_owner,
                    [verify_id],
                )
            )

        else:
            window = credential["maintenance_window"]
            windows[credential_id] = {"start": window["start"], "end": window["end"]}

            prepare_id = f"prepare:{credential_id}"
            ordered_tasks.append(
                _make_task(
                    prepare_id,
                    credential_id,
                    "prepare",
                    "",
                    credential_owner,
                    [],
                    window,
                )
            )

            drain_ids = []
            for consumer in consumers:
                drain_id = f"drain:{credential_id}:{consumer['name']}"
                ordered_tasks.append(
                    _make_task(
                        drain_id,
                        credential_id,
                        "drain",
                        consumer["name"],
                        consumer["owner"],
                        [prepare_id],
                        window,
                    )
                )
                drain_ids.append(drain_id)

            cutover_id = f"cutover:{credential_id}"
            ordered_tasks.append(
                _make_task(
                    cutover_id,
                    credential_id,
                    "cutover",
                    "",
                    credential_owner,
                    drain_ids,
                    window,
                )
            )

            resume_ids = []
            for consumer in consumers:
                resume_id = f"resume:{credential_id}:{consumer['name']}"
                ordered_tasks.append(
                    _make_task(
                        resume_id,
                        credential_id,
                        "resume",
                        consumer["name"],
                        consumer["owner"],
                        [cutover_id],
                        window,
                    )
                )
                resume_ids.append(resume_id)

            verify_id = f"verify:{credential_id}"
            ordered_tasks.append(
                _make_task(
                    verify_id,
                    credential_id,
                    "verify",
                    "",
                    credential_owner,
                    resume_ids,
                    window,
                )
            )

    seen_task_ids = set()
    for task in ordered_tasks:
        if task["id"] in seen_task_ids:
            raise SpecValidationError("INVALID_SPEC", f"duplicate generated task id: {task['id']}")
        seen_task_ids.add(task["id"])

    waves = _build_waves(ordered_tasks, spec["max_parallel"])
    sorted_tasks = sorted(ordered_tasks, key=lambda item: item["id"])

    return {
        "campaign": spec["campaign"],
        "max_parallel": spec["max_parallel"],
        "tasks": sorted_tasks,
        "waves": waves,
        "windows": windows,
        "summary": {
            "task_count": len(sorted_tasks),
            "credential_count": len(spec["credentials"]),
            "wave_count": len(waves),
        },
    }


def serialize_plan(plan):
    return json.dumps(plan, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
