import json


class SimpleExporter:
    def export(self, snapshot):
        return json.dumps(
            {
                "doc_id": snapshot.get("doc_id"),
                "through_count": snapshot.get("through_count"),
                "state_hash": snapshot.get("state_hash"),
                "state": snapshot.get("state"),
            },
            sort_keys=True,
            ensure_ascii=False,
            indent=2,
        ) + "\n"
