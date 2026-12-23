import hashlib
import json
import re
from pathlib import Path

from ..domain.errors import ValidationError
from ..domain.models import Rule, format_datetime, parse_datetime


def _canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _norm(key):
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _find(data, names, default=None):
    lowered = {_norm(k): v for k, v in data.items()}
    for name in names:
        key = _norm(name)
        if key in lowered:
            return lowered[key]
    return default


def _require_str(value, field_name):
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("%s must be a non-empty string" % field_name)
    return value.strip()


def _parse_version(raw):
    value = _find(raw, ["version", "rule_version", "rules_version", "rulepack_version"])
    if value is None:
        raise ValidationError("rule version is required")
    text = str(value).strip()
    if not re.fullmatch(r"v?\d+(?:\.\d+)*", text, re.IGNORECASE):
        raise ValidationError("invalid rule version: %r" % (value,))
    if text and not text.lower().startswith("v"):
        text = "v" + text
    return text


def _parse_price_cents(raw):
    value = _find(
        raw,
        [
            "unit_price_cents",
            "price_cents",
            "rate_cents",
            "fee_cents",
            "unit_price",
            "price",
            "rate",
            "fee",
        ],
    )
    if value is None or isinstance(value, bool):
        raise ValidationError("rule price is required")
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValidationError("invalid rule price: %r" % (value,)) from exc
    if number < 0:
        raise ValidationError("rule price must be non-negative")
    if number == int(number):
        return int(number)
    return int(round(number))


def _parse_base_cents(raw):
    value = _find(raw, ["base_cents", "base_fee_cents", "base_price_cents", "base_fee", "base"])
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ValidationError("invalid base price")
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValidationError("invalid base price: %r" % (value,)) from exc
    if number < 0:
        raise ValidationError("base price must be non-negative")
    return int(round(number))


def parse_rule_dict(data, tenant_id):
    if not isinstance(data, dict):
        raise ValidationError("rule file must contain a JSON object")
    payload = data.get("rule") if isinstance(data.get("rule"), dict) else data
    version = _parse_version(payload)
    start_raw = _find(
        payload,
        [
            "effective_from",
            "valid_from",
            "start",
            "starts_at",
            "start_time",
            "effective_at",
            "begin",
            "valid_start",
        ],
    )
    if start_raw is None:
        raise ValidationError("rule effective_from is required")
    effective_from = parse_datetime(start_raw)
    end_raw = _find(
        payload,
        [
            "effective_to",
            "valid_to",
            "end",
            "ends_at",
            "end_time",
            "effective_until",
            "finish",
            "valid_end",
        ],
    )
    effective_to = None
    if end_raw is not None:
        effective_to = parse_datetime(end_raw)
        if effective_to <= effective_from:
            raise ValidationError("rule effective_to must be after effective_from")
    currency_raw = _find(payload, ["currency", "currency_code"])
    currency = _require_str(currency_raw, "currency") if currency_raw is not None else "USD"
    unit_price_cents = _parse_price_cents(payload)
    base_cents = _parse_base_cents(payload)
    rule_hash = hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()
    return Rule(
        tenant_id=str(tenant_id),
        version=version,
        effective_from=effective_from,
        effective_to=effective_to,
        currency=currency.upper(),
        unit_price_cents=unit_price_cents,
        base_cents=base_cents,
        raw=dict(payload),
        rule_hash=rule_hash,
    )


def parse_rule_file(path, tenant_id):
    file_path = Path(path)
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise ValidationError("cannot read rule file %s: %s" % (path, exc)) from exc
    return parse_rule_dict(data, tenant_id)
