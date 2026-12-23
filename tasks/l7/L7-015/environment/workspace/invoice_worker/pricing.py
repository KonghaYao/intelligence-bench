"""Deterministic invoice and discount calculation (stdlib-only business core)."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math

LEGACY_RATES = {
    "DEM": "1.95583",
    "FRF": "6.55957",
    "ITL": "1936.27",
    "ESP": "166.386",
}
SUPPORTED_CURRENCIES = {"EUR", "USD", "GBP"}


class InvoiceError(ValueError):
    def __init__(self, code, invoice_id=None):
        super().__init__(code)
        self.code = code
        self.invoice_id = invoice_id


def _money(value):
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _to_decimal(value, code, invoice_id):
    if isinstance(value, bool) or value is None:
        raise InvoiceError(code, invoice_id)
    try:
        if isinstance(value, float):
            if not math.isfinite(value):
                raise InvoiceError(code, invoice_id)
            dec = Decimal(str(value))
        elif isinstance(value, int):
            dec = Decimal(value)
        elif isinstance(value, str):
            text = value.strip()
            if not text:
                raise InvoiceError(code, invoice_id)
            dec = Decimal(text)
        else:
            raise InvoiceError(code, invoice_id)
    except (InvalidOperation, ValueError):
        raise InvoiceError(code, invoice_id)
    if not dec.is_finite():
        raise InvoiceError(code, invoice_id)
    return dec


def process_invoice(payload):
    if not isinstance(payload, dict):
        raise InvoiceError("invalid_request")

    invoice_id = payload.get("invoice_id")
    if not isinstance(invoice_id, str) or not invoice_id.strip():
        raise InvoiceError("missing_invoice_id")
    invoice_id = invoice_id.strip()

    customer = payload.get("customer", "")
    if not isinstance(customer, str):
        raise InvoiceError("invalid_customer", invoice_id)

    currency_raw = payload.get("currency", "EUR")
    if not isinstance(currency_raw, str):
        raise InvoiceError("unsupported_currency", invoice_id)
    source_currency = currency_raw.strip().upper()
    if source_currency in LEGACY_RATES:
        rate_text = LEGACY_RATES[source_currency]
        rate = Decimal(rate_text)
        currency = "EUR"
    elif source_currency in SUPPORTED_CURRENCIES:
        rate_text = "1"
        rate = Decimal("1")
        currency = source_currency
    else:
        raise InvoiceError("unsupported_currency", invoice_id)

    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise InvoiceError("empty_items", invoice_id)

    lines = []
    subtotal = Decimal("0.00")
    for item in items:
        if not isinstance(item, dict):
            raise InvoiceError("invalid_item", invoice_id)
        sku = item.get("sku")
        if not isinstance(sku, str) or not sku.strip():
            raise InvoiceError("invalid_sku", invoice_id)
        sku = sku.strip()

        qty = item.get("qty")
        if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
            raise InvoiceError("invalid_quantity", invoice_id)

        unit_raw = _to_decimal(item.get("unit_price"), "invalid_price", invoice_id)
        if unit_raw < 0:
            raise InvoiceError("invalid_price", invoice_id)

        if rate == 1:
            unit_price = _money(unit_raw)
        else:
            unit_price = _money(unit_raw / rate)
        line_total = _money(unit_price * qty)
        subtotal += line_total
        lines.append(
            {
                "sku": sku,
                "qty": qty,
                "unit_price": f"{unit_price:.2f}",
                "line_total": f"{line_total:.2f}",
            }
        )

    subtotal = _money(subtotal)

    discount_payload = payload.get("discount")
    if discount_payload is None:
        discount_payload = {"type": "none", "value": 0}
    if not isinstance(discount_payload, dict):
        raise InvoiceError("invalid_discount", invoice_id)

    dtype = discount_payload.get("type", "none")
    if dtype is None:
        dtype = "none"
    if not isinstance(dtype, str):
        raise InvoiceError("invalid_discount", invoice_id)
    dtype = dtype.strip().lower()

    if dtype == "none":
        discount = Decimal("0.00")
    elif dtype == "percent":
        pct = _to_decimal(discount_payload.get("value", 0), "invalid_discount", invoice_id)
        if pct < 0 or pct > 100:
            raise InvoiceError("invalid_discount", invoice_id)
        discount = _money(subtotal * pct / Decimal("100"))
    elif dtype == "fixed":
        value = _to_decimal(discount_payload.get("value", 0), "invalid_discount", invoice_id)
        if value < 0 or value > subtotal:
            raise InvoiceError("invalid_discount", invoice_id)
        discount = _money(value)
    else:
        raise InvoiceError("invalid_discount", invoice_id)

    total = _money(subtotal - discount)
    return {
        "ok": True,
        "invoice_id": invoice_id,
        "customer": customer.strip(),
        "currency": currency,
        "source_currency": source_currency,
        "fx_rate": rate_text,
        "lines": lines,
        "subtotal": f"{subtotal:.2f}",
        "discount": f"{discount:.2f}",
        "total": f"{total:.2f}",
    }
