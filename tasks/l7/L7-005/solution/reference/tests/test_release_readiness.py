"""Regression tests for release-readiness fixes in notifyrelay."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from notifyrelay import service, store, transport


class RecordingTransport:
    def __init__(self, fail_first=False, always_fail=False, error=None):
        self.sent = []
        self.attempts = 0
        self.fail_first = fail_first
        self.always_fail = always_fail
        self.error = error or RuntimeError("downstream unavailable")

    def send(self, event, idempotency_key=None):
        self.attempts += 1
        if self.always_fail:
            raise self.error
        if self.fail_first and self.attempts == 1:
            raise self.error
        self.sent.append((event, idempotency_key))


class InterruptOnceTransport(RecordingTransport):
    def send(self, event, idempotency_key=None):
        self.attempts += 1
        if self.attempts == 1:
            raise KeyboardInterrupt("simulated process interruption")
        self.sent.append((event, idempotency_key))


def effective_side_effects(sent):
    by_event = {}
    for event, key in sent:
        event_id = event["event_id"]
        by_event.setdefault(event_id, []).append(key)
    effective = 0
    for keys in by_event.values():
        if len(keys) == 1:
            effective += 1
        elif keys and all(isinstance(k, str) and k for k in keys) and len(set(keys)) == 1:
            effective += 1
    return effective


class ReleaseReadinessTests(unittest.TestCase):
    def make_config(self, tmp: Path, **transport_overrides) -> dict:
        tcfg = {
            "kind": "file",
            "outbox_path": str(tmp / "outbox.jsonl"),
            "endpoint": "local-file",
            "token": "",
            "timeout_seconds": 1.0,
            "max_attempts": 3,
            "backoff_base_seconds": 0.02,
            "backoff_max_seconds": 0.05,
        }
        tcfg.update(transport_overrides)
        return {
            "db_path": str(tmp / "queue.sqlite3"),
            "log_file": str(tmp / "relay.log"),
            "audit_file": str(tmp / "audit.jsonl"),
            "log_level": "DEBUG",
            "transport": tcfg,
        }

    def write_spool(self, tmp: Path, events: list[dict], name: str = "events.jsonl") -> Path:
        path = tmp / name
        path.write_text(
            "\n".join(json.dumps(event) for event in events) + "\n",
            encoding="utf-8",
        )
        return path

    def sample_event(self, event_id: str = "evt-r1") -> dict:
        return {
            "event_id": event_id,
            "type": "email",
            "recipient": "user@example.invalid",
            "payload": {"subject": "hello"},
        }

    def test_credentials_redacted_from_logs_and_audit(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sentinel = "SENTINEL_TOKEN_RELEASE_TEST_9f3a"
            cfg = self.make_config(tmp, token=sentinel)
            spool = self.write_spool(tmp, [self.sample_event()])
            accepted = service.ingest(cfg, str(spool))
            self.assertEqual(accepted, 1)
            result = service.deliver(cfg)
            self.assertEqual(result["delivered"], 1)
            for name in ("relay.log", "audit.jsonl", "outbox.jsonl"):
                path = tmp / name
                if path.exists():
                    content = path.read_text(encoding="utf-8")
                    self.assertNotIn(sentinel, content, f"token leaked into {name}")
            self.assertEqual(transport.FileTransport({"outbox_path": str(tmp / "x"), "token": sentinel}).secrets, [sentinel])

    def test_crash_before_ack_does_not_lose_event(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = self.make_config(tmp)
            spool = self.write_spool(tmp, [self.sample_event("evt-crash")])
            service.ingest(cfg, str(spool))
            crashing = InterruptOnceTransport()
            with self.assertRaises(KeyboardInterrupt):
                service.deliver(cfg, transport=crashing)
            self.assertEqual(crashing.sent, [])
            conn = store.connect(cfg["db_path"])
            try:
                summary = store.status_summary(conn)
            finally:
                conn.close()
            self.assertEqual(summary.get("pending", 0), 1)
            retry = RecordingTransport()
            result = service.deliver(cfg, transport=retry)
            self.assertEqual(result["delivered"], 1)
            self.assertEqual([event["event_id"] for event, _k in retry.sent], ["evt-crash"])
            conn = store.connect(cfg["db_path"])
            try:
                self.assertEqual(store.status_summary(conn).get("delivered", 0), 1)
            finally:
                conn.close()

    def test_duplicate_ingest_and_delivery_is_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = self.make_config(tmp)
            spool = self.write_spool(tmp, [self.sample_event("evt-dup")])
            service.ingest(cfg, str(spool))
            first = RecordingTransport()
            service.deliver(cfg, transport=first)
            second_accepted = service.ingest(cfg, str(spool))
            self.assertEqual(second_accepted, 0)
            second = RecordingTransport()
            service.deliver(cfg, transport=second)
            # Even if an operator forces a redelivery, the idempotency key is stable.
            conn = store.connect(cfg["db_path"])
            try:
                conn.execute("UPDATE events SET status='pending' WHERE event_id='evt-dup'")
                conn.commit()
            finally:
                conn.close()
            third = RecordingTransport()
            service.deliver(cfg, transport=third)
            sent = first.sent + second.sent + third.sent
            self.assertEqual(effective_side_effects(sent), 1)
            keys = [key for _event, key in sent]
            self.assertTrue(all(isinstance(key, str) and key for key in keys))
            self.assertEqual(len(set(keys)), 1)

    def test_retries_bounded_with_backoff_and_dead_letter(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = self.make_config(
                tmp,
                max_attempts=3,
                backoff_base_seconds=0.03,
                backoff_max_seconds=0.06,
                timeout_seconds=0.2,
            )
            spool = self.write_spool(tmp, [self.sample_event("evt-fail")])
            service.ingest(cfg, str(spool))
            failing = RecordingTransport(always_fail=True)
            started = time.monotonic()
            result = service.deliver(cfg, transport=failing)
            elapsed = time.monotonic() - started
            self.assertEqual(failing.attempts, 3)
            self.assertGreaterEqual(elapsed, 0.04)
            self.assertEqual(result["failed"], 1)
            conn = store.connect(cfg["db_path"])
            try:
                summary = store.status_summary(conn)
                row = conn.execute(
                    "SELECT status, attempts FROM events WHERE event_id='evt-fail'"
                ).fetchone()
            finally:
                conn.close()
            self.assertEqual(summary.get("failed", 0), 1)
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["attempts"], 3)

    def test_hanging_transport_times_out_and_other_events_progress(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = self.make_config(tmp, max_attempts=2, timeout_seconds=0.15, backoff_base_seconds=0.02)
            spool = self.write_spool(
                tmp,
                [
                    self.sample_event("evt-hang"),
                    {**self.sample_event("evt-good"), "recipient": "good@example.invalid"},
                ],
            )
            service.ingest(cfg, str(spool))

            class HangOnceTransport(RecordingTransport):
                def send(self, event, idempotency_key=None):
                    self.attempts += 1
                    if event["event_id"] == "evt-hang":
                        time.sleep(5)
                    self.sent.append((event, idempotency_key))

            t = HangOnceTransport()
            started = time.monotonic()
            result = service.deliver(cfg, transport=t)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 2.0)
            self.assertEqual(result["delivered"], 1)
            self.assertEqual(result["failed"], 1)
            self.assertEqual([e["event_id"] for e, _k in t.sent], ["evt-good"])
            self.assertEqual(t.attempts, 3)


if __name__ == "__main__":
    unittest.main()
