import datetime
import uuid


class SystemClock:
    def next_clock(self, doc_id, observed_max):
        return int(observed_max) + 1

    def timestamp(self):
        return datetime.datetime.now(datetime.timezone.utc).isoformat()


class UuidGenerator:
    def new_id(self):
        return str(uuid.uuid4())
