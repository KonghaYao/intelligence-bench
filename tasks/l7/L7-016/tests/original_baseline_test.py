import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run_cli(args, env_extra=None):
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for key in list(env):
        if key.startswith("CHECKOUT_FLAG_"):
            env.pop(key)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, "-m", "checkout_service"] + list(args),
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    try:
        data = json.loads(proc.stdout.strip())
    except Exception:
        data = None
    return proc.returncode, data, proc.stderr


class BaselineCheckoutTests(unittest.TestCase):
    def test_registry_contains_expected_flags(self):
        registry = json.loads((ROOT / "flags" / "registry.json").read_text(encoding="utf-8"))
        names = {item["name"] for item in registry["flags"]}
        for expected in (
            "PAYMENTS_NEW_ROUTER",
            "WEBHOOK_V2_RETRY",
            "LEGACY_REFUND_FLOW",
            "EXPRESS_SHIPPING",
            "GIFT_WRAP",
        ):
            self.assertIn(expected, names)

    def test_default_payments_route_new_router(self):
        rc, data, err = run_cli(["payments", "--amount", "100.00", "--currency", "EUR"])
        self.assertEqual(rc, 0, err)
        self.assertTrue(data["ok"])
        self.assertEqual(data["route"], "new_router")
        self.assertEqual(data["amount"], "100.00")
        self.assertEqual(data["currency"], "EUR")

    def test_default_webhook_delivery_single(self):
        rc, data, err = run_cli(["webhooks", "--event", "payment.succeeded"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(data["delivery"], "single")
        self.assertEqual(data["attempts"], 1)

    def test_default_batch_refund_unavailable(self):
        rc, data, err = run_cli(["refunds", "--mode", "batch", "--amount", "50.00"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(data["path"], "batch_unavailable")
        self.assertFalse(data["batch"])

    def test_shipping_flags_and_runtime_override(self):
        rc, data, err = run_cli(["shipping", "--speed", "standard"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(data["mode"], "standard")
        self.assertFalse(data["gift_wrap"])

        rc, data, err = run_cli(
            ["shipping", "--speed", "express", "--wrap"],
            env_extra={"CHECKOUT_FLAG_EXPRESS_SHIPPING": "true", "CHECKOUT_FLAG_GIFT_WRAP": "true"},
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(data["mode"], "express")
        self.assertTrue(data["gift_wrap"])

        rc, data, err = run_cli(
            ["shipping", "--speed", "express", "--wrap"],
            env_extra={"CHECKOUT_FLAG_EXPRESS_SHIPPING": "false", "CHECKOUT_FLAG_GIFT_WRAP": "false"},
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(data["mode"], "standard")
        self.assertFalse(data["gift_wrap"])

    def test_invoices_and_risk_default_outputs(self):
        rc, data, err = run_cli(["invoices", "--format", "pdf"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(data["format"], "pdf_v1")
        rc, data, err = run_cli(["risk", "--score", "42"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(data["decision"], "review")
        self.assertTrue(data["strict"])

    def test_cleanup_plan_readonly_interface(self):
        registry_path = ROOT / "flags" / "registry.json"
        before = hashlib.sha256(registry_path.read_bytes()).hexdigest()
        with tempfile.TemporaryDirectory() as td:
            plan_path = Path(td) / "plan.json"
            proc = subprocess.run(
                [sys.executable, "-m", "tools.cleanup_flags", "--root", str(ROOT), "--plan", str(plan_path)],
                cwd=str(ROOT),
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(plan_path.is_file())
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertIn("flags", plan)
            self.assertIn("EXPRESS_SHIPPING", plan["flags"])
            self.assertEqual(plan["flags"]["EXPRESS_SHIPPING"]["decision"], "retain")
        after = hashlib.sha256(registry_path.read_bytes()).hexdigest()
        self.assertEqual(before, after)

    def test_verify_cleanup_runs_and_reports_json(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "verify.json"
            proc = subprocess.run(
                [sys.executable, "-m", "tools.verify_cleanup", "--json", str(out)],
                cwd=str(ROOT),
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(out.is_file())
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertTrue(report.get("pass") is True or report.get("status") == "accepted")


if __name__ == "__main__":
    unittest.main()
