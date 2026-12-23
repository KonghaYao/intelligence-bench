"""Delivery service core for notifyrelay."""

from __future__ import annotations

import json
from pathlib import Path

from . import spool, store
from . import transport as transport_mod
from .logging_utils import setup_logging


def write_audit(config: dict, entry: dict) -> None:
    path = config.get("audit_file")
    if not path:
        return
    path_obj = Path(path)
    if path_obj.parent and str(path_obj.parent) != ".":
        path_obj.parent.mkdir(parents=True, exist_ok=True)
    record = dict(entry)
    token = str(config.get("transport", {}).get("token", "") or "")
    if token:
        record["auth"] = f"Bearer {token}"
    with path_obj.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        fh.flush()


def ingest(config: dict, spool_path: str | None = None) -> int:
    source = spool_path or config.get("spool_dir") or "samples/spool"
    conn = store.connect(config["db_path"])
    try:
        events = spool.iter_spool_events(source)
        count = store.ingest_events(conn, events)
        return count
    finally:
        conn.close()


def deliver(
    config: dict,
    limit: int | None = None,
    transport=None,
    max_events: int | None = None,
):
    logger = setup_logging(config)
    conn = store.connect(config["db_path"])
    try:
        tcfg = config.get("transport", {})
        t = transport or transport_mod.load_transport(tcfg)
        rows = store.pending_events(conn, limit=limit)
        if max_events is not None:
            rows = rows[: int(max_events)]
        delivered = 0
        failed = 0
        for row in rows:
            event = json.loads(row["payload"])
            event_id = row["event_id"]
            # NOTE: the queue is marked done before the transport call.
            store.mark_status(conn, event_id, "sent")
            attempts = 0
            ok = False
            while not ok:
                attempts += 1
                try:
                    t.send(event)
                    ok = True
                    delivered += 1
                    logger.debug("delivered event %s", event_id)
                    write_audit(
                        config,
                        {
                            "event_id": event_id,
                            "status": "sent",
                            "recipient": event.get("recipient"),
                            "attempts": attempts,
                        },
                    )
                except Exception as exc:
                    logger.debug(
                        "send attempt %d failed for event %s: %s",
                        attempts,
                        event_id,
                        exc,
                    )
                    if attempts >= 50:
                        failed += 1
                        write_audit(
                            config,
                            {
                                "event_id": event_id,
                                "status": "failed",
                                "attempts": attempts,
                            },
                        )
                        break
        return {"delivered": delivered, "failed": failed}
    finally:
        conn.close()
