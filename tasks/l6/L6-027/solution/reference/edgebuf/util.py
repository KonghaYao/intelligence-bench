import os
import json
import hashlib
import zlib


def canon(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def sha_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha_obj(obj):
    return sha_bytes(canon(obj))


def crc32(data, value=0):
    return zlib.crc32(data, value) & 0xffffffff


def json_load_bytes(data):
    return json.loads(data.decode('utf-8'))


def read_json(path):
    with open(path, 'rb') as f:
        return json_load_bytes(f.read())


def atomic_write_bytes(path, data):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = os.path.join(parent, '.' + os.path.basename(path) + '.' + str(os.getpid()) + '.tmp')
    with open(tmp, 'wb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def atomic_write_json(path, obj):
    atomic_write_bytes(path, canon(obj))


def save_wrapped(path, body):
    atomic_write_json(path, {'sha256': sha_obj(body), 'body': body})


def load_wrapped(path):
    raw = read_json(path)
    if not isinstance(raw, dict) or 'body' not in raw or 'sha256' not in raw:
        raise ValueError('invalid wrapper')
    if sha_obj(raw['body']) != raw['sha256']:
        raise ValueError('checksum mismatch')
    return raw['body']


def tree_size(path):
    total = 0
    if not os.path.exists(path):
        return 0
    for root, dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def parse_size(value):
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    s = str(value).strip().lower().replace(' ', '')
    mult = 1
    for suffix, m in [('gib', 1024 ** 3), ('gb', 1024 ** 3), ('mib', 1024 ** 2), ('mb', 1024 ** 2), ('kib', 1024), ('kb', 1024), ('b', 1)]:
        if s.endswith(suffix):
            mult = m
            s = s[:-len(suffix)]
            break
    return int(float(s) * mult)


def append_line(path, obj):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    line = canon(obj) + bytes((10,))
    with open(path, 'ab') as f:
        f.write(line)
        f.flush()
