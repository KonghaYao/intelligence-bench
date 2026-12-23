import json

from ..domain.errors import ValidationError
from ..domain.models import (
    UsageEvent,
    canonical_quantity,
    decimal_text,
    format_datetime,
    parse_datetime,
)


def _first(mapping, names):
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return None


def _parse_event(raw, tenant_id):
    if not isinstance(raw, dict):
        raise ValidationError("usage event must be a JSON object")
    event_id = _first(raw, ["event_id", "eventId", "id", "uuid", "message_id"])
    if event_id is None or str(event_id).strip() == "":
        raise ValidationError("usage event event_id is required")
    recorded_tenant = _first(raw, ["tenant_id", "tenantId", "tenant", "account_id", "account"])
    if recorded_tenant is not None and str(recorded_tenant) != str(tenant_id):
        return None
    occurred_raw = _first(
        raw,
        [
            "occurred_at",
            "event_time",
            "eventTime",
            "timestamp",
            "time",
            "ts",
            "occurred",
            "created_at",
        ],
    )
    if occurred_raw is None:
        raise ValidationError("usage event occurred_at is required")
    occurred_at = parse_datetime(occurred_raw)
    quantity_raw = _first(raw, ["quantity", "qty", "units", "usage", "count", "volume", "value"])
    if quantity_raw is None:
        quantity = canonical_quantity(0)
    else:
        quantity = canonical_quantity(quantity_raw)
    payload = dict(raw)
    payload["tenant_id"] = str(tenant_id)
    payload["event_id"] = str(event_id)
    return UsageEvent(
        tenant_id=str(tenant_id),
        event_id=str(event_id),
        occurred_at=occurred_at,
        quantity=quantity,
        payload=payload,
    )


class IngestionService:
    def __init__(self, repository):
        self.repository = repository

    def ingest_text(self, tenant_id, text, batch_id=None):
        accepted = 0
        duplicates = 0
        skipped = 0
        for line_no, line in enumerate((text or "").splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                raw = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValidationError(
                    "invalid JSON on line %d: %s" % (line_no, exc)
                ) from exc
            event = _parse_event(raw, tenant_id)
            if event is None:
                skipped += 1
                continue
            if batch_id is not None:
                event = UsageEvent(
                    tenant_id=event.tenant_id,
                    event_id=event.event_id,
                    occurred_at=event.occurred_at,
                    quantity=event.quantity,
                    payload={
                        **event.payload,
                        "batch_id": str(batch_id),
                    },
                    batch_id=str(batch_id),
                )
            else:
                payload_batch = _first(
                    event.payload, ["batch_id", "batchId", "batch"]
                )
                if payload_batch is not None:
                    event = UsageEvent(
                        tenant_id=event.tenant_id,
                        event_id=event.event_id,
                        occurred_at=event.occurred_at,
                        quantity=event.quantity,
                        payload=event.payload,
                        batch_id=str(payload_batch),
                    )
            inserted = self.repository.insert_event(event)
            if inserted:
                accepted += 1
            else:
                duplicates += 1
        return accepted, duplicates

    def ingest_file(self, tenant_id, path, batch_id=None):
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
        return self.ingest_text(tenant_id, text, batch_id)
