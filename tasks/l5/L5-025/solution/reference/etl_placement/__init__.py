'''Multi-region ETL placement planner.'''
from __future__ import annotations
from collections import deque
from decimal import Decimal
from fractions import Fraction
import heapq

__all__ = ['plan']


def _extract_items(value, key):
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, dict) and key in value and isinstance(value[key], (list, tuple)):
        return list(value[key])
    raise ValueError(f'{key} must be a list')


def _require(obj, key, path):
    if key not in obj:
        raise ValueError(f'missing field {path}.{key}')
    return obj[key]


def _as_text(value, path):
    if not isinstance(value, str) or value.strip() == '':
        raise ValueError(f'{path} must be a non-empty string')
    return value


def _as_decimal(value, path, minimum=None, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f'{path} must be a number')
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except Exception as exc:
        raise ValueError(f'{path} must be a valid number') from exc
    if not number.is_finite():
        raise ValueError(f'{path} must be finite')
    if positive and number <= 0:
        raise ValueError(f'{path} must be positive')
    if minimum is not None and number < Decimal(str(minimum)):
        raise ValueError(f'{path} must be >= {minimum}')
    return number


def _as_int(value, path, minimum=None):
    number = _as_decimal(value, path, minimum=minimum)
    if number != number.to_integral_value():
        raise ValueError(f'{path} must be an integer')
    return int(number)


def _as_bool(value, path):
    if not isinstance(value, bool):
        raise ValueError(f'{path} must be a boolean')
    return value


def _as_sequence(value, path):
    if not isinstance(value, (list, tuple)):
        raise ValueError(f'{path} must be a list')
    return list(value)


def _normalize_datasets(raw):
    items = _extract_items(raw, 'datasets')
    datasets = []
    by_id = {}
    for index, item in enumerate(items):
        path = f'datasets[{index}]'
        if not isinstance(item, dict):
            raise ValueError(f'{path} must be an object')
        ident = _as_text(_require(item, 'id', path), f'{path}.id')
        if ident in by_id:
            raise ValueError(f'duplicate dataset id {ident}')
        home_region = _as_text(_require(item, 'home_region', path), f'{path}.home_region')
        size_gb = _as_decimal(_require(item, 'size_gb', path), f'{path}.size_gb', minimum=0)
        classification = _as_text(_require(item, 'classification', path), f'{path}.classification')
        if classification not in {'pii', 'internal', 'public'}:
            raise ValueError(f'invalid classification for dataset {ident}')
        allowed_raw = _as_sequence(_require(item, 'allowed_regions', path), f'{path}.allowed_regions')
        allowed = set()
        for region_index, region in enumerate(allowed_raw):
            allowed.add(_as_text(region, f'{path}.allowed_regions[{region_index}]'))
        dataset = {
            'id': ident,
            'home_region': home_region,
            'size_gb': size_gb,
            'classification': classification,
            'allowed_regions': allowed,
        }
        datasets.append(dataset)
        by_id[ident] = dataset
    return datasets, by_id


def _normalize_resources(raw):
    items = _extract_items(raw, 'resources')
    computes = []
    storages = []
    seen_ids = set()
    for index, item in enumerate(items):
        path = f'resources[{index}]'
        if not isinstance(item, dict):
            raise ValueError(f'{path} must be an object')
        ident = _as_text(_require(item, 'id', path), f'{path}.id')
        if ident in seen_ids:
            raise ValueError(f'duplicate resource id {ident}')
        seen_ids.add(ident)
        kind = _as_text(_require(item, 'kind', path), f'{path}.kind')
        region = _as_text(_require(item, 'region', path), f'{path}.region')
        online = _as_bool(_require(item, 'online', path), f'{path}.online')
        if kind == 'compute':
            compute = {
                'id': ident,
                'region': region,
                'online': online,
                'cpu': _as_decimal(_require(item, 'cpu', path), f'{path}.cpu', minimum=0),
                'mem_gb': _as_decimal(_require(item, 'mem_gb', path), f'{path}.mem_gb', minimum=0),
                'gpu_count': _as_int(_require(item, 'gpu_count', path), f'{path}.gpu_count', minimum=0),
                'price_cents_per_min': _as_decimal(
                    _require(item, 'price_cents_per_min', path),
                    f'{path}.price_cents_per_min',
                    minimum=0,
                ),
                'queue_minutes': _as_decimal(
                    _require(item, 'queue_minutes', path),
                    f'{path}.queue_minutes',
                    minimum=0,
                ),
                'speed': _as_decimal(_require(item, 'speed', path), f'{path}.speed', minimum='0.1'),
                'transfer_cents_per_gb': _as_decimal(
                    _require(item, 'transfer_cents_per_gb', path),
                    f'{path}.transfer_cents_per_gb',
                    minimum=0,
                ),
                'max_jobs': _as_int(_require(item, 'max_jobs', path), f'{path}.max_jobs', minimum=0),
            }
            computes.append(compute)
        elif kind == 'storage':
            storage = {
                'id': ident,
                'region': region,
                'online': online,
                'capacity_gb': _as_decimal(
                    _require(item, 'capacity_gb', path),
                    f'{path}.capacity_gb',
                    positive=True,
                ),
                'used_gb': _as_decimal(_require(item, 'used_gb', path), f'{path}.used_gb', minimum=0),
                'price_cents_per_gb': _as_decimal(
                    _require(item, 'price_cents_per_gb', path),
                    f'{path}.price_cents_per_gb',
                    minimum=0,
                ),
            }
            storages.append(storage)
        else:
            raise ValueError(f'unknown resource kind {kind}')
    return computes, storages


def _normalize_jobs(raw, dataset_by_id):
    items = _extract_items(raw, 'jobs')
    jobs = []
    seen_ids = set()
    for index, item in enumerate(items):
        path = f'jobs[{index}]'
        if not isinstance(item, dict):
            raise ValueError(f'{path} must be an object')
        ident = _as_text(_require(item, 'id', path), f'{path}.id')
        if ident in seen_ids:
            raise ValueError(f'duplicate job id {ident}')
        seen_ids.add(ident)
        priority = _as_decimal(_require(item, 'priority', path), f'{path}.priority')

        input_raw = _as_sequence(_require(item, 'input_datasets', path), f'{path}.input_datasets')
        input_ids = []
        input_objects = []
        for dataset_index, dataset_id_value in enumerate(input_raw):
            dataset_id = _as_text(dataset_id_value, f'{path}.input_datasets[{dataset_index}]')
            if dataset_id not in dataset_by_id:
                raise ValueError(f'unknown dataset {dataset_id}')
            input_ids.append(dataset_id)
            input_objects.append(dataset_by_id[dataset_id])

        output_id = _as_text(_require(item, 'output_dataset', path), f'{path}.output_dataset')
        if output_id not in dataset_by_id:
            raise ValueError(f'unknown dataset {output_id}')
        output_object = dataset_by_id[output_id]

        depends_raw = _as_sequence(_require(item, 'depends_on', path), f'{path}.depends_on')
        depends_on = []
        for dependency_index, dependency in enumerate(depends_raw):
            depends_on.append(_as_text(dependency, f'{path}.depends_on[{dependency_index}]'))

        job = {
            'id': ident,
            'priority': priority,
            'input_datasets': input_ids,
            'output_dataset': output_id,
            'cpu': _as_decimal(_require(item, 'cpu', path), f'{path}.cpu', minimum=0),
            'mem_gb': _as_decimal(_require(item, 'mem_gb', path), f'{path}.mem_gb', minimum=0),
            'gpu_count': _as_int(_require(item, 'gpu_count', path), f'{path}.gpu_count', minimum=0),
            'estimated_minutes': _as_decimal(
                _require(item, 'estimated_minutes', path),
                f'{path}.estimated_minutes',
                minimum=0,
            ),
            'sla_minutes': _as_decimal(
                _require(item, 'sla_minutes', path),
                f'{path}.sla_minutes',
                minimum=0,
            ),
            'max_cost_cents': _as_decimal(
                _require(item, 'max_cost_cents', path),
                f'{path}.max_cost_cents',
                minimum=0,
            ),
            'depends_on': depends_on,
            'all_datasets': list(input_objects) + [output_object],
        }
        jobs.append(job)

    for job in jobs:
        for dependency in job['depends_on']:
            if dependency not in seen_ids:
                raise ValueError(f'unknown dependency job {dependency}')
    return jobs


def _runtime_minutes(estimated_minutes, speed):
    quotient = Fraction(estimated_minutes) / Fraction(speed)
    runtime = (quotient.numerator + quotient.denominator - 1) // quotient.denominator
    return max(1, runtime)


def _to_json_number(number):
    if number == number.to_integral_value():
        return int(number)
    return float(number)


def _region_is_compliant(region, job):
    for dataset in job['all_datasets']:
        if region not in dataset['allowed_regions']:
            return False
    pii_homes = set()
    for dataset in job['all_datasets']:
        if dataset['classification'] == 'pii':
            pii_homes.add(dataset['home_region'])
    if pii_homes:
        if len(pii_homes) != 1:
            return False
        if region not in pii_homes:
            return False
    return True


def _place_job(job, computes, storages, assigned_count, reserved_usage):
    matching_spec = [
        compute
        for compute in computes
        if compute['online']
        and compute['cpu'] >= job['cpu']
        and compute['mem_gb'] >= job['mem_gb']
        and compute['gpu_count'] >= job['gpu_count']
    ]
    if not matching_spec:
        return None, 'no_matching_compute'

    compliant = [
        compute
        for compute in matching_spec
        if _region_is_compliant(compute['region'], job)
    ]
    if not compliant:
        return None, 'compliance_blocked'

    available = [
        compute
        for compute in compliant
        if assigned_count[compute['id']] < compute['max_jobs']
    ]
    if not available:
        return None, 'compute_capacity_exhausted'

    available_regions = {compute['region'] for compute in available}
    online_storages = [
        storage
        for storage in storages
        if storage['online'] and storage['region'] in available_regions
    ]
    if not online_storages:
        return None, 'no_matching_storage'

    output_dataset = job[
        'output_dataset'
    ]
    output_size = next(
        dataset['size_gb']
        for dataset in job['all_datasets']
        if dataset['id'] == output_dataset
    )

    pairs = []
    for compute in available:
        for storage in online_storages:
            if storage['region'] != compute['region']:
                continue
            prospective_usage = storage['used_gb'] + reserved_usage[storage['id']] + output_size
            if prospective_usage <= storage['capacity_gb']:
                pairs.append((compute, storage))
    if not pairs:
        return None, 'storage_capacity_exhausted'

    valid = []
    for compute, storage in pairs:
        runtime = _runtime_minutes(job['estimated_minutes'], compute['speed'])
        total_minutes = compute['queue_minutes'] + Decimal(runtime)
        if total_minutes > job['sla_minutes']:
            continue

        compute_cost = compute['price_cents_per_min'] * Decimal(runtime)
        storage_cost = storage['price_cents_per_gb'] * output_size
        transfer_size = Decimal('0')
        for dataset in job['all_datasets']:
            if dataset['home_region'] != compute['region']:
                transfer_size += dataset['size_gb']
        transfer_cost = compute['transfer_cents_per_gb'] * transfer_size
        total_cost = compute_cost + storage_cost + transfer_cost
        if total_cost > job['max_cost_cents']:
            continue

        valid.append(
            (
                total_cost,
                compute['id'],
                storage['id'],
                compute,
                storage,
                runtime,
                total_minutes,
                compute_cost,
                storage_cost,
                transfer_cost,
            )
        )

    if not valid:
        return None, 'cost_or_sla_exceeded'

    best = min(valid, key=lambda item: (item[0], item[1], item[2]))
    (
        _total_cost_decimal,
        _compute_id,
        _storage_id,
        compute,
        storage,
        runtime,
        total_minutes,
        compute_cost,
        storage_cost,
        transfer_cost,
    ) = best

    compute_cents = _to_json_number(compute_cost)
    storage_cents = _to_json_number(storage_cost)
    transfer_cents = _to_json_number(transfer_cost)
    total_cost_number = compute_cents + storage_cents + transfer_cents

    assignment = {
        'job_id': job['id'],
        'compute_id': compute['id'],
        'storage_id': storage['id'],
        'region': compute['region'],
        'input_datasets': list(job['input_datasets']),
        'output_dataset': job['output_dataset'],
        'runtime_minutes': runtime,
        'total_minutes': _to_json_number(total_minutes),
        'cost_breakdown': {
            'compute_cents': compute_cents,
            'storage_cents': storage_cents,
            'transfer_cents': transfer_cents,
        },
        'total_cost_cents': total_cost_number,
    }
    return assignment, None


def plan(datasets, resources, jobs):
    _dataset_list, dataset_by_id = _normalize_datasets(datasets)
    computes, storages = _normalize_resources(resources)
    job_list = _normalize_jobs(jobs, dataset_by_id)

    job_count = len(job_list)
    job_index = {job['id']: index for index, job in enumerate(job_list)}
    dependents = [[] for _ in range(job_count)]
    indegree = [0] * job_count

    for index, job in enumerate(job_list):
        for dependency_id in job['depends_on']:
            dependency_index = job_index[dependency_id]
            dependents[dependency_index].append(index)
            indegree[index] += 1

    static_indegree = list(indegree)
    ready_for_cycles = deque(
        index for index in range(job_count) if static_indegree[index] == 0
    )
    removed = [False] * job_count
    while ready_for_cycles:
        current = ready_for_cycles.popleft()
        removed[current] = True
        for dependent in dependents[current]:
            static_indegree[dependent] -= 1
            if static_indegree[dependent] == 0:
                ready_for_cycles.append(dependent)

    cycle_blocked = [not removed[index] for index in range(job_count)]
    reasons = [None] * job_count
    for index in range(job_count):
        if cycle_blocked[index]:
            reasons[index] = 'dependency_cycle'

    assigned_count = {compute['id']: 0 for compute in computes}
    reserved_usage = {storage['id']: Decimal('0') for storage in storages}
    status = [None] * job_count
    assignments = []

    dynamic_indegree = list(indegree)
    ready_heap = []
    for index in range(job_count):
        if not cycle_blocked[index] and dynamic_indegree[index] == 0:
            heapq.heappush(ready_heap, (job_list[index]['priority'], index))

    while ready_heap:
        _priority, index = heapq.heappop(ready_heap)
        job = job_list[index]
        dependency_failed = False
        for dependency_id in job['depends_on']:
            dependency_index = job_index[dependency_id]
            if status[dependency_index] != 'success':
                dependency_failed = True
                break

        if dependency_failed:
            status[index] = 'failed'
            reasons[index] = 'dependency_failed'
        else:
            assignment, failure_reason = _place_job(
                job,
                computes,
                storages,
                assigned_count,
                reserved_usage,
            )
            if assignment is None:
                status[index] = 'failed'
                reasons[index] = failure_reason
            else:
                status[index] = 'success'
                assignments.append(assignment)
                assigned_count[assignment['compute_id']] += 1
                output_size = dataset_by_id[assignment['output_dataset']]['size_gb']
                reserved_usage[assignment['storage_id']] += output_size

        for dependent in dependents[index]:
            if cycle_blocked[dependent]:
                continue
            dynamic_indegree[dependent] -= 1
            if dynamic_indegree[dependent] == 0:
                heapq.heappush(
                    ready_heap,
                    (job_list[dependent]['priority'], dependent),
                )

    unassigned = []
    for index, job in enumerate(job_list):
        if reasons[index] is not None:
            unassigned.append({'job_id': job['id'], 'reason': reasons[index]})

    return {'assignments': assignments, 'unassigned': unassigned}
