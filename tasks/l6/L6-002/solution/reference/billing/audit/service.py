class AuditService:
    def __init__(self, repository):
        self.repository = repository

    def list_for_tenant(self, tenant_id):
        return list(self.repository.list_audit(tenant_id))
