"""Compatibility adapter between invoice_worker and safejson 2.0.0.

safejson 2.0.0 changed its default numeric parsing to Decimal and removed the
``canonical`` keyword from ``dumps``. invoice_worker's business outputs are
defined in terms of the original float-based parsing and canonical compact
JSON, so this adapter restores those semantics explicitly via the supported
2.x API.
"""

import safejson


def loads(text):
    return safejson.loads(text, parse_float=float)


def dumps(obj):
    return safejson.dumps(obj, sort_keys=True, separators=(",", ":"))
