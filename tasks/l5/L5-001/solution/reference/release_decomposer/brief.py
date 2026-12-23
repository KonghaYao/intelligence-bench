import re
from collections import deque

from .errors import InvalidBrief, UnknownDependency, ComponentCycle

ALLOWED_CHANGES = frozenset(('code', 'config', 'schema', 'docs'))
ALLOWED_GATES = frozenset(('security', 'performance'))
_NAME_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*')


def _fail(message):
    raise InvalidBrief(message)


def validate_brief(data):
    if not isinstance(data, dict):
        _fail('brief must be a JSON object')

    release = data.get('release')
    if not isinstance(release, str) or not release.strip():
        _fail('release must be a non-empty string')

    raw_components = data.get('components')
    if not isinstance(raw_components, list) or not raw_components:
        _fail('components must be a non-empty array')

    seen = set()
    components = []
    for index, item in enumerate(raw_components):
        if not isinstance(item, dict):
            _fail('component at index %d must be an object' % index)

        name = item.get('name')
        if not isinstance(name, str) or _NAME_RE.fullmatch(name) is None:
            _fail('component at index %d has an invalid name' % index)
        if name in seen:
            _fail('duplicate component name: %s' % name)
        seen.add(name)

        owner = item.get('owner')
        if not isinstance(owner, str) or not owner.strip():
            _fail('component %s has an invalid owner' % name)

        changes = item.get('changes')
        if not isinstance(changes, list) or not changes:
            _fail('component %s changes must be a non-empty array' % name)
        normalized_changes = []
        for change in changes:
            if not isinstance(change, str) or change not in ALLOWED_CHANGES:
                _fail('component %s has unknown change: %r' % (name, change))
            normalized_changes.append(change)

        depends_on = item.get('depends_on')
        if not isinstance(depends_on, list):
            _fail('component %s depends_on must be an array' % name)
        normalized_deps = []
        for dep in depends_on:
            if not isinstance(dep, str):
                _fail('component %s depends_on entries must be strings' % name)
            normalized_deps.append(dep)

        feature_flag = item.get('feature_flag')
        if not isinstance(feature_flag, bool):
            _fail('component %s feature_flag must be a boolean' % name)

        components.append({
            'name': name,
            'owner': owner,
            'changes': sorted(set(normalized_changes)),
            'depends_on': sorted(set(normalized_deps)),
            'feature_flag': feature_flag,
        })

    gates = data.get('gates')
    if not isinstance(gates, list):
        _fail('gates must be an array')
    normalized_gates = []
    seen_gates = set()
    for gate in gates:
        if not isinstance(gate, str) or gate not in ALLOWED_GATES:
            _fail('unknown gate: %r' % (gate,))
        if gate in seen_gates:
            _fail('duplicate gate: %s' % gate)
        seen_gates.add(gate)
        normalized_gates.append(gate)

    components.sort(key=lambda item: item['name'])
    normalized_gates.sort()
    return {
        'release': release,
        'components': components,
        'gates': normalized_gates,
    }


def ensure_known_dependencies(brief):
    known = set(component['name'] for component in brief['components'])
    missing = []
    for component in brief['components']:
        for dep in component['depends_on']:
            if dep not in known:
                missing.append('%s->%s' % (component['name'], dep))
    if missing:
        raise UnknownDependency(
            'unknown component dependency: ' + ', '.join(sorted(set(missing)))
        )


def ensure_component_acyclic(brief):
    names = [component['name'] for component in brief['components']]
    indegree = {}
    dependents = {name: [] for name in names}

    for component in brief['components']:
        name = component['name']
        indegree[name] = len(component['depends_on'])
        for dep in component['depends_on']:
            dependents[dep].append(name)

    queue = deque(sorted(name for name in names if indegree[name] == 0))
    processed = 0
    while queue:
        current = queue.popleft()
        processed += 1
        for nxt in sorted(dependents[current]):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)

    if processed != len(names):
        remaining = sorted(name for name in names if indegree[name] > 0)
        raise ComponentCycle(
            'component dependency cycle involving: ' + ', '.join(remaining)
        )
