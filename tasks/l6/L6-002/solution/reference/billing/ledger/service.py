import hashlib
import json

from ..domain.models import decimal_text


def _canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def build_entry(result):
    event = result.event
    entry = {
        "entry_id": "entry:%s" % event.event_id,
        "tenant_id": event.tenant_id,
        "event_id": event.event_id,
        "kind": result.kind,
        "rule_version": result.rule.version,
        "amount_cents": int(result.amount_cents),
        "currency": result.currency,
        "billing_period": result.billing_period,
        "reference_period": result.reference_period,
        "occurred_at": event.occurred_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "quantity": decimal_text(event.quantity),
        "unit_price_cents": int(result.rule.unit_price_cents),
        "base_cents": int(result.rule.base_cents),
    }
    hash_payload = {
        "entry_id": entry["entry_id"],
        "tenant_id": entry["tenant_id"],
        "event_id": entry["event_id"],
        "kind": entry["kind"],
        "rule_version": entry["rule_version"],
        "amount_cents": entry["amount_cents"],
        "currency": entry["currency"],
        "billing_period": entry["billing_period"],
        "reference_period": entry["reference_period"],
        "occurred_at": entry["occurred_at"],
        "quantity": entry["quantity"],
        "unit_price_cents": entry["unit_price_cents"],
        "base_cents": entry["base_cents"],
    }
    entry["entry_hash"] = hashlib.sha256(
        _canonical(hash_payload).encode("utf-8")
    ).hexdigest()
    return entry


class LedgerService:
    def __init__(self, repository):
        self.repository = repository

    def record_rating(self, result, batch_id=None):
        entry = build_entry(result)
        if batch_id is not None:
            entry["batch_id"] = str(batch_id)
        return bool(self.repository.record_ledger_entry(result.event.tenant_id, entry))
