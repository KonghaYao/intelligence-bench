import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from .errors import ValidationError


def utc_now():
    return format_datetime(datetime.now(timezone.utc))


def parse_datetime(value):
    if isinstance(value, bool) or value is None:
        raise ValidationError("invalid datetime value")
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError) as exc:
            raise ValidationError("invalid epoch datetime") from exc
    text = str(value).strip()
    if not text:
        raise ValidationError("empty datetime value")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        text = text + "T00:00:00+00:00"
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        if re.fullmatch(r"\d{9,13}", text):
            try:
                stamp = float(text)
                if len(text) >= 13:
                    stamp = stamp / 1000.0
                return datetime.fromtimestamp(stamp, tz=timezone.utc)
            except (OverflowError, OSError, ValueError) as exc:
                raise ValidationError("invalid datetime value") from exc
        raise ValidationError("invalid datetime value: %r" % (value,))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_datetime(value):
    if isinstance(value, str):
        value = parse_datetime(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def billing_period(value):
    dt = parse_datetime(value) if not isinstance(value, datetime) else value
    return "%04d-%02d" % (dt.year, dt.month)


def canonical_quantity(value):
    if isinstance(value, bool) or value is None:
        raise ValidationError("invalid quantity")
    if isinstance(value, int):
        return Decimal(value)
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError("invalid quantity: %r" % (value,)) from exc
    if not dec.is_finite():
        raise ValidationError("invalid quantity: %r" % (value,))
    return dec


def quantity_to_cents(quantity, unit_price_cents, base_cents=0):
    amount = canonical_quantity(quantity) * Decimal(int(unit_price_cents)) + Decimal(int(base_cents))
    return int(amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def decimal_text(value):
    dec = canonical_quantity(value)
    if dec == dec.to_integral_value():
        return str(int(dec))
    return format(dec.normalize(), "f")


@dataclass(frozen=True)
class Rule:
    tenant_id: str
    version: str
    effective_from: datetime
    effective_to: object
    currency: str
    unit_price_cents: int
    base_cents: int
    raw: dict = field(default_factory=dict)
    rule_hash: str = ""

    def applies(self, occurred_at):
        if occurred_at < self.effective_from:
            return False
        if self.effective_to is not None and occurred_at >= self.effective_to:
            return False
        return True

    def to_dict(self):
        return {
            "tenant_id": self.tenant_id,
            "version": self.version,
            "effective_from": format_datetime(self.effective_from),
            "effective_to": format_datetime(self.effective_to) if self.effective_to else None,
            "currency": self.currency,
            "unit_price_cents": self.unit_price_cents,
            "base_cents": self.base_cents,
            "rule_hash": self.rule_hash,
        }


@dataclass(frozen=True)
class UsageEvent:
    tenant_id: str
    event_id: str
    occurred_at: datetime
    quantity: Decimal
    payload: dict = field(default_factory=dict)
    batch_id: object = None


@dataclass(frozen=True)
class RatingResult:
    event: UsageEvent
    rule: Rule
    amount_cents: int
    currency: str
    kind: str
    billing_period: str
    reference_period: object = None
