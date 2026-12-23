from urllib.parse import quote

ACTIONABLE_STATES = ("orphan", "underpaid", "matched", "overpaid")


def _event_sort_key(event):
    return (event.get("occurred_at", 0), event.get("event_id", ""))


def _quoted(value):
    return quote(str(value), safe="")


def make_action_id(order_id, before, after, order_amount_cents, payments):
    payment_part = ",".join(
        "%s=%d" % (_quoted(payment_id), amount_cents)
        for payment_id, amount_cents in sorted(payments)
    )
    if not payment_part:
        payment_part = "-"
    amount_part = "none" if order_amount_cents is None else str(order_amount_cents)
    return "act::%s::%s::%s::%s::%s" % (
        _quoted(order_id),
        before,
        after,
        amount_part,
        payment_part,
    )


def _make_action(order_id, before, after, order_amount_cents, paymap):
    payments = [[payment_id, paymap[payment_id]] for payment_id in sorted(paymap)]
    action_id = make_action_id(
        order_id,
        before,
        after,
        order_amount_cents,
        [(item[0], item[1]) for item in payments],
    )
    return {
        "action_id": action_id,
        "action_type": "case_status_change",
        "order_id": order_id,
        "before": before,
        "after": after,
        "order_amount_cents": order_amount_cents,
        "effective_payments": payments,
    }


def compute_ledger(state, now_ms):
    events = list(state.get("events", {}).values())
    orders_by_id = {}
    payments_by_id = {}
    for event in events:
        kind = event.get("kind")
        if kind == "order_created":
            orders_by_id.setdefault(event["order_id"], []).append(event)
        elif kind == "payment_succeeded":
            payments_by_id.setdefault(event["payment_id"], []).append(event)

    canonical_orders = {}
    for order_id, order_events in orders_by_id.items():
        canonical_orders[order_id] = sorted(order_events, key=_event_sort_key)[0]

    conflicts = []
    canonical_payments = {}
    for payment_id, payment_events in payments_by_id.items():
        variants = sorted(
            set((event["order_id"], event["amount_cents"]) for event in payment_events)
        )
        ordered_events = sorted(payment_events, key=_event_sort_key)
        kept = ordered_events[0]
        canonical_payments[payment_id] = kept
        if len(variants) > 1:
            conflicts.append(
                {
                    "payment_id": payment_id,
                    "variants": [[item[0], item[1]] for item in variants],
                    "event_ids": sorted(event["event_id"] for event in payment_events),
                    "kept_event_id": kept["event_id"],
                }
            )
    conflicts.sort(key=lambda item: item["payment_id"])

    timelines = {}
    for order_id, event in canonical_orders.items():
        timelines.setdefault(order_id, []).append((event["occurred_at"], event["event_id"], 0, event))
    for payment_id, event in canonical_payments.items():
        timelines.setdefault(event["order_id"], []).append(
            (event["occurred_at"], event["event_id"], 1, event)
        )

    cases = {}
    expected_actions = {}
    counts = {
        "matched": 0,
        "underpaid": 0,
        "overpaid": 0,
        "orphan": 0,
        "missing_payment": 0,
        "pending": 0,
        "quarantine": len(state.get("quarantine", {})),
        "conflicts": len(conflicts),
    }

    for order_id in sorted(timelines):
        ordered = sorted(timelines[order_id], key=lambda item: (item[0], item[1], item[2]))
        has_order = False
        order_amount = None
        order_time = None
        paymap = {}
        current = "none"
        for occurred_at, event_id, kind_order, event in ordered:
            if kind_order == 0:
                has_order = True
                order_amount = event["amount_cents"]
                order_time = event["occurred_at"]
            else:
                paymap[event["payment_id"]] = event["amount_cents"]
            total = sum(paymap.values())
            if not has_order:
                status = "orphan" if paymap else "none"
            elif not paymap:
                if now_ms is None or now_ms >= order_time:
                    status = "missing_payment"
                else:
                    status = "pending"
            elif total < order_amount:
                status = "underpaid"
            elif total == order_amount:
                status = "matched"
            else:
                status = "overpaid"
            if status != current:
                if status in ACTIONABLE_STATES:
                    action = _make_action(order_id, current, status, order_amount if has_order else None, paymap)
                    expected_actions[action["action_id"]] = action
                current = status

        effective_payments = [[payment_id, paymap[payment_id]] for payment_id in sorted(paymap)]
        paid_cents = sum(paymap.values())
        cases[order_id] = {
            "status": current,
            "has_order": has_order,
            "order_amount_cents": order_amount if has_order else None,
            "paid_cents": paid_cents,
            "effective_payments": effective_payments,
        }
        if current in counts:
            counts[current] += 1

    return {
        "conflicts": conflicts,
        "cases": cases,
        "counts": counts,
        "actions": expected_actions,
    }
