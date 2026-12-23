"""Command-line interface for invoice_worker."""

import argparse
import sys

import safejson

from .pricing import InvoiceError, process_invoice


def _emit(payload):
    sys.stdout.write(safejson.dumps(payload, canonical=True) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="invoice_worker")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("process", help="process one invoice JSON document from stdin")
    args = parser.parse_args(argv)

    if args.command != "process":
        parser.error("unknown command")

    raw = sys.stdin.read()
    try:
        payload = safejson.loads(raw)
    except Exception:
        _emit({"ok": False, "error": "invalid_json", "invoice_id": None})
        return 2

    try:
        result = process_invoice(payload)
    except InvoiceError as exc:
        _emit({"ok": False, "error": exc.code, "invoice_id": exc.invoice_id})
        return 2

    _emit(result)
    return 0
