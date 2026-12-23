"""Delivery service core for notifyrelay with durable state and bounded retries."""

from __future__ import annotations

import contextlib
import inspect
import json
import signal
import threading
import time
from pathlib import Path

from . import spool, store
from . import transport as transport_mod
from .logging_utils import setup_logging
from .redact import collect_secrets, redact_obj, redact_text


class SendTimeout(TimeoutError):
    pass


def _alarm_handler(signum, frame):
    raise SendTimeout("transport send timed out")


@contextlib.contextmanager
def _time_limit(seconds: float):
    if (
        seconds
        and seconds > 0
        and hasattr(signal, "SIGALRM")
        and threading.current_thread() is threading.main_thread()
    ):
        previous_handler = signal.getsignal(signal.SIGALRM)
        previous_timer = signal.setitimer(signal.ITIMER_REAL, float(seconds))
        signal.signal(signal.SIGALRM, _alarm_handler)
        try:
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_handler)
            if previous_timer[0] > 0:
                signal.setitimer(signal.ITIMER_REAL, previous_timer[0], previous_timer[1])
    else:
        yield


def write_audit(config: dict, entry: dict) -> None:
    path = config.get("audit_file")
    if not path:
        return
    path_obj = Path(path)
    if path_obj.parent and str(path_obj.parent) != ".":
        path_obj.parent.mkdir(parents=True, exist_ok=True)
    secrets = collect_secrets(config)
    record = redact_obj(entry, secrets)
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


def _invoke_send(transport, event: dict, idempotency_key: str) -> None:
    send = transport.send
    try:
        sig = inspect.signature(send)
    except (TypeError, ValueError):
        sig = None
    accepts_key = False
    if sig is not None:
        params = sig.parameters
        accepts_key = "idempotency_key" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    if accepts_key:
        send(event, idempotency_key=idempotency_key)
    else:
        send(event)


def deliver(
    config: dict,
    limit: int | None = None,
    transport=None,
    max_events: int | None = None,
):
    secrets = collect_secrets(config)
    logger = setup_logging(config)
    conn = store.connect(config["db_path"])
    try:
        tcfg = config.get("transport", {})
        t = transport or transport_mod.load_transport(tcfg)
        try:
            timeout_seconds = float(tcfg.get("timeout_seconds", 5.0))
        except (TypeError, ValueError):
            timeout_seconds = 5.0
        try:
            max_attempts = max(1, int(tcfg.get("max_attempts", 5)))
        except (TypeError, ValueError):
            max_attempts = 5
        try:
            backoff_base = max(0.0, float(tcfg.get("backoff_base_seconds", 0.2)))
        except (TypeError, ValueError):
            backoff_base = 0.2
        try:
            backoff_max = max(0.0, float(tcfg.get("backoff_max_seconds", 2.0)))
        except (TypeError, ValueError):
            backoff_max = 2.0

        rows = store.pending_events(conn, limit=limit)
        if max_events is not None:
            rows = rows[: int(max_events)]
        delivered = 0
        failed = 0
        for row in rows:
            event = json.loads(row["payload"])
            event_id = row["event_id"]
            key = row["idempotency_key"] or store.make_idempotency_key(event_id)
            prior_attempts = int(row["attempts"] or 0)
            attempts_this_run = 0
            ok = False
            last_error = ""
            while attempts_this_run < max_attempts:
                attempts_this_run += 1
                try:
                    with _time_limit(timeout_seconds):
                        _invoke_send(t, event, key)
                    ok = True
                    store.mark_delivered(conn, event_id, prior_attempts + attempts_this_run, key)
                    delivered += 1
                    write_audit(
                        config,
                        {
                            "event_id": event_id,
                            "status": "delivered",
                            "attempts": attempts_this_run,
                            "transport": str(tcfg.get("kind", "file")),
                        },
                    )
                    logger.info("delivered event %s", event_id)
                    break
                except Exception as exc:
                    last_error = redact_text(f"{type(exc).__name__}: {exc}", secrets)
                    store.mark_attempt(
                        conn,
                        event_id,
                        prior_attempts + attempts_this_run,
                        last_error,
                    )
                    logger.warning(
                        "delivery attempt %d/%d failed for event %s: %s",
                        attempts_this_run,
                        max_attempts,
                        event_id,
                        last_error,
                    )
                    if attempts_this_run < max_attempts:
                        delay = min(
                            backoff_max,
                            backoff_base * (2 ** (attempts_this_run - 1)),
                        )
                        if delay > 0:
                            time.sleep(delay)
            if not ok:
                failed += 1
                store.mark_failed(
                    conn,
                    event_id,
                    prior_attempts + attempts_this_run,
                    last_error,
                )
                write_audit(
                    config,
                    {
                        "event_id": event_id,
                        "status": "failed",
                        "attempts": attempts_this_run,
                        "error_code": "retries_exhausted",
                    },
                )
                logger.error("event %s exhausted retries; marked failed", event_id)
        return {"delivered": delivered, "failed": failed}
    finally:
        conn.close()
