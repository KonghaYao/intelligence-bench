"""safejson 2.0.0 - hardened JSON wrapper (fixes ADV-SJ-2025-001/002).

Breaking changes relative to 1.0.0:
- ``loads`` parses decimal numbers as ``Decimal`` by default.
- ``loads`` rejects non-standard constants (NaN/Infinity).
- ``dumps`` no longer accepts the ``canonical`` keyword; callers must pass
  ``sort_keys`` and ``separators`` explicitly.
"""

__version__ = "2.0.0"
PACKAGE_NAME = "safejson"

import json as _json
from decimal import Decimal as _Decimal


def _reject_constant(token):
    raise ValueError("non-standard JSON constant rejected: %s" % (token,))


def loads(text, *, parse_float=_Decimal, parse_int=int, parse_constant=None):
    """Parse JSON text with hardened defaults."""
    if parse_constant is None:
        parse_constant = _reject_constant
    return _json.loads(
        text,
        parse_float=parse_float,
        parse_int=parse_int,
        parse_constant=parse_constant,
    )


def dumps(obj, *, sort_keys=False, indent=None, separators=None, ensure_ascii=True):
    """Serialize *obj* to JSON text."""
    return _json.dumps(
        obj,
        sort_keys=sort_keys,
        indent=indent,
        separators=separators,
        ensure_ascii=ensure_ascii,
    )
