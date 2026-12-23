from datetime import datetime, timedelta


def parse_utc_datetime(value):
    if not isinstance(value, str) or not value:
        raise ValueError("timestamp must be a non-empty string")
    text = value
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("invalid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include UTC timezone")
    if parsed.utcoffset() != timedelta(0):
        raise ValueError("timestamp must be in UTC")
    return parsed
