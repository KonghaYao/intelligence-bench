from synccore.contracts.models import Record


class SimulatedSourcePlugin:
    """Second source plugin, using only existing contracts."""

    def __init__(self, options):
        self.options = dict(options or {})

    def read(self):
        if self.options.get("raise") or self.options.get("fail"):
            raise RuntimeError(
                self.options.get("message") or "simulated source failure"
            )

        records = self.options.get("records", [])
        for index, item in enumerate(records):
            if isinstance(item, dict):
                if "id" in item:
                    key = str(item["id"])
                elif "key" in item:
                    key = str(item["key"])
                else:
                    key = str(index + 1)
                value = item.get("value", item)
            else:
                key = str(index + 1)
                value = item
            yield Record(key=key, value=value, raw=item)
