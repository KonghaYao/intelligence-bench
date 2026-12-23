from ..domain.errors import ValidationError
from ..domain.models import (
    RatingResult,
    billing_period,
    quantity_to_cents,
)


class RatingEngine:
    """Rate usage events against versioned rules selected by occurred_at."""

    def __init__(self, repository):
        self.repository = repository

    def select_rule(self, event):
        rules = [
            rule
            for rule in self.repository.list_rules(event.tenant_id)
            if rule.applies(event.occurred_at)
        ]
        if not rules:
            raise ValidationError(
                "no rule applies to event %s at %s"
                % (event.event_id, event.occurred_at.isoformat())
            )
        rules.sort(key=lambda r: (r.effective_from, r.version))
        return rules[-1]

    def rate(self, event):
        rule = self.select_rule(event)
        amount_cents = quantity_to_cents(
            event.quantity, rule.unit_price_cents, rule.base_cents
        )
        period = billing_period(event.occurred_at)
        settled = bool(
            self.repository.is_period_settled(event.tenant_id, period)
        )
        kind = "adjustment" if settled else "charge"
        reference_period = period if settled else None
        return RatingResult(
            event=event,
            rule=rule,
            amount_cents=amount_cents,
            currency=rule.currency,
            kind=kind,
            billing_period=period,
            reference_period=reference_period,
        )
