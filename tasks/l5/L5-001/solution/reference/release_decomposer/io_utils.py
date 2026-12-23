import json
import os
import tempfile


def load_json(path):
    with open(path, 'r', encoding='utf-8') as handle:
        return json.load(handle)


def dumps_deterministic(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        indent=2,
    ) + '\n'


def write_json_atomic(path, value):
    payload = dumps_deterministic(value)
    target = os.path.abspath(path)
    parent = os.path.dirname(target) or os.curdir
    os.makedirs(parent, exist_ok=True)

    fd, temporary = tempfile.mkstemp(
        prefix='.release_decomposer-',
        suffix='.tmp',
        dir=parent,
    )
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
