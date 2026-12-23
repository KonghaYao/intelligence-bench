import json
import os
import tempfile
from pathlib import Path

from .storage import json_dumps


def validate_target(target):
    if not isinstance(target, str) or not target:
        raise ValueError("empty target")
    if target in (".", ".."):
        raise ValueError("invalid target")
    if "/" in target or chr(92) in target or "\x00" in target:
        raise ValueError("target must be a file name")
    return target


def materialize_payload(sink_dir, target, payload):
    validate_target(target)
    if not sink_dir:
        raise ValueError("sink directory is not configured")
    Path(sink_dir).mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        obj = json.loads(payload)
    else:
        obj = payload
    data = (json_dumps(obj) + "\n").encode("utf-8")
    final_path = os.path.join(str(sink_dir), target)
    fd, tmp_path = tempfile.mkstemp(
        prefix=".relayq-", suffix=".tmp", dir=str(sink_dir)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, final_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
    return final_path
