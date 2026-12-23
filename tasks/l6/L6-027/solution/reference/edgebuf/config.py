import os
import json
from copy import deepcopy
from .util import canon, sha_obj, atomic_write_json, read_json, append_line
from .policy import DEFAULT_POLICY, validate_policy, merge_policy


class ConfigError(Exception):
    pass


class ConfigManager:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.dir = os.path.join(data_dir, 'config')
        self.current_path = os.path.join(self.dir, 'current.json')
        self.previous_path = os.path.join(self.dir, 'previous.json')
        self.history_dir = os.path.join(self.dir, 'history')
        self.rejections = os.path.join(self.dir, 'rejections.jsonl')
        os.makedirs(self.dir, exist_ok=True)
        os.makedirs(self.history_dir, exist_ok=True)

    def _wrap(self, policy, version, source='default'):
        return {
            'format': 2,
            'version': int(version),
            'sha256': sha_obj(policy),
            'policy': deepcopy(policy),
            'source': source
        }

    def _valid_wrapper(self, raw):
        if not isinstance(raw, dict):
            raise ConfigError('wrapper must be object')
        if 'policy' not in raw:
            raise ConfigError('missing policy')
        policy = raw['policy']
        validate_policy(policy)
        if raw.get('sha256') and sha_obj(policy) != raw['sha256']:
            raise ConfigError('checksum mismatch')
        return raw

    def _read_current_strict(self):
        raw = read_json(self.current_path)
        raw = self._valid_wrapper(raw)
        return raw

    def _read_previous_strict(self):
        if not os.path.exists(self.previous_path):
            return None
        raw = read_json(self.previous_path)
        return self._valid_wrapper(raw)

    def ensure_init(self):
        if os.path.exists(self.current_path):
            try:
                self._read_current_strict()
                return
            except Exception:
                try:
                    prev = self._read_previous_strict()
                    if prev:
                        atomic_write_json(self.current_path, prev)
                        return
                except Exception:
                    pass
        p = deepcopy(DEFAULT_POLICY)
        atomic_write_json(self.current_path, self._wrap(p, 1, 'default'))

    def current(self):
        self.ensure_init()
        try:
            return self._read_current_strict()
        except Exception:
            prev = self._read_previous_strict()
            if prev:
                return prev
            raise ConfigError('no valid current or previous policy')

    def policy(self):
        return deepcopy(self.current()['policy'])

    def _max_version(self):
        m = 0
        try:
            m = max(m, int(self.current().get('version', 0)))
        except Exception:
            pass
        if os.path.isdir(self.history_dir):
            for name in os.listdir(self.history_dir):
                if name.startswith('v') and name.endswith('.json'):
                    try:
                        m = max(m, int(name[1:-5]))
                    except Exception:
                        pass
        return m

    def _extract_patch(self, payload):
        if not isinstance(payload, dict):
            raise ConfigError('policy payload must be object')
        if 'policy' in payload:
            p = payload['policy']
            if payload.get('sha256') and sha_obj(p) != payload['sha256']:
                raise ConfigError('checksum mismatch')
            return p
        p = deepcopy(payload)
        p.pop('version', None)
        p.pop('checksum', None)
        p.pop('sha256', None)
        return p

    def apply(self, payload, source='cli'):
        try:
            patch = self._extract_patch(payload)
            cur = self.current()
            merged = merge_policy(cur['policy'], patch)
            validate_policy(merged)
            version = self._max_version() + 1
            neww = self._wrap(merged, version, source)
            old = deepcopy(cur)
            atomic_write_json(self.previous_path, old)
            atomic_write_json(self.current_path, neww)
            hist = os.path.join(self.history_dir, 'v' + str(version) + '.json')
            atomic_write_json(hist, neww)
            return neww
        except Exception as e:
            append_line(self.rejections, {'error': str(e), 'source': source})
            raise ConfigError(str(e))

    def rollback(self):
        prev = self._read_previous_strict()
        if not prev:
            raise ConfigError('no previous valid policy')
        old = self.current()
        atomic_write_json(self.previous_path, old)
        atomic_write_json(self.current_path, prev)
        return prev

    def show(self):
        cur = self.current()
        prev = None
        try:
            prev = self._read_previous_strict()
        except Exception:
            prev = None
        return {'current': cur, 'previous': prev}
