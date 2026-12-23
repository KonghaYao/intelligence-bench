"""Core delivery and config tests for notifyrelay."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from notifyrelay import service, spool, store, transport
from notifyrelay.config import load_config


class FakeTransport:
    def __init__(self):
        self.sent = []

    def send(self, event, idempotency_key=None):
        self.sent.append((event, idempotency_key))


class DeliveryTests(unittest.TestCase):
    def make_config(self, tmp: Path) -> dict:
        return {
            "db_path": str(tmp / "queue.sqlite3"),
            "log_file": str(tmp / "relay.log"),
            "audit_file": str(tmp / "audit.jsonl"),
            "log_level": "INFO",
            "transport": {
                "kind": "file",
                "outbox_path": str(tmp / "outbox.jsonl"),
                "endpoint": "local-file",
                "token": "",
            },
        }

    def test_load_config_merges_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "c.json"
            cfg_path.write_text(json.dumps({"log_level": "DEBUG"}), encoding="utf-8")
            cfg = load_config(str(cfg_path))
            self.assertEqual(cfg["log_level"], "DEBUG")
            self.assertIn("transport", cfg)
            self.assertEqual(cfg["transport"]["kind"], "file")

    def test_ingest_and_deliver_with_fake_transport(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            spool_path = tmp / "spool.jsonl"
            spool_path.write_text(
                json.dumps(
                    {
                        "event_id": "evt-1",
                        "type": "email",
                        "recipient": "u@example.invalid",
                        "payload": {"subject": "hello"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            cfg = self.make_config(tmp)
            accepted = service.ingest(cfg, str(spool_path))
            self.assertEqual(accepted, 1)
            fake = FakeTransport()
            result = service.deliver(cfg, transport=fake)
            self.assertEqual(result["delivered"], 1)
            self.assertEqual(len(fake.sent), 1)
            event, _key = fake.sent[0]
            self.assertEqual(event["event_id"], "evt-1")
            conn = store.connect(cfg["db_path"])
            try:
                summary = store.status_summary(conn)
            finally:
                conn.close()
            self.assertEqual(summary.get("total"), 1)
            self.assertEqual(summary.get("pending", 0), 0)

    def test_invalid_event_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            spool_path = tmp / "bad.jsonl"
            spool_path.write_text(json.dumps({"event_id": "", "type": "email"}) + "\n", encoding="utf-8")
            cfg = self.make_config(tmp)
            with self.assertRaises(ValueError):
                service.ingest(cfg, str(spool_path))

    def test_file_transport_writes_event_fields(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            outbox = tmp / "outbox.jsonl"
            ft = transport.FileTransport(
                {"outbox_path": str(outbox), "endpoint": "local-file", "token": ""}
            )
            ft.send(
                {
                    "event_id": "evt-x",
                    "type": "email",
                    "recipient": "x@example.invalid",
                    "payload": {"a": 1},
                }
            )
            line = json.loads(outbox.read_text(encoding="utf-8").strip())
            self.assertEqual(line["event_id"], "evt-x")
            self.assertEqual(line["payload"], {"a": 1})

    def test_spool_reader_sorted_files(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "b.jsonl").write_text(
                json.dumps({"event_id": "b", "type": "t", "recipient": "r", "payload": {}}) + "\n",
                encoding="utf-8",
            )
            (tmp / "a.jsonl").write_text(
                json.dumps({"event_id": "a", "type": "t", "recipient": "r", "payload": {}}) + "\n",
                encoding="utf-8",
            )
            events = [event for event, _src in spool.iter_spool_events(str(tmp))]
            self.assertEqual([event["event_id"] for event in events], ["a", "b"])


if __name__ == "__main__":
    unittest.main()
