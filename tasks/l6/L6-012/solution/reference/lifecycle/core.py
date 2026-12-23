import json
import os
import tempfile
from collections import Counter, defaultdict


ALLOWED_KINDS = {'function', 'class', 'method', 'field'}
ALLOWED_ACTIONS = {'add', 'deprecate', 'remove', 'signature_break'}
DESTRUCTIVE_ACTIONS = {'remove', 'signature_break'}


class LifecycleError(Exception):
    def __init__(self, code, message):
        self.code = code
        self.message = message
        super().__init__(code + ': ' + message)


def fail(code, message):
    raise LifecycleError(code, message)


def read_json(path):
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            return json.load(handle)
    except Exception as exc:
        fail('INVALID_INPUT', 'cannot read ' + str(path) + ': ' + str(exc))


def write_json_atomic(path, obj):
    text = json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + '\n'
    directory = os.path.dirname(os.path.abspath(path))
    tmp = None
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.lifecycle-', dir=directory)
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(text)
        os.replace(tmp, path)
        tmp = None
    except Exception as exc:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        fail('INVALID_INPUT', 'cannot write ' + str(path) + ': ' + str(exc))


def _nonempty_string(value):
    return isinstance(value, str) and value.strip() != ''


def parse_version(value):
    if not isinstance(value, str):
        fail('INVALID_INPUT', 'version must be a string')
    parts = value.split('.')
    if len(parts) != 2 or not parts[0] or not parts[1]:
        fail('INVALID_INPUT', 'invalid version format: ' + str(value))
    if not parts[0].isdigit() or not parts[1].isdigit():
        fail('INVALID_INPUT', 'invalid version format: ' + str(value))
    return int(parts[0]), int(parts[1])


def canonical_json(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(',', ':')
    )


def validate_surface(surface):
    if not isinstance(surface, dict):
        fail('INVALID_INPUT', 'surface must be an object')
    surface_version = parse_version(surface.get('version'))
    symbols = surface.get('symbols')
    if not isinstance(symbols, list) or len(symbols) == 0:
        fail('INVALID_INPUT', 'surface.symbols must be a non-empty array')

    result = {}
    for item in symbols:
        if not isinstance(item, dict):
            fail('INVALID_INPUT', 'surface symbol must be an object')
        name = item.get('name')
        if not _nonempty_string(name):
            fail('INVALID_INPUT', 'symbol name must be a non-empty string')
        if name in result:
            fail('INVALID_INPUT', 'duplicate surface symbol: ' + name)
        kind = item.get('kind')
        if kind not in ALLOWED_KINDS:
            fail('INVALID_INPUT', 'invalid symbol kind for ' + name)
        parse_version(item.get('since'))
        status = item.get('status')
        if status not in {'active', 'deprecated'}:
            fail('INVALID_INPUT', 'invalid symbol status for ' + name)

        replacement = item.get('replacement')
        if replacement is not None and not _nonempty_string(replacement):
            fail('INVALID_INPUT', 'invalid replacement for ' + name)
        if status == 'active' and replacement is not None:
            fail('INVALID_INPUT', 'active symbol cannot have replacement: ' + name)

        info = {'name': name, 'kind': kind, 'status': status}
        if status == 'deprecated' and replacement is not None:
            info['replacement'] = replacement
        result[name] = info

    return surface_version, result


def validate_policy(policy, surface_version):
    if not isinstance(policy, dict):
        fail('INVALID_INPUT', 'policy must be an object')

    releases = policy.get('releases')
    if not isinstance(releases, list) or len(releases) == 0:
        fail('INVALID_INPUT', 'policy.releases must be a non-empty array')

    parsed_releases = []
    for version in releases:
        parsed_releases.append(parse_version(version))

    for index in range(1, len(parsed_releases)):
        if parsed_releases[index - 1] >= parsed_releases[index]:
            fail('INVALID_INPUT', 'policy.releases must be strictly increasing')

    if parsed_releases[0] <= surface_version:
        fail('INVALID_INPUT', 'release must be later than surface.version')

    gap = policy.get('min_deprecation_gap')
    if type(gap) is not int or gap <= 0:
        fail('INVALID_INPUT', 'min_deprecation_gap must be a positive integer')

    max_changes = policy.get('max_changes_per_release')
    if type(max_changes) is not int or max_changes <= 0:
        fail('INVALID_INPUT', 'max_changes_per_release must be a positive integer')

    max_breaking = policy.get('max_breaking_per_major')
    if type(max_breaking) is not int or max_breaking <= 0:
        fail('INVALID_INPUT', 'max_breaking_per_major must be a positive integer')

    changes = policy.get('changes')
    if not isinstance(changes, list) or len(changes) == 0:
        fail('INVALID_INPUT', 'policy.changes must be a non-empty array')

    for change in changes:
        if not isinstance(change, dict):
            fail('INVALID_INPUT', 'policy change must be an object')
        symbol = change.get('symbol')
        if not _nonempty_string(symbol):
            fail('INVALID_INPUT', 'change symbol must be a non-empty string')
        action = change.get('action')
        if action not in ALLOWED_ACTIONS:
            fail('INVALID_INPUT', 'invalid action for ' + symbol)

        if action == 'add':
            if change.get('kind') not in ALLOWED_KINDS:
                fail('INVALID_INPUT', 'add requires a valid kind: ' + symbol)
        elif action == 'signature_break':
            if not _nonempty_string(change.get('new_signature')):
                fail('INVALID_INPUT', 'signature_break requires new_signature: ' + symbol)
        elif action == 'deprecate':
            replacement = change.get('replacement')
            if replacement is not None and not _nonempty_string(replacement):
                fail('INVALID_INPUT', 'invalid replacement for ' + symbol)

    return parsed_releases


def build_model(surface, policy):
    surface_version, surface_symbols = validate_surface(surface)
    release_tuples = validate_policy(policy, surface_version)
    versions = list(policy['releases'])
    changes = list(policy['changes'])

    compatibilities = []
    previous_major = surface_version[0]
    for major, minor in release_tuples:
        compatibilities.append('major' if major > previous_major else 'minor')
        previous_major = major

    kinds = {}
    for name, info in surface_symbols.items():
        kinds[name] = info['kind']

    adds_by_symbol = {}
    for change in changes:
        if change['action'] == 'add':
            symbol = change['symbol']
            if symbol in surface_symbols:
                fail('INVALID_INPUT', 'cannot add existing symbol: ' + symbol)
            if symbol in adds_by_symbol:
                fail('INVALID_INPUT', 'duplicate add for symbol: ' + symbol)
            adds_by_symbol[symbol] = change
            kinds[symbol] = change['kind']

    for change in changes:
        if change['action'] != 'add' and change['symbol'] not in kinds:
            fail('UNKNOWN_SYMBOL', change['symbol'])

    deprecates_by_symbol = {}
    removes_by_symbol = {}
    for change in changes:
        symbol = change['symbol']
        action = change['action']
        if action == 'deprecate':
            if symbol in deprecates_by_symbol:
                fail('INVALID_INPUT', 'duplicate deprecate for symbol: ' + symbol)
            if symbol in surface_symbols and surface_symbols[symbol]['status'] == 'deprecated':
                fail('INVALID_INPUT', 'symbol is already deprecated: ' + symbol)
            deprecates_by_symbol[symbol] = change
        elif action == 'remove':
            if symbol in removes_by_symbol:
                fail('INVALID_INPUT', 'duplicate remove for symbol: ' + symbol)
            removes_by_symbol[symbol] = change

    for change in changes:
        action = change['action']
        if action not in DESTRUCTIVE_ACTIONS:
            continue
        symbol = change['symbol']
        surface_info = surface_symbols.get(symbol)
        already_deprecated = (
            surface_info is not None and surface_info['status'] == 'deprecated'
        )
        if not already_deprecated and symbol not in deprecates_by_symbol:
            fail('MISSING_DEPRECATION', symbol)

    replacements = {}

    def register_replacement(source, target):
        if not _nonempty_string(target):
            fail('UNKNOWN_REPLACEMENT', str(target))
        if target not in kinds:
            fail('UNKNOWN_REPLACEMENT', target)
        if kinds[target] != kinds[source]:
            fail('UNKNOWN_REPLACEMENT', target + ' type mismatch for ' + source)
        replacements[source] = target

    for name, info in surface_symbols.items():
        if info['status'] == 'deprecated' and info.get('replacement') is not None:
            register_replacement(name, info['replacement'])

    for change in changes:
        if change['action'] == 'deprecate' and change.get('replacement') is not None:
            register_replacement(change['symbol'], change['replacement'])

    colors = {}

    def visit(node):
        colors[node] = 1
        target = replacements.get(node)
        if target is not None:
            state = colors.get(target, 0)
            if state == 1:
                fail('REPLACEMENT_CYCLE', node + ' -> ' + target)
            if state == 0:
                visit(target)
        colors[node] = 2

    for node in sorted(replacements):
        if colors.get(node, 0) == 0:
            visit(node)

    return {
        'surface_version': surface_version,
        'surface_symbols': surface_symbols,
        'kinds': kinds,
        'release_tuples': release_tuples,
        'versions': versions,
        'compatibilities': compatibilities,
        'changes': changes,
        'adds_by_symbol': adds_by_symbol,
        'deprecates_by_symbol': deprecates_by_symbol,
        'removes_by_symbol': removes_by_symbol,
        'replacements': replacements,
    }


def _change_sort_key(change):
    return (
        change.get('symbol', ''),
        change.get('action', ''),
        canonical_json(change),
    )


def run_plan(surface, policy):
    model = build_model(surface, policy)
    versions = model['versions']
    compatibilities = model['compatibilities']
    changes = model['changes']
    surface_symbols = model['surface_symbols']
    deprecates_by_symbol = model['deprecates_by_symbol']
    gap = policy['min_deprecation_gap']
    max_changes = policy['max_changes_per_release']
    max_breaking = policy['max_breaking_per_major']

    rank = {'add': 0, 'deprecate': 1, 'remove': 2, 'signature_break': 3}
    records = []
    for original_index, change in enumerate(changes):
        records.append({'change': change, 'original_index': original_index})
    records.sort(
        key=lambda record: (
            rank[record['change']['action']],
            record['change']['symbol'],
            record['change']['action'],
            record['original_index'],
        )
    )

    add_positions = {}
    deprecate_positions = {}
    for position, record in enumerate(records):
        change = record['change']
        if change['action'] == 'add':
            add_positions[change['symbol']] = position
        elif change['action'] == 'deprecate':
            deprecate_positions[change['symbol']] = position

    release_count = len(versions)
    selected = [None] * len(records)
    changes_per_release = [0] * release_count
    breaking_per_release = [0] * release_count

    def search(position):
        if position == len(records):
            return True

        change = records[position]['change']
        symbol = change['symbol']
        action = change['action']
        surface_info = surface_symbols.get(symbol)

        for release_index in range(release_count):
            if action in DESTRUCTIVE_ACTIONS and compatibilities[release_index] != 'major':
                continue

            if changes_per_release[release_index] >= max_changes:
                continue

            if action in DESTRUCTIVE_ACTIONS:
                if breaking_per_release[release_index] >= max_breaking:
                    continue

            if action != 'add' and symbol in add_positions:
                add_index = selected[add_positions[symbol]]
                if add_index is None or release_index < add_index:
                    continue

            if action == 'deprecate':
                replacement = change.get('replacement')
                if replacement is not None and replacement in add_positions:
                    add_index = selected[add_positions[replacement]]
                    if add_index is None or release_index < add_index:
                        continue

            if action in DESTRUCTIVE_ACTIONS:
                already_deprecated = (
                    surface_info is not None
                    and surface_info['status'] == 'deprecated'
                )
                if not already_deprecated:
                    deprecate_position = deprecate_positions.get(symbol)
                    if deprecate_position is None:
                        continue
                    deprecate_index = selected[deprecate_position]
                    if deprecate_index is None:
                        continue
                    if release_index - deprecate_index < gap:
                        continue

            if action == 'remove':
                replacement = None
                if surface_info is not None and surface_info['status'] == 'deprecated':
                    replacement = surface_info.get('replacement')
                elif symbol in deprecates_by_symbol:
                    replacement = deprecates_by_symbol[symbol].get('replacement')
                if replacement is not None and replacement in add_positions:
                    add_index = selected[add_positions[replacement]]
                    if add_index is None or release_index < add_index:
                        continue

            selected[position] = release_index
            changes_per_release[release_index] += 1
            is_breaking = action in DESTRUCTIVE_ACTIONS
            if is_breaking:
                breaking_per_release[release_index] += 1

            if search(position + 1):
                return True

            if is_breaking:
                breaking_per_release[release_index] -= 1
            changes_per_release[release_index] -= 1
            selected[position] = None

        return False

    if not search(0):
        fail('INFEASIBLE_ROADMAP', 'no schedule satisfies the policy constraints')

    scheduled = [[] for _ in range(release_count)]
    for position, record in enumerate(records):
        release_index = selected[position]
        change_copy = dict(record['change'])
        change_copy['release'] = versions[release_index]
        scheduled[release_index].append(change_copy)

    release_entries = []
    for index, version in enumerate(versions):
        release_changes = sorted(scheduled[index], key=_change_sort_key)
        breaking_count = sum(
            1 for change in release_changes
            if change['action'] in DESTRUCTIVE_ACTIONS
        )
        release_entries.append({
            'version': version,
            'compat': compatibilities[index],
            'changes': release_changes,
            'breaking_count': breaking_count,
        })

    eol = {}
    total_breaking = 0
    for release_entry in release_entries:
        for change in release_entry['changes']:
            action = change['action']
            if action == 'remove':
                eol[change['symbol']] = release_entry['version']
            if action in DESTRUCTIVE_ACTIONS:
                total_breaking += 1

    statuses = {}
    for name, info in surface_symbols.items():
        statuses[name] = info['status']
    for symbol in sorted(model['adds_by_symbol']):
        statuses[symbol] = 'active'

    for release_entry in release_entries:
        for change in release_entry['changes']:
            action = change['action']
            symbol = change['symbol']
            if action == 'add':
                statuses[symbol] = 'active'
            elif action == 'deprecate':
                statuses[symbol] = 'deprecated'
            elif action == 'remove':
                statuses.pop(symbol, None)

    final_active = sorted(
        name for name, status in statuses.items() if status == 'active'
    )

    return {
        'releases': release_entries,
        'eol': eol,
        'summary': {
            'total_changes': len(changes),
            'total_breaking': total_breaking,
            'final_active_symbols': final_active,
        },
        'known_symbols': sorted(model['kinds']),
        'replacements': dict(sorted(model['replacements'].items())),
        'initial_version': surface['version'],
    }


def validate_roadmap_data(roadmap, surface, policy):
    model = build_model(surface, policy)

    def invalid(message):
        fail('INVALID_ROADMAP', message)

    if not isinstance(roadmap, dict):
        invalid('roadmap must be an object')

    releases = roadmap.get('releases')
    expected_versions = model['versions']
    if not isinstance(releases, list):
        invalid('releases must be an array')
    if len(releases) != len(expected_versions):
        invalid('release count mismatch')

    scheduled_entries = []
    roadmap_counter = Counter()

    for index, release in enumerate(releases):
        if not isinstance(release, dict):
            invalid('release entry must be an object')
        version = release.get('version')
        expected_version = expected_versions[index]
        if version != expected_version:
            invalid('release coverage mismatch at index ' + str(index))
        if release.get('compat') != model['compatibilities'][index]:
            invalid('invalid compat for release ' + expected_version)

        release_changes = release.get('changes')
        if not isinstance(release_changes, list):
            invalid('changes must be an array for release ' + expected_version)
        if len(release_changes) > policy['max_changes_per_release']:
            invalid('capacity exceeded for release ' + expected_version)

        breaking_count = 0
        for change in release_changes:
            if not isinstance(change, dict):
                invalid('change must be an object')
            action = change.get('action')
            if action not in ALLOWED_ACTIONS:
                invalid('invalid action in roadmap')
            if change.get('release') != expected_version:
                invalid('change release field mismatch in ' + expected_version)

            stripped = dict(change)
            stripped.pop('release', None)
            roadmap_counter[canonical_json(stripped)] += 1

            is_breaking = action in DESTRUCTIVE_ACTIONS
            if is_breaking:
                breaking_count += 1
                if release.get('compat') != 'major':
                    invalid('breaking action in minor release ' + expected_version)

            scheduled_entries.append({
                'symbol': change.get('symbol'),
                'action': action,
                'change': change,
                'release_index': index,
                'version': expected_version,
            })

        if release.get('breaking_count') != breaking_count:
            invalid('breaking_count mismatch for release ' + expected_version)
        if breaking_count > policy['max_breaking_per_major']:
            invalid('breaking capacity exceeded for release ' + expected_version)

    policy_counter = Counter(
        canonical_json(change) for change in model['changes']
    )
    if roadmap_counter != policy_counter:
        invalid('scheduled changes do not match policy changes')

    add_release = {}
    deprecate_release = {}
    remove_release = {}

    for entry in scheduled_entries:
        symbol = entry['symbol']
        action = entry['action']
        release_index = entry['release_index']
        if action == 'add':
            if symbol in add_release:
                invalid('duplicate add in roadmap')
            add_release[symbol] = release_index
        elif action == 'deprecate':
            if symbol in deprecate_release:
                invalid('duplicate deprecate in roadmap')
            deprecate_release[symbol] = release_index
        elif action == 'remove':
            if symbol in remove_release:
                invalid('duplicate remove in roadmap')
            remove_release[symbol] = release_index

    for entry in scheduled_entries:
        symbol = entry['symbol']
        action = entry['action']
        release_index = entry['release_index']

        if action != 'add' and symbol in add_release:
            if release_index < add_release[symbol]:
                invalid('action precedes add for ' + str(symbol))

        if action not in DESTRUCTIVE_ACTIONS:
            continue

        surface_info = model['surface_symbols'].get(symbol)
        already_deprecated = (
            surface_info is not None and surface_info['status'] == 'deprecated'
        )
        if not already_deprecated:
            if symbol not in deprecate_release:
                invalid('missing deprecation for ' + str(symbol))
            if release_index - deprecate_release[symbol] < policy['min_deprecation_gap']:
                invalid('deprecation gap violated for ' + str(symbol))

    for entry in scheduled_entries:
        if entry['action'] != 'deprecate':
            continue
        replacement = entry['change'].get('replacement')
        if replacement is not None and replacement in add_release:
            if add_release[replacement] > entry['release_index']:
                invalid('replacement introduced after deprecation')

    for symbol, info in model['surface_symbols'].items():
        replacement = info.get('replacement')
        if replacement is None:
            continue
        if replacement in add_release and symbol in remove_release:
            if add_release[replacement] > remove_release[symbol]:
                invalid('replacement introduced after removal for ' + symbol)

    expected_eol = {
        symbol: expected_versions[release_index]
        for symbol, release_index in remove_release.items()
    }
    eol = roadmap.get('eol')
    if not isinstance(eol, dict) or eol != expected_eol:
        invalid('eol mapping mismatch')

    return True


def _step_sort_key(step):
    return (
        step.get('site', ''),
        step.get('from', ''),
        step.get('at_release', ''),
        step.get('action', ''),
        step.get('to', ''),
    )


def _unresolved_sort_key(item):
    return (item.get('site', ''), item.get('from', ''), item.get('reason', ''))


def _default_state():
    return {
        'processed': [],
        'all_steps': [],
        'unresolved': [],
        'milestones': {},
        'pending': [],
    }


def _load_state(path, versions):
    if not os.path.exists(path):
        return _default_state()

    data = read_json(path)
    if not isinstance(data, dict):
        fail('INVALID_INPUT', 'state must be an object')

    processed = data.get('processed')
    all_steps = data.get('all_steps')
    unresolved = data.get('unresolved')
    milestones = data.get('milestones')
    pending = data.get('pending', [])

    if not isinstance(processed, list):
        fail('INVALID_INPUT', 'state.processed must be an array')
    if not isinstance(all_steps, list):
        fail('INVALID_INPUT', 'state.all_steps must be an array')
    if not isinstance(unresolved, list):
        fail('INVALID_INPUT', 'state.unresolved must be an array')
    if not isinstance(milestones, dict):
        fail('INVALID_INPUT', 'state.milestones must be an object')
    if not isinstance(pending, list):
        fail('INVALID_INPUT', 'state.pending must be an array')

    if len(processed) > len(versions):
        fail('INVALID_INPUT', 'state contains too many processed milestones')
    if processed != versions[:len(processed)]:
        fail('INVALID_INPUT', 'state processed milestones are not a valid prefix')

    return {
        'processed': list(processed),
        'all_steps': list(all_steps),
        'unresolved': list(unresolved),
        'milestones': dict(milestones),
        'pending': list(pending),
    }


def run_migrate(roadmap, usage, target, state_path):
    if not isinstance(roadmap, dict):
        fail('INVALID_INPUT', 'roadmap must be an object')
    releases = roadmap.get('releases')
    if not isinstance(releases, list) or len(releases) == 0:
        fail('INVALID_INPUT', 'roadmap.releases must be a non-empty array')

    versions = []
    for release in releases:
        if not isinstance(release, dict):
            fail('INVALID_INPUT', 'invalid roadmap release')
        version = release.get('version')
        parse_version(version)
        versions.append(version)

    if len(set(versions)) != len(versions):
        fail('INVALID_INPUT', 'duplicate roadmap versions')
    if target not in versions:
        fail('INVALID_INPUT', 'target version is not in roadmap releases')

    if not isinstance(usage, dict) or not isinstance(usage.get('usages'), list):
        fail('INVALID_INPUT', 'usage.usages must be an array')

    known_symbols = set()
    known_field = roadmap.get('known_symbols')
    if isinstance(known_field, list):
        for item in known_field:
            if isinstance(item, str):
                known_symbols.add(item)

    eol = roadmap.get('eol')
    if not isinstance(eol, dict):
        fail('INVALID_INPUT', 'roadmap.eol must be an object')
    for symbol in eol:
        known_symbols.add(symbol)

    replacements = {}
    replacement_field = roadmap.get('replacements')
    if isinstance(replacement_field, dict):
        for source, replacement in replacement_field.items():
            replacements[source] = replacement
            known_symbols.add(source)
            if isinstance(replacement, str):
                known_symbols.add(replacement)

    destructive_symbols = set()
    removed_symbols = set(eol.keys())
    for release in releases:
        release_changes = release.get('changes')
        if not isinstance(release_changes, list):
            fail('INVALID_INPUT', 'roadmap release changes must be an array')
        for change in release_changes:
            if not isinstance(change, dict):
                fail('INVALID_INPUT', 'roadmap change must be an object')
            symbol = change.get('symbol')
            if isinstance(symbol, str):
                known_symbols.add(symbol)
            action = change.get('action')
            if action in DESTRUCTIVE_ACTIONS:
                if isinstance(symbol, str):
                    destructive_symbols.add(symbol)
                if action == 'remove' and isinstance(symbol, str):
                    removed_symbols.add(symbol)
            if action == 'deprecate' and change.get('replacement') is not None:
                replacements[change['symbol']] = change['replacement']
                known_symbols.add(change['symbol'])
                known_symbols.add(change['replacement'])
            if action == 'remove' and change.get('replacement') is not None:
                replacements[change['symbol']] = change['replacement']
                known_symbols.add(change['symbol'])
                known_symbols.add(change['replacement'])

    summary = roadmap.get('summary')
    if isinstance(summary, dict):
        final_active = summary.get('final_active_symbols')
        if isinstance(final_active, list):
            for symbol in final_active:
                if isinstance(symbol, str):
                    known_symbols.add(symbol)

    usages_by_symbol = defaultdict(list)
    for item in usage['usages']:
        if not isinstance(item, dict):
            fail('INVALID_INPUT', 'usage item must be an object')
        site = item.get('site')
        symbol = item.get('symbol')
        if not isinstance(site, str) or not isinstance(symbol, str):
            fail('INVALID_INPUT', 'usage site and symbol must be strings')
        if symbol not in known_symbols:
            fail('UNKNOWN_SYMBOL', symbol)
        usages_by_symbol[symbol].append(site)

    state = _load_state(state_path, versions)
    target_index = versions.index(target)
    processed_count = len(state['processed'])

    def unresolved_item(site, symbol):
        return {'site': site, 'from': symbol, 'reason': 'NO_REPLACEMENT'}

    def resolve_rename(site, symbol, at_release):
        if not replacements.get(symbol):
            return None

        chain = [symbol]
        seen = {symbol}
        current = symbol

        while replacements.get(current):
            nxt = replacements[current]
            if not isinstance(nxt, str):
                fail('INVALID_INPUT', 'invalid replacement in roadmap')
            if nxt in seen:
                fail('INVALID_INPUT', 'replacement cycle in roadmap')
            chain.append(nxt)
            seen.add(nxt)
            current = nxt

        if current in removed_symbols:
            return None

        return {
            'site': site,
            'from': symbol,
            'to': current,
            'chain': chain,
            'at_release': at_release,
            'action': 'rename',
        }

    state_changed = False
    milestone_version = None
    new_steps = []

    if processed_count < len(versions) and processed_count <= target_index:
        current_index = processed_count
        milestone_version = versions[current_index]
        release_changes = releases[current_index].get('changes', [])

        pending_keep = []
        for pending_item in state['pending']:
            if not isinstance(pending_item, dict):
                fail('INVALID_INPUT', 'invalid pending entry in state')
            dep_version = pending_item.get('release')
            symbol = pending_item.get('symbol')
            if dep_version not in versions or not isinstance(symbol, str):
                fail('INVALID_INPUT', 'invalid pending deprecation')
            dep_index = versions.index(dep_version)
            if current_index > dep_index and target_index > dep_index:
                for site in usages_by_symbol.get(symbol, []):
                    step = resolve_rename(site, symbol, dep_version)
                    if step is None:
                        state['unresolved'].append(unresolved_item(site, symbol))
                    else:
                        new_steps.append(step)
            else:
                pending_keep.append(pending_item)

        current_new_unresolved = []

        for change in release_changes:
            action = change.get('action')
            symbol = change.get('symbol')
            if action == 'remove':
                for site in usages_by_symbol.get(symbol, []):
                    step = resolve_rename(site, symbol, milestone_version)
                    if step is None:
                        item = unresolved_item(site, symbol)
                        current_new_unresolved.append(item)
                        state['unresolved'].append(item)
                    else:
                        new_steps.append(step)
            elif action == 'signature_break':
                for site in usages_by_symbol.get(symbol, []):
                    new_steps.append({
                        'site': site,
                        'from': symbol,
                        'to': symbol,
                        'chain': [symbol],
                        'at_release': milestone_version,
                        'action': 'signature_break_update',
                        'manual_review': True,
                        'new_signature': change.get('new_signature'),
                    })

        pending_new = list(pending_keep)
        existing_pending = {
            (item.get('symbol'), item.get('release'))
            for item in pending_new
            if isinstance(item, dict)
        }
        for change in release_changes:
            if change.get('action') != 'deprecate':
                continue
            symbol = change.get('symbol')
            if symbol in destructive_symbols:
                continue
            key = (symbol, milestone_version)
            if key not in existing_pending:
                pending_new.append({
                    'symbol': symbol,
                    'release': milestone_version,
                })
                existing_pending.add(key)

        pending_new.sort(
            key=lambda item: (
                item.get('release', ''), item.get('symbol', '')
            )
        )

        new_steps.sort(key=_step_sort_key)
        current_new_unresolved.sort(key=_unresolved_sort_key)

        state['all_steps'].extend(new_steps)
        state['all_steps'].sort(key=_step_sort_key)
        state['unresolved'].sort(key=_unresolved_sort_key)
        state['processed'].append(milestone_version)
        state['milestones'][milestone_version] = {
            'new_steps': new_steps,
            'new_unresolved': current_new_unresolved,
        }
        state['pending'] = pending_new
        state_changed = True

    elif processed_count > 0 and target_index == processed_count - 1:
        milestone_version = versions[processed_count - 1]
        milestone = state['milestones'].get(milestone_version)
        if not isinstance(milestone, dict):
            fail('INVALID_INPUT', 'missing recorded milestone in state')
        new_steps = list(milestone.get('new_steps', []))
        new_steps.sort(key=_step_sort_key)
        state_changed = False

    else:
        fail('MILESTONE_SKIPPED', 'target skips or goes behind the current milestone')

    processed_after = len(state['processed'])
    status = 'COMPLETE' if processed_after > target_index else 'RUNNING'

    output = {
        'milestone': milestone_version,
        'new_steps': sorted(new_steps, key=_step_sort_key),
        'all_steps': sorted(state['all_steps'], key=_step_sort_key),
        'unresolved': sorted(state['unresolved'], key=_unresolved_sort_key),
        'status': status,
    }

    return output, state, state_changed
