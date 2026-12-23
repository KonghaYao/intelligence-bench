"""Executable module entry point for python -m reconcile_pipeline."""

import json

from . import reconcile


def _ledger_fetcher():
    return {
        "status": "ok",
        "generated_at": 100,
        "records": [
            {
                "event_id": "evt-001",
                "account": "acct-1",
                "amount_minor": 1200,
                "currency": "USD",
                "status": "settled",
                "source_ts": 100,
            }
        ],
    }


def _bank_fetcher():
    return {
        "status": "ok",
        "generated_at": 101,
        "records": [
            {
                "event_id": "evt-001",
                "account": "acct-1",
                "amount_minor": 1200,
                "currency": "USD",
                "status": "settled",
                "source_ts": 100,
            }
        ],
    }


def main():
    policy = {
        "sources": [
            {"name": "ledger", "priority": 1},
            {"name": "bank", "priority": 2},
        ]
    }
    report = reconcile(
        {"ledger": _ledger_fetcher, "bank": _bank_fetcher}, policy
    )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
