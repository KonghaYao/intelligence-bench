"""safejson 1.0.0 - legacy JSON wrapper vendored by invoice_worker."""

__version__ = "1.0.0"
PACKAGE_NAME = "safejson"

import json as _json


def loads(text):
    """Parse JSON text.

    Legacy behaviour: non-standard constants such as NaN/Infinity are
    accepted by the underlying parser (see advisory ADV-SJ-2025-001).
    """
    return _json.loads(text)


def dumps(obj, *, canonical=False, sort_keys=False, indent=None, separators=None):
    """Serialize *obj* to JSON text."""
    if canonical:
        sort_keys = True
        separators = (",", ":")
    return _json.dumps(obj, sort_keys=sort_keys, indent=indent, separators=separators)
