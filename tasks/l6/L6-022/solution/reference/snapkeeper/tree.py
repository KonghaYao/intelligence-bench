import hashlib
import os

from . import util
from .errors import BackupError


def scan_tree(root, store=None, write_blobs=False, on_file_stored=None):
    if not os.path.isdir(root):
        raise BackupError('source is not a directory: %s' % root)
    entries = []

    def walk(abs_dir, rel_dir):
        with os.scandir(abs_dir) as it:
            items = sorted(list(it), key=lambda e: e.name)
        if not items:
            if rel_dir:
                entries.append({'path': rel_dir, 'type': 'dir', 'size': 0, 'sha256': None})
            return
        for item in items:
            rel = item.name if not rel_dir else rel_dir + '/' + item.name
            if item.is_symlink():
                raise BackupError('symbolic links are not supported: %s' % rel)
            if item.is_dir(follow_symlinks=False):
                walk(item.path, rel)
            elif item.is_file(follow_symlinks=False):
                if write_blobs:
                    if store is None:
                        raise BackupError('blob store is required')
                    sha, size = store.store_file(item.path)
                else:
                    sha, size = util.sha256_file(item.path)
                entries.append({'path': rel, 'type': 'file', 'size': size, 'sha256': sha})
                if on_file_stored is not None:
                    on_file_stored(rel)
            else:
                raise BackupError('unsupported file type: %s' % rel)

    walk(root, '')
    entries.sort(key=lambda e: (e['path'], e['type']))
    return entries


def fingerprint_entries(entries):
    h = hashlib.sha256()
    for entry in sorted(entries, key=lambda e: (e['path'], e['type'])):
        line = '%s\x00%s\x00%s\x00%s\n' % (
            entry.get('path', ''),
            entry.get('type', ''),
            entry.get('size', ''),
            entry.get('sha256') or '',
        )
        h.update(line.encode('utf-8'))
    return h.hexdigest()


def expected_empty_dirs(entries):
    all_paths = set()
    dirs = set()
    for entry in entries:
        path = entry.get('path')
        if not path:
            continue
        all_paths.add(path)
        if entry.get('type') == 'dir':
            dirs.add(path)
    empty = set()
    for directory in dirs:
        prefix = directory + '/'
        if not any(path != directory and path.startswith(prefix) for path in all_paths):
            empty.add(directory)
    return empty
