import json
import tempfile
import unittest
from pathlib import Path

from featflow import Registry, ReplayRunner


class FeatflowSmokeTest(unittest.TestCase):
    def test_boundary_dedup_and_parity(self):
        scenario = {
            'features': [
                {'name': 'c', 'agg': 'count', 'window': 10},
                {'name': 's', 'agg': 'sum', 'window': 10},
                {'name': 'm', 'agg': 'max', 'window': 10},
                {'name': 'l', 'agg': 'last', 'window': 10},
            ],
            'allowed_lateness': 5,
            'events': [
                {'event_id': 'a', 'entity_id': 'e1', 'event_time': 10, 'arrival_time': 10, 'type': 'x', 'value': 4},
                {'event_id': 'a', 'entity_id': 'e1', 'event_time': 10, 'arrival_time': 11, 'type': 'x', 'value': 99},
                {'event_id': 'b', 'entity_id': 'e1', 'event_time': 2, 'arrival_time': 12, 'type': 'x', 'value': 8},
                {'event_id': 'd', 'entity_id': 'e1', 'event_time': 11, 'arrival_time': 12, 'type': 'x', 'value': 7},
            ],
            'queries': [
                {'after_event': 2, 'feature': 'c', 'entity_id': 'e1'},
                {'after_event': 2, 'feature': 'm', 'entity_id': 'e1'},
                {'after_event': 2, 'feature': 'l', 'entity_id': 'e1'},
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / 'scenario.json'
            sp.write_text(json.dumps(scenario), encoding='utf-8')
            summary = ReplayRunner(sp, Path(td) / 'run').run()
            self.assertEqual(summary['parity_mismatches'], 0)
            self.assertIn('hot_latency_ticks_p95', summary)
            self.assertTrue(Path(td, 'run', 'summary.json').exists())

    def test_migrate_idempotent_and_switch(self):
        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / 'registry.json'
            rp.write_text(json.dumps({'features': {'f': {'agg': 'count', 'window': 5}}}), encoding='utf-8')
            Registry.migrate_file(rp, 2)
            first = rp.read_text(encoding='utf-8')
            Registry.migrate_file(rp, 2)
            second = rp.read_text(encoding='utf-8')
            self.assertEqual(first, second)
            reg = Registry.load(rp)
            reg.register_version('f', 2, {'name': 'f', 'version': 2, 'agg': 'count', 'window': 5}, set_active=False)
            reg.switch('f', 2)
            self.assertEqual(reg.active_version('f'), '2')
            reg.rollback('f')
            self.assertEqual(reg.active_version('f'), '1')

    def test_late_quarantine_and_correction(self):
        scenario = {
            'features': [{'name': 'c', 'agg': 'count', 'window': 5}],
            'allowed_lateness': 2,
            'events': [
                {'event_id': 'a', 'entity_id': 'e', 'event_time': 10, 'arrival_time': 10, 'type': 'x', 'value': 1},
                {'event_id': 'b', 'entity_id': 'e', 'event_time': 1, 'arrival_time': 11, 'type': 'x', 'value': 1},
            ],
            'queries': [{'after_event': 2, 'feature': 'c', 'entity_id': 'e'}],
            'corrections': [{'all': True}],
        }
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / 'scenario.json'
            sp.write_text(json.dumps(scenario), encoding='utf-8')
            summary = ReplayRunner(sp, Path(td) / 'run').run()
            self.assertEqual(summary['parity_mismatches'], 0)
            self.assertEqual(summary['quarantined_late_events'], 1)


if __name__ == '__main__':
    unittest.main()
