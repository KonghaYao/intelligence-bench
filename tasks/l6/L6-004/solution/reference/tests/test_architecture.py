import unittest

from buildplane.architecture import check_architecture


class ArchitectureTests(unittest.TestCase):
    def test_repository_architecture_is_clean(self) -> None:
        report = check_architecture()
        self.assertEqual([], report.cycles)
        self.assertEqual([], report.violations)
        self.assertIn("buildplane.coordinator.service", report.dependencies)


if __name__ == "__main__":
    unittest.main()
