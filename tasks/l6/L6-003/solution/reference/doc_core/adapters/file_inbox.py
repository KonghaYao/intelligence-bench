import os
from pathlib import Path


class FileInbox:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def _safe_name(self, filename):
        name = Path(str(filename)).name
        if not name or name in (".", ".."):
            raise ValueError("invalid batch filename")
        return name

    def write_batch(self, filename, data):
        name = self._safe_name(filename)
        path = self.directory / name
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        return str(path)

    def list_batches(self):
        return [path.name for path in sorted(self.directory.glob("*.json")) if path.is_file()]

    def read_batch(self, filename):
        name = self._safe_name(filename)
        path = self.directory / name
        if not path.exists():
            raise FileNotFoundError("batch not found: %s" % name)
        with open(path, "rb") as handle:
            return handle.read()
