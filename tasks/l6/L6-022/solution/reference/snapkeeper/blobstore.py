import hashlib
import os
import tempfile

from . import util


class BlobStore:
    def __init__(self, repo):
        self.repo = repo
        self.blobs = os.path.join(repo, 'blobs')
        self.tmp = os.path.join(repo, 'tmp')

    def path(self, sha):
        sha = sha.lower()
        return os.path.join(self.blobs, sha[:2], sha)

    def verify_blob(self, sha, expected_size=None):
        if not util.is_sha256(sha):
            return {'ok': False, 'kind': 'invalid_sha'}
        sha = sha.lower()
        path = self.path(sha)
        if not os.path.isfile(path):
            return {'ok': False, 'kind': 'missing', 'blob': 'blobs/%s/%s' % (sha[:2], sha)}
        try:
            actual_sha, actual_size = util.sha256_file(path)
        except OSError as exc:
            return {'ok': False, 'kind': 'unreadable', 'error': str(exc)}
        if actual_sha != sha:
            return {
                'ok': False,
                'kind': 'corrupt',
                'actual_sha256': actual_sha,
                'actual_size': actual_size,
                'blob': 'blobs/%s/%s' % (sha[:2], sha),
            }
        if expected_size is not None and actual_size != expected_size:
            return {
                'ok': False,
                'kind': 'size_mismatch',
                'actual_sha256': actual_sha,
                'actual_size': actual_size,
                'expected_size': expected_size,
                'blob': 'blobs/%s/%s' % (sha[:2], sha),
            }
        return {
            'ok': True,
            'actual_sha256': actual_sha,
            'actual_size': actual_size,
            'blob': 'blobs/%s/%s' % (sha[:2], sha),
        }

    def store_file(self, source_path):
        os.makedirs(self.tmp, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix='blob-', dir=self.tmp)
        try:
            h = hashlib.sha256()
            size = 0
            with os.fdopen(fd, 'wb') as out:
                with open(source_path, 'rb') as inp:
                    while True:
                        chunk = inp.read(1024 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        h.update(chunk)
                        size += len(chunk)
                out.flush()
                os.fsync(out.fileno())
            digest = h.hexdigest()
            check_digest, check_size = util.sha256_file(tmp_path)
            if check_digest != digest or check_size != size:
                raise OSError('temporary blob validation failed')
            target = self.path(digest)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.exists(target):
                if os.path.isfile(target):
                    target_digest, _ = util.sha256_file(target)
                    if target_digest == digest:
                        os.unlink(tmp_path)
                        return digest, size
                os.replace(tmp_path, target)
            else:
                os.replace(tmp_path, target)
            return digest, size
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass

    def iter_blobs(self):
        result = []
        if not os.path.isdir(self.blobs):
            return result
        for prefix in sorted(os.listdir(self.blobs)):
            directory = os.path.join(self.blobs, prefix)
            if not os.path.isdir(directory):
                continue
            for name in sorted(os.listdir(directory)):
                path = os.path.join(directory, name)
                if os.path.isfile(path):
                    result.append((path, name))
        return result
