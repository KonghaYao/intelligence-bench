import json
from pathlib import Path

from .errors import SpecValidationError
from .timeutil import parse_utc_datetime

VALID_MODES = ("dual-key", "single-key")


def _nonempty_string(value):
    return isinstance(value, str) and value.strip() != ""


def load_spec(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise SpecValidationError("INVALID_SPEC", f"cannot read spec: {exc}") from exc
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError) as exc:
        raise SpecValidationError("INVALID_SPEC", f"invalid JSON: {exc}") from exc
    return validate_spec(data)


def validate_spec(data):
    if not isinstance(data, dict):
        raise SpecValidationError("INVALID_SPEC", "spec must be an object")

    campaign = data.get("campaign")
    if not _nonempty_string(campaign):
        raise SpecValidationError("INVALID_SPEC", "campaign must be a non-empty string")

    max_parallel = data.get("max_parallel")
    if not isinstance(max_parallel, int) or isinstance(max_parallel, bool) or max_parallel < 1:
        raise SpecValidationError("INVALID_SPEC", "max_parallel must be an integer >= 1")

    credentials = data.get("credentials")
    if not isinstance(credentials, list) or len(credentials) == 0:
        raise SpecValidationError("INVALID_SPEC", "credentials must be a non-empty array")

    seen_ids = set()
    normalized_credentials = []

    for index, credential in enumerate(credentials):
        if not isinstance(credential, dict):
            raise SpecValidationError("INVALID_SPEC", f"credential at index {index} must be an object")

        credential_id = credential.get("id")
        if not _nonempty_string(credential_id):
            raise SpecValidationError("INVALID_SPEC", f"credential at index {index} has invalid id")
        if credential_id in seen_ids:
            raise SpecValidationError("INVALID_SPEC", f"duplicate credential id: {credential_id}")
        seen_ids.add(credential_id)

        provider = credential.get("provider")
        if not _nonempty_string(provider):
            raise SpecValidationError("INVALID_SPEC", f"credential {credential_id} has invalid provider")

        owner = credential.get("owner")
        if not _nonempty_string(owner):
            raise SpecValidationError("INVALID_SPEC", f"credential {credential_id} has invalid owner")

        mode = credential.get("mode")
        if mode not in VALID_MODES:
            raise SpecValidationError("INVALID_MODE", f"credential {credential_id} has unknown mode: {mode!r}")

        consumers = credential.get("consumers")
        if not isinstance(consumers, list):
            raise SpecValidationError("INVALID_SPEC", f"credential {credential_id} consumers must be an array")
        if len(consumers) == 0:
            raise SpecValidationError("NO_CONSUMERS", f"credential {credential_id} has no consumers")

        normalized_consumers = []
        seen_consumer_names = set()
        for consumer_index, consumer in enumerate(consumers):
            if not isinstance(consumer, dict):
                raise SpecValidationError(
                    "INVALID_SPEC",
                    f"credential {credential_id} consumer at index {consumer_index} must be an object",
                )
            name = consumer.get("name")
            consumer_owner = consumer.get("owner")
            if not _nonempty_string(name):
                raise SpecValidationError(
                    "INVALID_SPEC",
                    f"credential {credential_id} consumer at index {consumer_index} has invalid name",
                )
            if not _nonempty_string(consumer_owner):
                raise SpecValidationError(
                    "INVALID_SPEC",
                    f"credential {credential_id} consumer {name} has invalid owner",
                )
            if name in seen_consumer_names:
                raise SpecValidationError(
                    "INVALID_SPEC",
                    f"credential {credential_id} has duplicate consumer name: {name}",
                )
            seen_consumer_names.add(name)
            normalized_consumers.append({"name": name, "owner": consumer_owner})

        maintenance_window = None
        if mode == "single-key":
            raw_window = credential.get("maintenance_window")
            if not isinstance(raw_window, dict):
                raise SpecValidationError(
                    "WINDOW_REQUIRED",
                    f"single-key credential {credential_id} requires maintenance_window",
                )
            start = raw_window.get("start")
            end = raw_window.get("end")
            if not isinstance(start, str) or not isinstance(end, str):
                raise SpecValidationError(
                    "WINDOW_REQUIRED",
                    f"single-key credential {credential_id} has invalid maintenance_window",
                )
            try:
                start_dt = parse_utc_datetime(start)
                end_dt = parse_utc_datetime(end)
            except ValueError as exc:
                raise SpecValidationError(
                    "WINDOW_REQUIRED",
                    f"single-key credential {credential_id} has invalid maintenance_window: {exc}",
                ) from exc
            if not start_dt < end_dt:
                raise SpecValidationError(
                    "WINDOW_REQUIRED",
                    f"single-key credential {credential_id} maintenance_window start must be before end",
                )
            maintenance_window = {"start": start, "end": end}

        normalized_credentials.append(
            {
                "id": credential_id,
                "provider": provider,
                "owner": owner,
                "mode": mode,
                "consumers": normalized_consumers,
                "maintenance_window": maintenance_window,
            }
        )

    return {
        "campaign": campaign,
        "max_parallel": max_parallel,
        "credentials": normalized_credentials,
    }
