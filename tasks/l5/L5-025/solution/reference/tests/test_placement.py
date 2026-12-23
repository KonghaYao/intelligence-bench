from copy import deepcopy
import unittest
from etl_placement import plan


def _dataset(ident, region='us', size=1, classification='public', allowed=None):
    if allowed is None:
        allowed = [region]
    return {
        'id': ident,
        'home_region': region,
        'size_gb': size,
        'classification': classification,
        'allowed_regions': list(allowed),
    }


def _compute(ident, region='us', **overrides):
    base = {
        'id': ident,
        'kind': 'compute',
        'region': region,
        'cpu': 8,
        'mem_gb': 16,
        'gpu_count': 0,
        'price_cents_per_min': 1,
        'queue_minutes': 0,
        'speed': 1,
        'transfer_cents_per_gb': 0,
        'max_jobs': 10,
        'online': True,
    }
    base.update(overrides)
    return base


def _storage(ident, region='us', **overrides):
    base = {
        'id': ident,
        'kind': 'storage',
        'region': region,
        'capacity_gb': 100,
        'used_gb': 0,
        'price_cents_per_gb': 1,
        'online': True,
    }
    base.update(overrides)
    return base


def _job(ident, inputs, output, priority=1, depends_on=None, **overrides):
    base = {
        'id': ident,
        'priority': priority,
        'input_datasets': list(inputs),
        'output_dataset': output,
        'cpu': 2,
        'mem_gb': 4,
        'gpu_count': 0,
        'estimated_minutes': 10,
        'sla_minutes': 100,
        'max_cost_cents': 10000,
        'depends_on': list(depends_on or []),
    }
    base.update(overrides)
    return base


class PlacementTests(unittest.TestCase):
    def test_pii_locks_compute_and_storage_region(self):
        datasets = [
            _dataset('pi', region='eu', size=10, classification='pii', allowed=['eu']),
            _dataset('out', region='eu', size=2, classification='internal', allowed=['eu', 'us']),
        ]
        resources = [
            _compute('c-eu', region='eu', price_cents_per_min=10),
            _compute('c-us', region='us', price_cents_per_min=0),
            _storage('s-eu', region='eu', price_cents_per_gb=20),
            _storage('s-us', region='us', price_cents_per_gb=0),
        ]
        jobs = [_job('j', ['pi'], 'out')]
        result = plan(datasets, resources, jobs)
        self.assertEqual(result['unassigned'], [])
        self.assertEqual(len(result['assignments']), 1)
        assignment = result['assignments'][0]
        self.assertEqual(assignment['region'], 'eu')
        self.assertEqual(assignment['compute_id'], 'c-eu')
        self.assertEqual(assignment['storage_id'], 's-eu')

    def test_cost_sla_runtime_and_breakdown(self):
        datasets = [_dataset('inp', size=1), _dataset('out', size=2)]
        resources = [
            _compute('c-fast', speed=2, price_cents_per_min=1, queue_minutes=0),
            _compute('c-slow', speed=1, price_cents_per_min=0, queue_minutes=20),
            _storage('s-cheap', price_cents_per_gb=1),
            _storage('s-expensive', price_cents_per_gb=5),
        ]
        jobs = [_job('j', ['inp'], 'out', estimated_minutes=10, sla_minutes=20)]
        result = plan(datasets, resources, jobs)
        assignment = result['assignments'][0]
        self.assertEqual(assignment['compute_id'], 'c-fast')
        self.assertEqual(assignment['storage_id'], 's-cheap')
        self.assertEqual(assignment['runtime_minutes'], 5)
        self.assertEqual(assignment['total_minutes'], 5)
        breakdown = assignment['cost_breakdown']
        self.assertEqual(breakdown['compute_cents'], 5)
        self.assertEqual(breakdown['storage_cents'], 2)
        self.assertEqual(breakdown['transfer_cents'], 0)
        self.assertEqual(
            breakdown['compute_cents']
            + breakdown['storage_cents']
            + breakdown['transfer_cents'],
            assignment['total_cost_cents'],
        )
        self.assertEqual(assignment['total_cost_cents'], 7)

    def test_capacity_accumulation_and_dependency_failure(self):
        datasets = [
            _dataset('inp'),
            _dataset('o1', size=6),
            _dataset('o2', size=6),
            _dataset('o3', size=6),
            _dataset('o4', size=6),
        ]
        resources = [
            _compute('c', max_jobs=3),
            _storage('s1', capacity_gb=10, price_cents_per_gb=1),
            _storage('s2', capacity_gb=10, price_cents_per_gb=10),
        ]
        jobs = [
            _job('j1', ['inp'], 'o1', priority=1),
            _job('j2', ['inp'], 'o2', priority=2, depends_on=['j1']),
            _job('j3', ['inp'], 'o3', priority=3, depends_on=['j2']),
            _job('j4', ['inp'], 'o4', priority=4, depends_on=['j3']),
        ]
        result = plan(datasets, resources, jobs)
        self.assertEqual(
            [(item['job_id'], item['storage_id']) for item in result['assignments']],
            [('j1', 's1'), ('j2', 's2')],
        )
        self.assertEqual(
            result['unassigned'],
            [
                {'job_id': 'j3', 'reason': 'storage_capacity_exhausted'},
                {'job_id': 'j4', 'reason': 'dependency_failed'},
            ],
        )

    def test_dependency_cycle_blocks_cycle_and_dependents(self):
        datasets = [_dataset('inp'), _dataset('out')]
        resources = [_compute('c', max_jobs=10), _storage('s')]
        jobs = [
            _job('A', ['inp'], 'out', depends_on=['B']),
            _job('B', ['inp'], 'out', depends_on=['A']),
            _job('C', ['inp'], 'out', depends_on=['A']),
            _job('D', ['inp'], 'out'),
        ]
        result = plan(datasets, resources, jobs)
        self.assertEqual([item['job_id'] for item in result['assignments']], ['D'])
        self.assertEqual(
            result['unassigned'],
            [
                {'job_id': 'A', 'reason': 'dependency_cycle'},
                {'job_id': 'B', 'reason': 'dependency_cycle'},
                {'job_id': 'C', 'reason': 'dependency_cycle'},
            ],
        )

    def test_reason_categories_and_priority(self):
        base_datasets = [_dataset('inp'), _dataset('out')]

        def get_reason(resources, datasets=None, job_overrides=None):
            chosen_datasets = datasets or base_datasets
            chosen_job = _job('j', ['inp'], 'out', **(job_overrides or {}))
            result = plan(chosen_datasets, resources, [chosen_job])
            self.assertEqual(result['assignments'], [])
            self.assertEqual(len(result['unassigned']), 1)
            return result['unassigned'][0]['reason']

        self.assertEqual(
            get_reason(
                [_compute('c', cpu=1), _storage('s')],
                job_overrides={'cpu': 2},
            ),
            'no_matching_compute',
        )
        compliance_datasets = [_dataset('inp', allowed=['eu']), _dataset('out')]
        self.assertEqual(
            get_reason([_compute('c'), _storage('s')], datasets=compliance_datasets),
            'compliance_blocked',
        )
        self.assertEqual(
            get_reason([_compute('c', max_jobs=0)]),
            'compute_capacity_exhausted',
        )
        self.assertEqual(
            get_reason([_compute('c')]),
            'no_matching_storage',
        )
        self.assertEqual(
            get_reason(
                [_compute('c'), _storage('s', capacity_gb=5, used_gb=5)]
            ),
            'storage_capacity_exhausted',
        )
        self.assertEqual(
            get_reason(
                [_compute('c'), _storage('s')],
                job_overrides={'max_cost_cents': 0},
            ),
            'cost_or_sla_exceeded',
        )

    def test_inputs_not_mutated_and_result_deterministic(self):
        datasets = [_dataset('inp'), _dataset('out')]
        resources = [_compute('c'), _storage('s')]
        jobs = [_job('j', ['inp'], 'out')]
        datasets_before = deepcopy(datasets)
        resources_before = deepcopy(resources)
        jobs_before = deepcopy(jobs)

        first = plan(datasets, resources, jobs)
        second = plan(datasets, resources, jobs)

        self.assertEqual(first, second)
        self.assertEqual(datasets, datasets_before)
        self.assertEqual(resources, resources_before)
        self.assertEqual(jobs, jobs_before)

    def test_invalid_configuration_raises_value_error(self):
        datasets = [_dataset('inp'), _dataset('out')]
        valid_job = _job('j', ['inp'], 'out')

        with self.assertRaises(ValueError):
            plan(
                datasets,
                [_compute('c'), _storage('s', capacity_gb=0)],
                [valid_job],
            )

        with self.assertRaises(ValueError):
            plan(
                datasets,
                [_compute('c'), _storage('s')],
                [_job('j', ['missing'], 'out')],
            )

        broken_compute = _compute('c')
        del broken_compute['speed']
        with self.assertRaises(ValueError):
            plan(
                datasets,
                [broken_compute, _storage('s')],
                [valid_job],
            )


if __name__ == '__main__':
    unittest.main()
