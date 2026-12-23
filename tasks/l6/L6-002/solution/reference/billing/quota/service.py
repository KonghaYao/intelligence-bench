from ..domain.errors import ValidationError


class QuotaService:
    def __init__(self, repository):
        self.repository = repository

    def evaluate(self, tenant_id, limit_cents):
        if not isinstance(limit_cents, int) or limit_cents < 0:
            raise ValidationError("limit_cents must be a non-negative integer")
        balance_cents, currency = self.repository.get_balance(tenant_id)
        remaining = int(limit_cents) - int(balance_cents)
        return {
            "tenant_id": tenant_id,
            "balance_cents": int(balance_cents),
            "currency": currency,
            "limit_cents": int(limit_cents),
            "remaining_cents": remaining,
            "within_limit": remaining >= 0,
            "exceeded": remaining < 0,
        }
