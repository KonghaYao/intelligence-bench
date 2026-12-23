"""Command-line interface for checkout_service."""

import argparse
import json
import sys

from .api import dispatch


def _emit(payload):
    sys.stdout.write(json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n")


def build_parser():
    parser = argparse.ArgumentParser(prog="checkout_service")
    sub = parser.add_subparsers(dest="command", required=True)

    pay = sub.add_parser("payments")
    pay.add_argument("--amount", default="0.00")
    pay.add_argument("--currency", default="EUR")

    hook = sub.add_parser("webhooks")
    hook.add_argument("--event", default="payment.succeeded")

    refund = sub.add_parser("refunds")
    refund.add_argument("--mode", default="batch")
    refund.add_argument("--amount", default="0.00")

    invoice = sub.add_parser("invoices")
    invoice.add_argument("--format", default="pdf")

    risk = sub.add_parser("risk")
    risk.add_argument("--score", type=int, default=0)

    ship = sub.add_parser("shipping")
    ship.add_argument("--speed", default="standard")
    ship.add_argument("--wrap", action="store_true")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "payments":
        payload = {"amount": args.amount, "currency": args.currency}
    elif args.command == "webhooks":
        payload = {"event": args.event}
    elif args.command == "refunds":
        payload = {"mode": args.mode, "amount": args.amount}
    elif args.command == "invoices":
        payload = {"format": args.format}
    elif args.command == "risk":
        payload = {"score": args.score}
    else:
        payload = {"speed": args.speed, "wrap": args.wrap}
    _emit(dispatch(args.command, payload))
    return 0
