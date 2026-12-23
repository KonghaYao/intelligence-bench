import re
from datetime import datetime, timezone

from .errors import ManifestError
from . import util

_SHA_RE = re.compile(r'^[0-9a-f]{64}$')


def _first(d, keys):
    for key in keys:
        if key in d and d[key] is not None:
            return d[key]
    return None


def _to_int(value, default=None):
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return default
    return default


def _to_created_ms(value):
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass
        try:
            text = value[:-1] + '+00:00' if value.endswith('Z') else value
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except Exception:
            return None
    return None


def normalize_manifest(raw, job_hint=None, snapshot_id_hint=None, preserve_extra=True):
    if not isinstance(raw, dict):
        raise ManifestError('manifest is not a JSON object')
    out = dict(raw) if preserve_extra else {}

    snapshot_id = _first(raw, ['snapshot_id', 'id', 'name']) or snapshot_id_hint
    job = _first(raw, ['job', 'job_name']) or job_hint
    created = _first(raw, ['created_at_ms', 'created_at', 'created', 'timestamp'])
    created_at_ms = _to_created_ms(created)
    status = _first(raw, ['status', 'state']) or 'verified'

    files_raw = _first(raw, ['files', 'entries', 'items'])
    if files_raw is None:
        raise ManifestError('manifest is missing files list')
    if isinstance(files_raw, dict):
        converted = []
        for path, value in files_raw.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault('path', path)
            else:
                item = {'path': path, 'type': 'file', 'sha256': value}
            converted.append(item)
        files_raw = converted
    if not isinstance(files_raw, list):
        raise ManifestError('files must be a list or object')

    files = []
    for entry in files_raw:
        if not isinstance(entry, dict):
            raise ManifestError('file entry is not an object')
        eo = dict(entry) if preserve_extra else {}
        path = _first(entry, ['path', 'relpath', 'relative_path', 'name'])
        type_raw = _first(entry, ['type', 'kind', 'entry_type'])
        if type_raw is None:
            type_raw = 'dir' if entry.get('is_dir') else 'file'
        type_text = str(type_raw).lower()
        if type_text in ('file', 'regular', 'regular_file', 'f'):
            entry_type = 'file'
        elif type_text in ('dir', 'directory', 'd'):
            entry_type = 'dir'
        else:
            entry_type = type_text

        sha = _first(entry, ['sha256', 'hash', 'digest'])
        if isinstance(sha, str):
            sha = sha.lower()
        if entry_type == 'dir':
            size = _to_int(entry.get('size'), 0)
            sha = None
        else:
            size = _to_int(entry.get('size'), None)

        eo['path'] = path
        eo['type'] = entry_type
        eo['size'] = size
        eo['sha256'] = sha
        files.append(eo)

    files.sort(key=lambda e: (str(e.get('path')), str(e.get('type'))))
    out['snapshot_id'] = snapshot_id
    out['job'] = job
    out['created_at_ms'] = created_at_ms
    out['status'] = status
    out['files'] = files
    schema_version = _to_int(raw.get('schema_version'), 1)
    out['schema_version'] = schema_version
    return out


def validate_structure(manifest):
    errors = []
    if not isinstance(manifest, dict):
        return ['manifest must be an object']
    sid = manifest.get('snapshot_id')
    if not isinstance(sid, str) or not sid:
        errors.append('missing snapshot_id')
    if not isinstance(manifest.get('job'), str) or not manifest.get('job'):
        errors.append('missing job')
    created = manifest.get('created_at_ms')
    if not isinstance(created, int) or isinstance(created, bool) or created < 0:
        errors.append('missing or invalid created_at_ms')
    files = manifest.get('files')
    if not isinstance(files, list):
        errors.append('files must be a list')
        return errors

    path_types = {}
    for index, entry in enumerate(files):
        prefix = 'files[%d]' % index
        if not isinstance(entry, dict):
            errors.append('%s is not an object' % prefix)
            continue
        path = entry.get('path')
        if not isinstance(path, str) or not util.is_safe_relpath(path):
            errors.append('%s has invalid relative path' % prefix)
            continue
        entry_type = entry.get('type')
        if entry_type not in ('file', 'dir'):
            errors.append('%s has invalid type' % prefix)
            continue
        if path in path_types:
            errors.append('duplicate path: %s' % path)
        else:
            path_types[path] = entry_type

        size = entry.get('size')
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            if entry_type == 'file':
                errors.append('%s has invalid size' % path)
        if entry_type == 'file':
            sha = entry.get('sha256')
            if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
                errors.append('%s has invalid sha256' % path)

    for path, entry_type in list(path_types.items()):
        parts = path.split('/')
        for i in range(1, len(parts)):
            parent = '/'.join(parts[:i])
            if path_types.get(parent) == 'file':
                errors.append('file path is a parent directory: %s' % parent)
                break
    return errors


def collect_file_hashes(manifest):
    refs = set()
    for entry in manifest.get('files', []):
        if isinstance(entry, dict) and entry.get('type') == 'file':
            sha = entry.get('sha256')
            if isinstance(sha, str):
                refs.add(sha.lower())
    return refs
