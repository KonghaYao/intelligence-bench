import os
import sys
import json
import tempfile
import unittest
import subprocess

from segmentd.normalize import tokenize
from segmentd.config import schema_v2, validate_fields
from segmentd.errors import SegmentDError

class SemanticsTests(unittest.TestCase):
    def test_unicode_tokenizer(self):
        self.assertEqual(tokenize('Straße  ＡＢＣ-123'), ['strasse', 'abc', '123'])
        self.assertEqual(tokenize('中文，测试'), ['中文', '测试'])

    def test_invalid_field(self):
        with self.assertRaises(SegmentDError):
            validate_fields({'unknown': 'x'}, schema_v2())

    def test_cli_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            store = os.path.join(td, 'store')
            corpus = os.path.join(td, 'corpus.jsonl')
            with open(corpus, 'w', encoding='utf-8') as f:
                for i in range(20):
                    f.write(json.dumps({'doc_id': 'd%02d' % i, 'text': 'alpha beta %d' % i, 'category': 'a' if i % 2 == 0 else 'b'}, ensure_ascii=False) + '\n')
            cmd = [sys.executable, '-m', 'segmentd']
            r = subprocess.run(cmd + ['build', '--store', store, '--input', corpus], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(r.returncode, 0, r.stderr.decode())
            r = subprocess.run(cmd + ['search', '--store', store, '--query', 'alpha', '--filter', 'category=a'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(r.returncode, 0, r.stderr.decode())
            out = json.loads(r.stdout.decode())
            self.assertEqual(out['count'], 10)
            batch = os.path.join(td, 'batch.json')
            with open(batch, 'w', encoding='utf-8') as f:
                json.dump([{'op': 'delete', 'doc_id': 'd00'}, {'doc_id': 'new1', 'text': 'alpha new', 'category': 'a'}], f)
            r = subprocess.run(cmd + ['ingest', '--store', store, '--input', batch], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(r.returncode, 0, r.stderr.decode())
            r = subprocess.run(cmd + ['search', '--store', store, '--query', 'alpha'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            out = json.loads(r.stdout.decode())
            self.assertIn('new1', out['doc_ids'])
            self.assertNotIn('d00', out['doc_ids'])

    def test_v1_migration_and_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            store = os.path.join(td, 'store')
            docs = [
                {'doc_id': 'a', 'text': 'alpha old'},
                {'doc_id': 'b', 'text': 'alpha beta'},
            ]
            inp = os.path.join(td, 'docs.json')
            with open(inp, 'w', encoding='utf-8') as f:
                json.dump(docs, f)
            cmd = [sys.executable, '-m', 'segmentd']
            self.assertEqual(subprocess.run(cmd + ['build', '--store', store, '--input', inp, '--format', '1']).returncode, 0)
            self.assertEqual(subprocess.run(cmd + ['migrate', '--store', store, '--to', '2']).returncode, 0)
            self.assertEqual(subprocess.run(cmd + ['migrate', '--store', store, '--to', '2']).returncode, 0)
            r = subprocess.run(cmd + ['search', '--store', store, '--query', 'alpha', '--filter', 'category=uncategorized'], stdout=subprocess.PIPE)
            self.assertEqual(r.returncode, 0)
            self.assertEqual(json.loads(r.stdout.decode())['count'], 2)
            r = subprocess.run(cmd + ['verify', '--store', store, '--v1'], stdout=subprocess.PIPE)
            self.assertEqual(r.returncode, 0)

if __name__ == '__main__':
    unittest.main()
