import json
import os

from .errors import SnapkeeperError


def _load_config(path):
    ext = os.path.splitext(path)[1].lower()
    if ext == '.toml':
        try:
            import tomllib
        except ImportError as exc:
            raise SnapkeeperError('TOML config requires Python 3.11+ tomllib: %s' % exc)
        with open(path, 'rb') as f:
            return tomllib.load(f)
    with open(path, 'r', encoding='utf-8') as f:
        text = f.read()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        try:
            import tomllib
        except ImportError:
            raise
        with open(path, 'rb') as f:
            return tomllib.load(f)


def _first(mapping, keys):
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _source_from(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return _first(value, ['source', 'source_dir', 'source_path', 'source_root', 'src', 'root', 'path'])
    return None


def _repo_from(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return _first(value, ['repo', 'repo_dir', 'repository', 'repo_path', 'path', 'dir'])
    return None


def _resolve_path(value, base):
    value = os.path.expanduser(str(value))
    if os.path.isabs(value):
        return os.path.normpath(value)
    return os.path.normpath(os.path.join(base, value))


def resolve_config(config_path, job):
    config_path = os.path.abspath(config_path)
    data = _load_config(config_path)
    if not isinstance(data, dict):
        raise SnapkeeperError('config root must be an object')
    base = os.path.dirname(config_path)

    jobs_value = data.get('jobs')
    job_cfg = None
    if isinstance(jobs_value, dict):
        job_cfg = jobs_value.get(job)
    elif isinstance(jobs_value, list):
        for item in jobs_value:
            if isinstance(item, dict) and item.get('name') == job:
                job_cfg = item
                break
    if job_cfg is None and job in data:
        candidate = data.get(job)
        if isinstance(candidate, (str, dict)):
            job_cfg = candidate

    source = _source_from(job_cfg)
    if source is None:
        sources = data.get('sources')
        if isinstance(sources, dict):
            source = _source_from(sources.get(job))
    if source is None:
        backup_cfg = data.get('backup')
        if isinstance(backup_cfg, dict):
            source = _source_from(backup_cfg.get(job))
    if source is None:
        source = _source_from(_first(data, ['source', 'source_dir', 'source_path', 'source_root', 'src', 'root']))

    repo = _repo_from(_first(data, ['repo', 'repo_dir', 'repository', 'repo_path']))
    if repo is None:
        storage = data.get('storage')
        if isinstance(storage, dict):
            repo = _repo_from(_first(storage, ['repo', 'repository', 'path', 'dir']))
    job_repo = _repo_from(job_cfg)
    if job_repo is not None:
        repo = job_repo

    if repo is None or source is None:
        raise SnapkeeperError('config must define repository and source for job %s' % job)

    return {
        'repo': _resolve_path(repo, base),
        'source': _resolve_path(source, base),
        'job': job,
    }
