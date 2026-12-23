import hashlib
import json
import os

FILES = ("orders.jsonl", "payments.jsonl")
COMMON_FIELDS = ("event_id", "order_id", "occurred_at", "amount_cents", "kind")
KNOWN_KINDS = ("order_created", "payment_succeeded")
EXPECTED_KIND = {
    "orders.jsonl": "order_created",
    "payments.jsonl": "payment_succeeded",
}


def content_digest(raw_bytes):
    return hashlib.sha256(raw_bytes).hexdigest()


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _validate(obj, source_name):
    if not isinstance(obj, dict):
        return None, "invalid_structure"
    kind = obj.get("kind")
    if kind is None:
        return None, "missing_field"
    if kind not in KNOWN_KINDS:
        return None, "unknown_kind"
    if kind != EXPECTED_KIND[source_name]:
        return None, "unexpected_kind_for_source"
    for key in COMMON_FIELDS:
        if key not in obj:
            return None, "missing_field"
    if not isinstance(obj.get("event_id"), str) or not obj.get("event_id"):
        return None, "invalid_field"
    if not isinstance(obj.get("order_id"), str) or not obj.get("order_id"):
        return None, "invalid_field"
    if not _is_int(obj.get("occurred_at")):
        return None, "invalid_field"
    if not _is_int(obj.get("amount_cents")):
        return None, "invalid_field"
    if obj["amount_cents"] < 0:
        return None, "negative_amount"
    if kind == "payment_succeeded":
        if "payment_id" not in obj:
            return None, "missing_field"
        payment_id = obj.get("payment_id")
        if not isinstance(payment_id, str) or not payment_id:
            return None, "invalid_field"
    event = {
        "event_id": obj["event_id"],
        "kind": kind,
        "order_id": obj["order_id"],
        "occurred_at": obj["occurred_at"],
        "amount_cents": obj["amount_cents"],
    }
    if kind == "payment_succeeded":
        event["payment_id"] = obj["payment_id"]
    return event, None


def scan_events_dir(events_dir):
    accepted = {}
    bad = {}
    stats = {}
    for source_name in FILES:
        path = os.path.join(events_dir, source_name)
        if os.path.isfile(path):
            with open(path, "rb") as handle:
                raw = handle.read()
        else:
            raw = b""
        lines = raw.splitlines()
        stats[source_name] = {
            "offset": len(raw),
            "lines": len(lines),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
        for line_no, line_bytes in enumerate(lines, 1):
            if not line_bytes.strip():
                continue
            digest = content_digest(line_bytes.rstrip(b"\r\n"))
            preview = line_bytes.decode("utf-8", errors="replace")[:200]
            qid = "q::%s::%d::%s" % (source_name, line_no, digest)
            reason = None
            event = None
            try:
                text = line_bytes.decode("utf-8")
            except UnicodeDecodeError:
                reason = "invalid_encoding"
            else:
                try:
                    obj = json.loads(text)
                except ValueError:
                    reason = "invalid_json"
                else:
                    event, reason = _validate(obj, source_name)
            if reason is not None:
                bad[qid] = {
                    "quarantine_id": qid,
                    "source_file": source_name,
                    "line_no": line_no,
                    "digest": digest,
                    "reason": reason,
                    "content_preview": preview,
                }
                continue
            event_id = event["event_id"]
            if event_id not in accepted:
                accepted[event_id] = event
    return {"accepted": accepted, "bad": bad, "stats": stats}
