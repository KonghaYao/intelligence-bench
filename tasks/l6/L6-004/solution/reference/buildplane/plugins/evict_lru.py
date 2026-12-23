class LRUEviction:
    def order(self, objects):
        return sorted(
            list(objects),
            key=lambda obj: (
                obj.last_accessed_at if obj.last_accessed_at is not None else obj.created_at,
                obj.created_at,
                obj.hash,
            ),
        )
