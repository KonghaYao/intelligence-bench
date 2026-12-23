from collections import deque

from .errors import ValidationError

ALLOWED_KINDS = frozenset((
    'implement',
    'verify',
    'rollback',
    'deploy',
    'migrate',
    'canary',
    'gate',
))


def validate_plan_data(data):
    if not isinstance(data, dict):
        raise ValidationError('INVALID_PLAN', 'plan must be a JSON object')

    tasks = data.get('tasks')
    if not isinstance(tasks, list) or not tasks:
        raise ValidationError('INVALID_PLAN', 'tasks must be a non-empty array')

    task_dependencies = {}
    for index, task in enumerate(tasks):
        if not isinstance(task, dict):
            raise ValidationError(
                'INVALID_PLAN',
                'task at index %d must be an object' % index,
            )

        task_id = task.get('id')
        if not isinstance(task_id, str) or not task_id:
            raise ValidationError(
                'INVALID_PLAN',
                'task at index %d has an invalid id' % index,
            )
        if task_id in task_dependencies:
            raise ValidationError(
                'DUPLICATE_TASK_ID',
                'duplicate task id: %s' % task_id,
            )

        kind = task.get('kind')
        if not isinstance(kind, str) or kind not in ALLOWED_KINDS:
            raise ValidationError(
                'INVALID_KIND',
                'task %s has invalid kind: %r' % (task_id, kind),
            )

        depends_on = task.get('depends_on')
        if not isinstance(depends_on, list):
            raise ValidationError(
                'INVALID_PLAN',
                'task %s depends_on must be an array' % task_id,
            )

        normalized = []
        for dep in depends_on:
            if not isinstance(dep, str):
                raise ValidationError(
                    'INVALID_PLAN',
                    'task %s has a non-string dependency' % task_id,
                )
            normalized.append(dep)
        task_dependencies[task_id] = normalized

    missing = []
    for task_id, deps in task_dependencies.items():
        for dep in deps:
            if dep not in task_dependencies:
                missing.append('%s->%s' % (task_id, dep))
    if missing:
        raise ValidationError(
            'MISSING_DEPENDENCY',
            'missing task dependency: ' + ', '.join(sorted(set(missing))),
        )

    indegree = {}
    dependents = {task_id: [] for task_id in task_dependencies}

    for task_id, deps in task_dependencies.items():
        unique_deps = sorted(set(deps))
        indegree[task_id] = len(unique_deps)
        for dep in unique_deps:
            dependents[dep].append(task_id)

    queue = deque(sorted(
        task_id for task_id, degree in indegree.items() if degree == 0
    ))
    processed = 0

    while queue:
        task_id = queue.popleft()
        processed += 1
        for nxt in sorted(dependents[task_id]):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)

    if processed != len(task_dependencies):
        raise ValidationError(
            'DEPENDENCY_CYCLE',
            'task dependency cycle detected',
        )
