import os
import json
import struct
from .util import canon, crc32, sha_bytes, atomic_write_bytes, atomic_write_json, save_wrapped, load_wrapped

SEG_MAGIC = b'EBSEG1' + bytes((10,))
TRAILER = bytes((255, 255, 255, 255)) + b'EBEND'
MAX_RECORD = 8 * 1024 * 1024
KINDS = ('alarm', 'routine')


class StorageError(Exception):
    pass


class PartialSegment(Exception):
    def __init__(self, pos):
        self.pos = pos


def _header_bytes(kind, seg_id, created_at):
    h = {'format': 1, 'kind': kind, 'segment_id': seg_id, 'created_at': created_at}
    hb = canon(h)
    return SEG_MAGIC + struct.pack('>II', len(hb), crc32(hb)) + hb


def _parse_header(data):
    if len(data) < 15:
        raise PartialSegment(0)
    if not data.startswith(SEG_MAGIC):
        raise StorageError('bad segment magic')
    hlen, hcrc = struct.unpack_from('>II', data, len(SEG_MAGIC))
    if hlen <= 0 or hlen > 65536:
        raise StorageError('bad header length')
    start = len(SEG_MAGIC) + 8
    if len(data) < start + hlen:
        raise PartialSegment(0)
    hb = data[start:start + hlen]
    if crc32(hb) != hcrc:
        raise StorageError('bad header checksum')
    try:
        h = json.loads(hb.decode('utf-8'))
    except Exception:
        raise StorageError('bad header json')
    return h, start + hlen


def _scan_bytes(data):
    header, pos = _parse_header(data)
    kind = header.get('kind')
    seg_id = int(header.get('segment_id', 0))
    created_at = header.get('created_at', 0)
    running_crc = crc32(data[:pos])
    count = 0
    min_seq = None
    max_seq = None
    first_time = None
    last_time = None
    sealed = False
    while pos < len(data):
        if data.startswith(TRAILER, pos):
            if len(data) < pos + len(TRAILER) + 4:
                raise PartialSegment(pos)
            stored = struct.unpack_from('>I', data, pos + len(TRAILER))[0]
            if stored != running_crc:
                raise PartialSegment(pos)
            if pos + len(TRAILER) + 4 != len(data):
                raise StorageError('trailing bytes after seal')
            sealed = True
            pos = len(data)
            break
        start = pos
        if len(data) - pos < 4:
            raise PartialSegment(start)
        ln = struct.unpack_from('>I', data, pos)[0]
        if ln <= 0 or ln > MAX_RECORD:
            raise PartialSegment(start)
        if len(data) - pos < 8 + ln:
            raise PartialSegment(start)
        stored_crc = struct.unpack_from('>I', data, pos + 4)[0]
        payload = data[pos + 8:pos + 8 + ln]
        if crc32(payload) != stored_crc:
            raise PartialSegment(start)
        try:
            rec = json.loads(payload.decode('utf-8'))
        except Exception:
            raise PartialSegment(start)
        seq = rec.get('seq')
        if isinstance(seq, int):
            min_seq = seq if min_seq is None else min(min_seq, seq)
            max_seq = seq if max_seq is None else max(max_seq, seq)
        et = rec.get('event_time')
        if isinstance(et, (int, float)):
            first_time = et if first_time is None else min(first_time, et)
            last_time = et if last_time is None else max(last_time, et)
        count += 1
        running_crc = crc32(data[pos:pos + 8 + ln], running_crc)
        pos += 8 + ln
    info = {
        'kind': kind,
        'id': seg_id,
        'created_at': created_at,
        'count': count,
        'min_seq': min_seq,
        'max_seq': max_seq,
        'first_time': first_time,
        'last_time': last_time,
        'sealed': sealed,
        'size': len(data)
    }
    return info, sealed


def _file_sha(path):
    with open(path, 'rb') as f:
        return sha_bytes(f.read())


def _read_segment(path, allow_repair=False):
    with open(path, 'rb') as f:
        data = f.read()
    if not data:
        if allow_repair:
            return None
        raise StorageError('empty segment')
    try:
        info, sealed = _scan_bytes(data)
        info['sha256'] = sha_bytes(data)
        return info
    except PartialSegment as e:
        if not allow_repair:
            raise StorageError('partial segment: ' + path)
        trunc = data[:e.pos]
        if not trunc:
            try:
                os.unlink(path)
            except OSError:
                pass
            return None
        try:
            _parse_header(trunc)
        except Exception:
            try:
                os.unlink(path)
            except OSError:
                pass
            return None
        atomic_write_bytes(path, trunc)
        info, sealed = _scan_bytes(trunc)
        info['sha256'] = sha_bytes(trunc)
        return info


def _iter_payloads(data):
    header, pos = _parse_header(data)
    while pos < len(data):
        if data.startswith(TRAILER, pos):
            break
        ln = struct.unpack_from('>I', data, pos)[0]
        payload = data[pos + 8:pos + 8 + ln]
        yield json.loads(payload.decode('utf-8'))
        pos += 8 + ln


class SegmentLog:
    def __init__(self, data_dir, segment_max_bytes=32768, segment_max_age_sec=300.0, rollover_hook=None):
        self.data_dir = data_dir
        self.seg_dir = os.path.join(data_dir, 'segments')
        self.manifest_path = os.path.join(data_dir, 'manifest.json')
        self.manifest_bak = os.path.join(data_dir, 'manifest.bak')
        self.segment_max_bytes = int(segment_max_bytes)
        self.segment_max_age_sec = float(segment_max_age_sec)
        self.rollover_hook = rollover_hook
        os.makedirs(self.seg_dir, exist_ok=True)
        for k in KINDS:
            os.makedirs(os.path.join(self.seg_dir, k), exist_ok=True)
        self.sealed = []
        self.active = {}
        self.fh = {k: None for k in KINDS}
        self.next_seq = {k: 0 for k in KINDS}
        self.next_seg_id = {k: 1 for k in KINDS}
        self.generation = 0
        self.recover()

    def _default_manifest(self):
        return {'format': 1, 'generation': 0, 'segments': [], 'next_seq': {k: 0 for k in KINDS}}

    def _load_manifest(self):
        for p in (self.manifest_path, self.manifest_bak):
            if not os.path.exists(p):
                continue
            try:
                body = load_wrapped(p)
                if not isinstance(body, dict) or 'segments' not in body:
                    raise ValueError('bad manifest')
                return body
            except Exception:
                continue
        return self._default_manifest()

    def _save_manifest(self):
        body = {
            'format': 1,
            'generation': int(self.generation),
            'segments': sorted(self.sealed, key=lambda x: (x.get('kind'), int(x.get('id', 0)))),
            'next_seq': dict(self.next_seq)
        }
        if os.path.exists(self.manifest_path):
            try:
                with open(self.manifest_path, 'rb') as f:
                    old = f.read()
                atomic_write_bytes(self.manifest_bak, old)
            except OSError:
                pass
        save_wrapped(self.manifest_path, body)

    def _rel(self, kind, seg_id):
        return os.path.join('segments', kind, str(seg_id) + '.seg')

    def _path(self, kind, seg_id):
        return os.path.join(self.data_dir, self._rel(kind, seg_id))

    def recover(self):
        body = self._load_manifest()
        self.generation = int(body.get('generation', 0))
        manifest = {}
        for e in body.get('segments', []):
            try:
                key = (e['kind'], int(e['id']))
                manifest[key] = e
            except Exception:
                raise StorageError('bad manifest entry')
        ns = body.get('next_seq', {})
        for k in KINDS:
            self.next_seq[k] = int(ns.get(k, 0))
        found_keys = set()
        changed = False
        max_seg_id = {k: 0 for k in KINDS}
        for kind in KINDS:
            d = os.path.join(self.seg_dir, kind)
            names = [n for n in os.listdir(d) if n.endswith('.seg') and n[:-4].isdigit()]
            names.sort(key=lambda x: int(x[:-4]))
            unsealed = []
            for name in names:
                sid = int(name[:-4])
                max_seg_id[kind] = max(max_seg_id[kind], sid)
                path = os.path.join(d, name)
                expected = manifest.get((kind, sid))
                info = _read_segment(path, allow_repair=(expected is None))
                if info is None:
                    changed = True
                    continue
                found_keys.add((kind, sid))
                if info.get('kind') != kind or int(info.get('id', 0)) != sid:
                    raise StorageError('segment header mismatch')
                if expected is not None:
                    if not info.get('sealed'):
                        raise StorageError('manifest sealed segment is not sealed')
                    if int(expected.get('size', -1)) != int(info['size']) or expected.get('sha256') != info.get('sha256'):
                        raise StorageError('manifest segment checksum mismatch')
                else:
                    changed = True
                if info.get('sealed'):
                    ent = dict(info)
                    ent['file'] = self._rel(kind, sid)
                    manifest[(kind, sid)] = ent
                else:
                    unsealed.append((sid, path, info))
                if isinstance(info.get('max_seq'), int):
                    self.next_seq[kind] = max(self.next_seq[kind], info['max_seq'])
            if len(unsealed) > 1:
                unsealed.sort(key=lambda x: x[0])
                for sid, path, info in unsealed[:-1]:
                    if info.get('count', 0) > 0:
                        with open(path, 'rb') as f:
                            data = f.read()
                        tail = TRAILER + struct.pack('>I', crc32(data))
                        with open(path, 'ab') as f:
                            f.write(tail)
                            f.flush()
                            os.fsync(f.fileno())
                        info2 = _read_segment(path, False)
                        ent = dict(info2)
                        ent['file'] = self._rel(kind, sid)
                        manifest[(kind, sid)] = ent
                        self.next_seq[kind] = max(self.next_seq[kind], int(ent.get('max_seq') or 0))
                        changed = True
                unsealed = [unsealed[-1]]
            if unsealed:
                sid, path, info = unsealed[-1]
                self.active[kind] = {
                    'id': sid,
                    'path': path,
                    'created_at': info.get('created_at', 0),
                    'count': int(info.get('count', 0)),
                    'min_seq': info.get('min_seq'),
                    'max_seq': info.get('max_seq'),
                    'size': int(info.get('size', 0))
                }
            self.next_seg_id[kind] = max_seg_id[kind] + 1
        for key in manifest.keys():
            if key not in found_keys:
                raise StorageError('manifest file missing: ' + str(key))
        self.sealed = list(manifest.values())
        if changed:
            self.generation += 1
            self._save_manifest()

    def _ensure_active(self, kind, now=0):
        if kind in self.active:
            if self.fh[kind] is None:
                self.fh[kind] = open(self.active[kind]['path'], 'ab')
            return
        sid = self.next_seg_id[kind]
        self.next_seg_id[kind] += 1
        path = self._path(kind, sid)
        data = _header_bytes(kind, sid, now)
        atomic_write_bytes(path, data)
        self.active[kind] = {
            'id': sid,
            'path': path,
            'created_at': now,
            'count': 0,
            'min_seq': None,
            'max_seq': None,
            'size': len(data)
        }
        self.fh[kind] = open(path, 'ab')

    def append_event(self, kind, event, now=0, auto_rollover=True):
        if kind not in KINDS:
            raise StorageError('bad kind')
        self._ensure_active(kind, now)
        seq = self.next_seq[kind] + 1
        rec = dict(event)
        rec['seq'] = seq
        rec['kind'] = kind
        payload = canon(rec)
        frame = struct.pack('>II', len(payload), crc32(payload)) + payload
        self.fh[kind].write(frame)
        self.fh[kind].flush()
        self.next_seq[kind] = seq
        a = self.active[kind]
        a['count'] += 1
        a['size'] += len(frame)
        a['min_seq'] = seq if a['min_seq'] is None else min(a['min_seq'], seq)
        a['max_seq'] = seq if a['max_seq'] is None else max(a['max_seq'], seq)
        if auto_rollover:
            age = float(now) - float(a.get('created_at', now))
            if a['size'] >= self.segment_max_bytes or (a['count'] > 0 and age >= self.segment_max_age_sec):
                self.rollover(kind)
        return seq

    def inject_partial_frame(self, kind, event, now=0):
        self._ensure_active(kind, now)
        payload = canon(dict(event, kind=kind))
        frame = struct.pack('>II', len(payload), crc32(payload)) + payload[:min(11, len(payload))]
        self.fh[kind].write(frame)
        self.fh[kind].flush()

    def rollover(self, kind):
        a = self.active.get(kind)
        if not a:
            return False
        if self.fh[kind]:
            self.fh[kind].flush()
            self.fh[kind].close()
            self.fh[kind] = None
        if a.get('count', 0) <= 0:
            return False
        path = a['path']
        with open(path, 'rb') as f:
            data = f.read()
        tail = TRAILER + struct.pack('>I', crc32(data))
        with open(path, 'ab') as f:
            f.write(tail)
            f.flush()
            os.fsync(f.fileno())
        if self.rollover_hook:
            self.rollover_hook(kind)
        info = _read_segment(path, False)
        if not info or not info.get('sealed'):
            raise StorageError('rollover failed')
        ent = dict(info)
        ent['file'] = self._rel(kind, a['id'])
        self.sealed = [e for e in self.sealed if not (e.get('kind') == kind and int(e.get('id', -1)) == a['id'])]
        self.sealed.append(ent)
        self.generation += 1
        self._save_manifest()
        self.active.pop(kind, None)
        return True

    def trim_acked(self, ack):
        changed = False
        remove_paths = []
        keep = []
        for e in self.sealed:
            maxs = e.get('max_seq')
            kind = e.get('kind')
            if isinstance(maxs, int) and maxs <= int(ack.get(kind, 0)):
                changed = True
                remove_paths.append(os.path.join(self.data_dir, e['file']))
            else:
                keep.append(e)
        if changed:
            self.sealed = keep
            self.generation += 1
            self._save_manifest()
            for p in remove_paths:
                try:
                    os.unlink(p)
                except OSError:
                    pass
        for kind in KINDS:
            a = self.active.get(kind)
            if a and a.get('count', 0) > 0 and isinstance(a.get('max_seq'), int) and a['max_seq'] <= int(ack.get(kind, 0)):
                self.rollover(kind)
                keep = []
                removed = None
                for e in self.sealed:
                    if e.get('kind') == kind and int(e.get('max_seq', 0)) <= int(ack.get(kind, 0)):
                        removed = e
                    else:
                        keep.append(e)
                if removed:
                    self.sealed = keep
                    self.generation += 1
                    self._save_manifest()
                    try:
                        os.unlink(os.path.join(self.data_dir, removed['file']))
                    except OSError:
                        pass

    def iter_records(self, kind, after_seq=0):
        d = os.path.join(self.seg_dir, kind)
        names = [n for n in os.listdir(d) if n.endswith('.seg') and n[:-4].isdigit()]
        names.sort(key=lambda x: int(x[:-4]))
        for name in names:
            path = os.path.join(d, name)
            try:
                with open(path, 'rb') as f:
                    data = f.read()
                for rec in _iter_payloads(data):
                    if int(rec.get('seq', 0)) > int(after_seq):
                        yield rec
            except Exception:
                continue

    def event_exists(self, event_id):
        for kind in KINDS:
            for rec in self.iter_records(kind, 0):
                if rec.get('event_id') == event_id:
                    return True
        return False

    def all_event_ids(self):
        out = set()
        for kind in KINDS:
            for rec in self.iter_records(kind, 0):
                eid = rec.get('event_id')
                if eid is not None:
                    out.add(eid)
        return out

    def max_event_time(self):
        m = None
        for kind in KINDS:
            for rec in self.iter_records(kind, 0):
                et = rec.get('event_time')
                if isinstance(et, (int, float)):
                    m = et if m is None else max(m, et)
        return m

    def active_sizes(self):
        return {k: int(v.get('size', 0)) for k, v in self.active.items()}

    def close(self):
        for k in KINDS:
            if self.fh.get(k):
                try:
                    self.fh[k].flush()
                    self.fh[k].close()
                except Exception:
                    pass
                self.fh[k] = None


class AckStore:
    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, 'ack.json')
        self.bak = os.path.join(data_dir, 'ack.bak')
        self.data = self._load()

    def _load_one(self, p):
        body = load_wrapped(p)
        if not isinstance(body, dict):
            raise ValueError('bad ack')
        return {'alarm': int(body.get('alarm', 0)), 'routine': int(body.get('routine', 0)), 'updated_at': body.get('updated_at', 0)}

    def _load(self):
        for p in (self.path, self.bak):
            if os.path.exists(p):
                try:
                    return self._load_one(p)
                except Exception:
                    continue
        return {'alarm': 0, 'routine': 0, 'updated_at': 0}

    def get(self, kind):
        return int(self.data.get(kind, 0))

    def advance(self, kind, seq, t=0):
        seq = int(seq)
        if seq > self.get(kind):
            if os.path.exists(self.path):
                try:
                    with open(self.path, 'rb') as f:
                        old = f.read()
                    atomic_write_bytes(self.bak, old)
                except OSError:
                    pass
            self.data[kind] = seq
            self.data['updated_at'] = t
            save_wrapped(self.path, self.data)
            return True
        return False


class Outbox:
    def __init__(self, data_dir):
        self.dir = os.path.join(data_dir, 'outbox')
        os.makedirs(self.dir, exist_ok=True)

    def path(self, kind):
        return os.path.join(self.dir, kind + '.json')

    def save(self, kind, batch):
        save_wrapped(self.path(kind), batch)

    def load(self, kind):
        p = self.path(kind)
        if not os.path.exists(p):
            return None
        return load_wrapped(p)

    def clear(self, kind):
        p = self.path(kind)
        try:
            os.unlink(p)
        except OSError:
            pass
