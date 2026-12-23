import unittest

from plugin_installer import install_plugins


class PluginInstallerTests(unittest.TestCase):
    def test_dependency_selection_and_plan_order(self):
        request = {"plugins": [{"name": "app"}]}
        catalog = {
            "app": [
                {
                    "version": "1.0.0",
                    "depends": {
                        "lib": {"min": "1.0.0", "max_exclusive": "2.0.0"}
                    },
                    "conflicts_with": [],
                    "provides": [],
                    "mirrors": ["default"],
                }
            ],
            "lib": [
                {
                    "version": "1.5.0",
                    "depends": {},
                    "conflicts_with": [],
                    "provides": [],
                    "mirrors": ["default"],
                },
                {
                    "version": "2.0.0",
                    "depends": {},
                    "conflicts_with": [],
                    "provides": [],
                    "mirrors": ["default"],
                },
            ],
        }
        install_calls = []
        uninstall_calls = []

        def installer(payload):
            install_calls.append(payload)
            return {"status": "ok"}

        def uninstaller(payload):
            uninstall_calls.append(payload)
            return {"status": "ok"}

        report = install_plugins(request, catalog, installer, uninstaller)
        self.assertEqual(report["status"], "installed")
        self.assertEqual(report["selected"]["lib"], "1.5.0")
        self.assertEqual(
            [entry["name"] for entry in report["plan"]], ["lib", "app"]
        )
        self.assertEqual(len(report["installed"]), 2)
        self.assertEqual(len(install_calls), 2)
        self.assertEqual(uninstall_calls, [])

    def test_capability_conflict_backtracks_to_lower_version(self):
        request = {"plugins": [{"name": "a"}, {"name": "b"}]}
        catalog = {
            "a": [
                {
                    "version": "2.0.0",
                    "provides": ["cap"],
                    "depends": {},
                    "conflicts_with": [],
                },
                {
                    "version": "1.0.0",
                    "provides": ["old-cap"],
                    "depends": {},
                    "conflicts_with": [],
                },
            ],
            "b": [
                {
                    "version": "1.0.0",
                    "provides": ["cap"],
                    "depends": {},
                    "conflicts_with": [],
                }
            ],
        }

        def installer(_payload):
            return {"status": "ok"}

        def uninstaller(_payload):
            return {"status": "ok"}

        report = install_plugins(request, catalog, installer, uninstaller)
        self.assertEqual(report["status"], "installed")
        self.assertEqual(report["selected"]["a"], "1.0.0")

    def test_unresolved_conflict_never_calls_callbacks(self):
        request = {"plugins": [{"name": "a"}, {"name": "b"}]}
        catalog = {
            "a": [
                {
                    "version": "1.0.0",
                    "depends": {},
                    "conflicts_with": ["b"],
                    "provides": [],
                }
            ],
            "b": [
                {
                    "version": "1.0.0",
                    "depends": {},
                    "conflicts_with": [],
                    "provides": [],
                }
            ],
        }
        calls = []

        def installer(payload):
            calls.append(("install", payload))
            return {"status": "ok"}

        def uninstaller(payload):
            calls.append(("uninstall", payload))
            return {"status": "ok"}

        report = install_plugins(request, catalog, installer, uninstaller)
        self.assertEqual(report["status"], "conflict_unresolved")
        self.assertEqual(calls, [])

    def test_mirror_fallback_and_all_checksum_replan(self):
        request = {"plugins": [{"name": "app"}]}
        catalog = {
            "app": [
                {
                    "version": "2.0.0",
                    "depends": {},
                    "conflicts_with": [],
                    "provides": [],
                    "mirrors": ["mirror-a", "mirror-b"],
                },
                {
                    "version": "1.0.0",
                    "depends": {},
                    "conflicts_with": [],
                    "provides": [],
                    "mirrors": ["mirror-b"],
                },
            ]
        }

        def installer(payload):
            if payload["version"] == "2.0.0":
                return {"status": "checksum_mismatch"}
            return {"status": "ok"}

        def uninstaller(_payload):
            return {"status": "ok"}

        report = install_plugins(request, catalog, installer, uninstaller)
        self.assertEqual(report["status"], "installed")
        self.assertEqual(report["selected"]["app"], "1.0.0")
        self.assertEqual(len(report["replans"]), 1)
        self.assertEqual(sum(1 for x in report["attempts"] if x["version"] == "2.0.0"), 2)

    def test_hook_failed_rolls_back_reverse_order_and_continues_after_permanent(self):
        request = {"plugins": [{"name": "a"}, {"name": "b"}]}
        catalog = {
            "a": {
                "version": "1.0.0",
                "depends": {},
                "conflicts_with": [],
                "provides": [],
            },
            "b": {
                "version": "1.0.0",
                "depends": {},
                "conflicts_with": [],
                "provides": [],
            },
        }
        # Replace mapping form with the required list form.
        catalog = {
            "a": [catalog["a"]],
            "b": [catalog["b"]],
        }

        def installer(payload):
            if payload["name"] == "b":
                return {"status": "hook_failed"}
            return {"status": "ok"}

        uninstall_order = []

        def uninstaller(payload):
            uninstall_order.append(payload["name"])
            if payload["name"] == "b":
                return {"status": "permanent"}
            return {"status": "ok"}

        report = install_plugins(request, catalog, installer, uninstaller)
        self.assertEqual(report["status"], "rollback_incomplete")
        self.assertEqual(uninstall_order, ["b", "a"])
        self.assertTrue(report["repair_tasks"])
        self.assertEqual(report["replans"], [])

    def test_transient_retry_and_exception_as_transient(self):
        request = {"plugins": [{"name": "app"}]}
        catalog = {
            "app": [
                {
                    "version": "1.0.0",
                    "depends": {},
                    "conflicts_with": [],
                    "provides": [],
                    "mirrors": ["m"],
                }
            ]
        }
        calls = []

        def installer(payload):
            calls.append(payload["attempt"])
            if len(calls) == 1:
                raise RuntimeError("temporary")
            return {"status": "ok"}

        def uninstaller(_payload):
            return {"status": "ok"}

        report = install_plugins(request, catalog, installer, uninstaller, max_attempts=2)
        self.assertEqual(report["status"], "installed")
        self.assertEqual(calls, [1, 2])
        self.assertEqual(report["attempts"][0]["outcome"], "transient")


if __name__ == "__main__":
    unittest.main()
