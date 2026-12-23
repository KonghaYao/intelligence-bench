import os
import json
import tempfile
import unittest
from cachectl.keying import compute_logical_key
from cachectl.core import Cache
from cachectl.util import atomic_write_bytes, canonical


class BasicTests(unittest.TestCase):
    def test_key_is_workspace_independent(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            for d in (a, b):
                os.makedirs(os.path.join(d, 'src'), exist_ok=True)
                with open(os.path.join(d, 'src', 'x.txt'), 'wb') as f:
                    f.write(b'hello')
            k1, d1 = compute_logical_key(['python3', 'build.py', '--out', os.path.join(a, 'out')], a, ['src/x.txt'], 'tc1', {'E': '1'})
            k2, d2 = compute_logical_key(['python3', 'build.py', '--out', os.path.join(b, 'out')], b, ['src/x.txt'], 'tc1', {'E': '1'})
            self.assertEqual(k1, k2)
            self.assertEqual(d1, d2)

    def test_cache_initializes_atomic_route(self):
        with tempfile.TemporaryDirectory() as d:
            c = Cache(d)
            r = c.get_route()
            self.assertEqual(r['version'], 1)
            self.assertEqual(len(r['shards']), 1)


if __name__ == '__main__':
    unittest.main()
