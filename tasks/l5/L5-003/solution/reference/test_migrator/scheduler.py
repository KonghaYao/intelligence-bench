def schedule_waves(tasks, build_sequence, max_parallel):
    task_map = {task["id"]: task for task in tasks}
    scheduled = set()
    waves = []
    total = len(tasks)

    while len(scheduled) < total:
        candidates = []
        for task_id in build_sequence:
            if task_id in scheduled:
                continue
            dependencies = task_map[task_id]["depends_on"]
            if all(dep in scheduled for dep in dependencies):
                candidates.append(task_id)

        chosen = []
        owners_in_wave = set()

        for task_id in candidates:
            if len(chosen) >= max_parallel:
                break
            owner = task_map[task_id]["owner"]
            if owner in owners_in_wave:
                continue
            chosen.append(task_id)
            owners_in_wave.add(owner)

        if not chosen:
            raise RuntimeError("unable to schedule tasks; dependency cycle suspected")

        waves.append(chosen)
        scheduled.update(chosen)

    return waves
