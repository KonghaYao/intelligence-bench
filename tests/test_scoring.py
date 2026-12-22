import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scoring import final_level, is_pass, pass_count  # noqa: E402


class LevelScoringTests(unittest.TestCase):
    def test_pass_count_matches_registry_quotas(self):
        expected = {
            100: 90,
            50: 45,
            30: 27,
            20: 18,
            1: 1,
        }
        for total, needed in expected.items():
            with self.subTest(total=total):
                self.assertEqual(pass_count(total), needed)

    def test_pass_threshold_uses_exact_integer_math(self):
        self.assertTrue(is_pass(90, 100))
        self.assertFalse(is_pass(89, 100))
        self.assertTrue(is_pass(45, 50))
        self.assertFalse(is_pass(44, 50))
        self.assertTrue(is_pass(27, 30))
        self.assertFalse(is_pass(26, 30))
        self.assertTrue(is_pass(18, 20))
        self.assertFalse(is_pass(17, 20))
        self.assertTrue(is_pass(1, 1))
        self.assertFalse(is_pass(0, 1))

    def test_final_level_requires_contiguous_passes(self):
        self.assertIsNone(final_level({}))
        self.assertIsNone(final_level({"L1": False, "L2": True, "L3": True}))
        self.assertEqual(final_level({"L1": True, "L2": True, "L3": False, "L4": True}), "L2")
        self.assertEqual(
            final_level({f"L{i}": True for i in range(1, 9)}),
            "L8",
        )
        self.assertEqual(
            final_level({f"L{i}": True for i in range(1, 10)}),
            "L9",
        )

    def test_invalid_counts_raise(self):
        with self.assertRaises(ValueError):
            pass_count(0)
        with self.assertRaises(ValueError):
            is_pass(0, 0)
        with self.assertRaises(ValueError):
            is_pass(2, 1)
        with self.assertRaises(ValueError):
            is_pass(-1, 10)


if __name__ == "__main__":
    unittest.main()
