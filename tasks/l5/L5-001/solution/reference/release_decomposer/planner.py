import heapq

from .errors import DecomposerError


def _task(task_id, kind, owner, depends_on, title, inputs, outputs, acceptance):
    return {
        'id': task_id,
        'kind': kind,
        'owner': owner,
        'depends_on': sorted(set(depends_on)),
        'title': title,
        'inputs': list(inputs),
        'outputs': list(outputs),
        'acceptance': list(acceptance),
    }


def build_plan(brief):
    release = brief['release']
    components = brief['components']
    gates = brief['gates']
    gate_ids = ['gate-%s' % gate for gate in gates]
    all_verify_ids = ['verify-%s' % component['name'] for component in components]
    tasks = []

    for component in components:
        name = component['name']
        owner = component['owner']
        changes_text = ','.join(component['changes'])
        has_schema = 'schema' in component['changes']
        feature_flag = component['feature_flag']

        impl_id = 'impl-%s' % name
        verify_id = 'verify-%s' % name
        rollback_id = 'rollback-%s' % name
        deploy_id = 'deploy-%s' % name

        tasks.append(_task(
            impl_id,
            'implement',
            owner,
            [],
            'Implement %s' % name,
            ['component:%s' % name, 'changes:%s' % changes_text],
            ['implementation:%s' % name],
            ['Implementation for %s is complete' % name],
        ))

        tasks.append(_task(
            verify_id,
            'verify',
            'qa',
            [impl_id],
            'Verify %s' % name,
            ['implementation:%s' % name, 'changes:%s' % changes_text],
            ['verification:%s' % name],
            ['Verification for %s passes' % name],
        ))

        tasks.append(_task(
            rollback_id,
            'rollback',
            'sre',
            [impl_id],
            'Prepare rollback for %s' % name,
            ['implementation:%s' % name],
            ['rollback:%s' % name],
            ['Rollback procedure for %s is ready' % name],
        ))

        migrate_id = None
        if has_schema:
            migrate_id = 'migrate-%s' % name
            migrate_deps = [verify_id] + gate_ids
            tasks.append(_task(
                migrate_id,
                'migrate',
                'dba',
                migrate_deps,
                'Migrate schema for %s' % name,
                ['verification:%s' % name, 'changes:%s' % changes_text],
                ['migration:%s' % name],
                ['Schema migration for %s succeeds' % name],
            ))

        canary_id = None
        if feature_flag:
            canary_id = 'canary-%s' % name
            canary_deps = [verify_id, rollback_id] + gate_ids
            if has_schema:
                canary_deps.append(migrate_id)
            canary_inputs = [
                'verification:%s' % name,
                'rollback:%s' % name,
                'release:%s' % release,
            ]
            if has_schema:
                canary_inputs.append('migration:%s' % name)
            tasks.append(_task(
                canary_id,
                'canary',
                'sre',
                canary_deps,
                'Canary release for %s' % name,
                canary_inputs,
                ['canary:%s' % name],
                ['Canary for %s meets release criteria' % name],
            ))

        deploy_deps = [verify_id, rollback_id] + gate_ids
        deploy_deps.extend('deploy-%s' % dep for dep in component['depends_on'])
        if has_schema:
            deploy_deps.append(migrate_id)
        if feature_flag:
            deploy_deps.append(canary_id)

        deploy_inputs = [
            'release:%s' % release,
            'verification:%s' % name,
            'rollback:%s' % name,
        ]
        if has_schema:
            deploy_inputs.append('migration:%s' % name)
        if feature_flag:
            deploy_inputs.append('canary:%s' % name)

        tasks.append(_task(
            deploy_id,
            'deploy',
            'release',
            deploy_deps,
            'Deploy %s for release %s' % (name, release),
            deploy_inputs,
            ['release:%s' % release, 'deployment:%s' % name],
            ['%s is deployed for release %s' % (name, release)],
        ))

    for gate in gates:
        gate_id = 'gate-%s' % gate
        tasks.append(_task(
            gate_id,
            'gate',
            gate,
            all_verify_ids,
            'Complete %s gate' % gate,
            ['verification:%s' % component['name'] for component in components],
            ['gate:%s' % gate],
            ['%s gate passes' % gate],
        ))

    tasks.sort(key=lambda task: task['id'])
    topological = _topological_order(tasks)
    _levels, max_parallelism = _calculate_levels(tasks, topological)
    critical_path = _calculate_critical_path(tasks, topological)

    return {
        'tasks': tasks,
        'topological_order': topological,
        'critical_path': critical_path,
        'summary': {
            'task_count': len(tasks),
            'max_parallelism': max_parallelism,
        },
    }


def _topological_order(tasks):
    by_id = {task['id']: task for task in tasks}
    indegree = {}
    dependents = {task_id: [] for task_id in by_id}

    for task in tasks:
        task_id = task['id']
        deps = task['depends_on']
        indegree[task_id] = len(deps)
        for dep in deps:
            if dep not in by_id:
                raise DecomposerError(
                    'MISSING_DEPENDENCY',
                    'missing dependency %s for %s' % (dep, task_id),
                    2,
                )
            dependents[dep].append(task_id)

    heap = [task_id for task_id, degree in indegree.items() if degree == 0]
    heapq.heapify(heap)
    order = []

    while heap:
        task_id = heapq.heappop(heap)
        order.append(task_id)
        for nxt in dependents[task_id]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(heap, nxt)

    if len(order) != len(by_id):
        raise DecomposerError(
            'DEPENDENCY_CYCLE',
            'task dependency cycle detected',
            2,
        )

    return order


def _calculate_levels(tasks, topological):
    by_id = {task['id']: task for task in tasks}
    levels = {}
    counts = {}

    for task_id in topological:
        deps = by_id[task_id]['depends_on']
        if deps:
            level = 1 + max(levels[dep] for dep in deps)
        else:
            level = 0
        levels[task_id] = level
        counts[level] = counts.get(level, 0) + 1

    max_parallelism = max(counts.values()) if counts else 0
    return levels, max_parallelism


def _calculate_critical_path(tasks, topological):
    by_id = {task['id']: task for task in tasks}
    lengths = {}
    sequences = {}

    for task_id in topological:
        deps = by_id[task_id]['depends_on']
        if not deps:
            lengths[task_id] = 1
            sequences[task_id] = [task_id]
            continue

        best_pred_length = max(lengths[dep] for dep in deps)
        prefix = min(
            sequences[dep]
            for dep in deps
            if lengths[dep] == best_pred_length
        )
        lengths[task_id] = best_pred_length + 1
        sequences[task_id] = prefix + [task_id]

    if not lengths:
        return []

    longest = max(lengths.values())
    return min(
        sequences[task_id]
        for task_id, length in lengths.items()
        if length == longest
    )
