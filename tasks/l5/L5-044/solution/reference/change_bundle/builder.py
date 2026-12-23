from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class InputError(Exception):
    pass


@dataclass
class FileChange:
    path: str
    added: int
    removed: int
    patch_file: str
    patch_bytes: bytes
    patch_text: str


@dataclass
class CheckItem:
    name: str
    status: str


@dataclass
class RepoChange:
    repo: str
    base_commit: str
    target_commit: str
    files: list[FileChange]
    checks: list[CheckItem]


def _read_json(path: Path) -> Any:
    try:
        with path.open('r', encoding='utf-8') as handle:
            return json.load(handle)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise InputError(f'cannot read JSON {path}: {exc}') from exc


def _require_fields(obj: dict[str, Any], fields: tuple[str, ...], context: str) -> None:
    for field in fields:
        if field not in obj:
            raise InputError(f'{context} is missing field {field}')


def _validate_coordination(path: Path) -> tuple[dict[str, str], list[str], list[str]]:
    raw = _read_json(path)
    if not isinstance(raw, dict):
        raise InputError('coordination.json must be an object')

    _require_fields(raw, ('base_commits', 'required_checks'), 'coordination.json')

    base_raw = raw['base_commits']
    if not isinstance(base_raw, dict):
        raise InputError('coordination.json base_commits must be an object')
    base_commits: dict[str, str] = {}
    for key, value in base_raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise InputError('coordination.json base_commits must map strings to strings')
        base_commits[key] = value

    required_raw = raw['required_checks']
    if not isinstance(required_raw, list):
        raise InputError('coordination.json required_checks must be an array')
    required_checks: list[str] = []
    for item in required_raw:
        if not isinstance(item, str):
            raise InputError('coordination.json required_checks items must be strings')
        required_checks.append(item)

    if 'shared_paths' in raw:
        shared_raw = raw['shared_paths']
        if not isinstance(shared_raw, list):
            raise InputError('coordination.json shared_paths must be an array')
        shared_paths: list[str] = []
        for item in shared_raw:
            if not isinstance(item, str):
                raise InputError('coordination.json shared_paths items must be strings')
            shared_paths.append(item)
    else:
        shared_paths = []

    return base_commits, required_checks, shared_paths


def _load_patch(repo_dir: Path, patch_file: str) -> tuple[bytes, str]:
    rel = Path(patch_file)
    if rel.is_absolute():
        raise InputError(f'patch_file must be relative: {patch_file}')

    try:
        repo_root = repo_dir.resolve()
        candidate = (repo_dir / rel).resolve()
        common = os.path.commonpath([os.fspath(repo_root), os.fspath(candidate)])
    except (OSError, RuntimeError, ValueError) as exc:
        raise InputError(f'invalid patch path {patch_file}: {exc}') from exc

    if common != os.fspath(repo_root):
        raise InputError(f'patch_file escapes repository directory: {patch_file}')

    if not candidate.is_file():
        raise InputError(f'patch file does not exist: {patch_file}')

    try:
        raw = candidate.read_bytes()
    except (OSError, ValueError) as exc:
        raise InputError(f'cannot read patch file {patch_file}: {exc}') from exc

    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise InputError(f'patch file is not valid UTF-8: {patch_file}') from exc

    if not any(line.startswith('diff --git') for line in text.splitlines()):
        raise InputError(f'patch file has no diff --git line: {patch_file}')

    return raw, text


def _load_repo(repo_dir: Path) -> RepoChange:
    summary_path = repo_dir / 'summary.json'
    if not summary_path.is_file():
        raise InputError(f'missing summary.json for repository directory {repo_dir.name}')

    summary = _read_json(summary_path)
    context = f'summary for {repo_dir.name}'
    if not isinstance(summary, dict):
        raise InputError(f'{context} must be an object')

    required = ('repo', 'base_commit', 'target_commit', 'files', 'checks')
    _require_fields(summary, required, context)

    for field in ('repo', 'base_commit', 'target_commit'):
        if not isinstance(summary[field], str):
            raise InputError(f'{context} field {field} must be a string')

    repo = summary['repo']
    if repo != repo_dir.name:
        raise InputError(f'summary repo {repo} does not match directory {repo_dir.name}')

    files_raw = summary['files']
    if not isinstance(files_raw, list):
        raise InputError(f'{context} field files must be an array')

    files: list[FileChange] = []
    for index, item in enumerate(files_raw):
        item_context = f'{context} files[{index}]'
        if not isinstance(item, dict):
            raise InputError(f'{item_context} must be an object')
        _require_fields(item, ('path', 'added', 'removed', 'patch_file'), item_context)

        if not isinstance(item['path'], str):
            raise InputError(f'{item_context} path must be a string')
        if not isinstance(item['patch_file'], str):
            raise InputError(f'{item_context} patch_file must be a string')
        for count_field in ('added', 'removed'):
            value = item[count_field]
            if not isinstance(value, int) or isinstance(value, bool):
                raise InputError(f'{item_context} {count_field} must be an integer')

        patch_bytes, patch_text = _load_patch(repo_dir, item['patch_file'])
        files.append(
            FileChange(
                path=item['path'],
                added=item['added'],
                removed=item['removed'],
                patch_file=item['patch_file'],
                patch_bytes=patch_bytes,
                patch_text=patch_text,
            )
        )

    checks_raw = summary['checks']
    if not isinstance(checks_raw, list):
        raise InputError(f'{context} field checks must be an array')

    checks: list[CheckItem] = []
    for index, item in enumerate(checks_raw):
        item_context = f'{context} checks[{index}]'
        if not isinstance(item, dict):
            raise InputError(f'{item_context} must be an object')
        _require_fields(item, ('name', 'status'), item_context)
        if not isinstance(item['name'], str):
            raise InputError(f'{item_context} name must be a string')
        if item['status'] not in ('passed', 'failed'):
            raise InputError(f'{item_context} status must be passed or failed')
        checks.append(CheckItem(name=item['name'], status=item['status']))

    return RepoChange(
        repo=repo,
        base_commit=summary['base_commit'],
        target_commit=summary['target_commit'],
        files=files,
        checks=checks,
    )


def _load_repos(root: Path) -> list[RepoChange]:
    if not root.is_dir():
        raise InputError(f'input directory does not exist: {root}')

    try:
        entries = sorted(root.iterdir(), key=lambda path: path.name)
    except OSError as exc:
        raise InputError(f'cannot list input directory {root}: {exc}') from exc

    repos: list[RepoChange] = []
    for entry in entries:
        if not entry.is_dir():
            continue
        repos.append(_load_repo(entry))
    return repos


def _compute_totals(repos: list[RepoChange]) -> dict[str, int]:
    repo_count = len(repos)
    file_count = sum(len(repo.files) for repo in repos)
    added = sum(item.added for repo in repos for item in repo.files)
    removed = sum(item.removed for repo in repos for item in repo.files)
    return {
        'repo_count': repo_count,
        'file_count': file_count,
        'added': added,
        'removed': removed,
    }


def _build_issues(
    repos: list[RepoChange],
    base_commits: dict[str, str],
    required_checks: list[str],
    shared_paths: list[str],
) -> tuple[list[dict[str, str]], list[str]]:
    path_to_repos: dict[str, set[str]] = {}
    for repo in repos:
        for item in repo.files:
            path_to_repos.setdefault(item.path, set()).add(repo.repo)

    shared_set = set(shared_paths)
    shared_used: set[str] = set()
    issues: list[dict[str, str]] = []

    for path in sorted(path_to_repos):
        names = sorted(path_to_repos[path])
        if len(names) < 2:
            continue
        if path in shared_set:
            shared_used.add(path)
        else:
            joined = ', '.join(names)
            issues.append(
                {
                    'code': 'OVERLAP_CONFLICT',
                    'repo': ','.join(names),
                    'path': path,
                    'detail': f'modified by multiple repositories without shared_paths allowance: {joined}',
                }
            )

    required_names = sorted(set(required_checks))
    for repo in sorted(repos, key=lambda item: item.repo):
        expected_base = base_commits.get(repo.repo)
        if expected_base is None:
            issues.append(
                {
                    'code': 'STALE_BASE',
                    'repo': repo.repo,
                    'path': '',
                    'detail': 'coordination base_commit is missing for repository',
                }
            )
        elif repo.base_commit != expected_base:
            issues.append(
                {
                    'code': 'STALE_BASE',
                    'repo': repo.repo,
                    'path': '',
                    'detail': f'summary base_commit {repo.base_commit} differs from coordination {expected_base}',
                }
            )

        statuses_by_name: dict[str, list[str]] = {}
        for check in repo.checks:
            statuses_by_name.setdefault(check.name, []).append(check.status)

        for required_name in required_names:
            statuses = statuses_by_name.get(required_name)
            if not statuses:
                issues.append(
                    {
                        'code': 'MISSING_CHECK',
                        'repo': repo.repo,
                        'path': '',
                        'detail': f'required check is missing: {required_name}',
                    }
                )
            elif any(status != 'passed' for status in statuses):
                state_text = ','.join(sorted(set(statuses)))
                issues.append(
                    {
                        'code': 'FAILED_CHECK',
                        'repo': repo.repo,
                        'path': '',
                        'detail': f'required check did not pass: {required_name} ({state_text})',
                    }
                )

    issues.sort(key=lambda issue: (issue['code'], issue['repo'], issue['path'], issue['detail']))
    return issues, sorted(shared_used)


def _json_bytes(value: Any) -> bytes:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + '\n'
    return text.encode('utf-8')


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_success_artifacts(
    repos: list[RepoChange],
    totals: dict[str, int],
    report_obj: dict[str, Any],
) -> dict[str, bytes]:
    ordered_repos = sorted(repos, key=lambda item: item.repo)
    segments: list[str] = []
    repos_payload: list[dict[str, Any]] = []

    for repo in ordered_repos:
        ordered_files = sorted(repo.files, key=lambda item: item.path)
        files_payload: list[dict[str, Any]] = []

        for item in ordered_files:
            segments.append(item.patch_text.strip('\r\n'))
            files_payload.append(
                {
                    'path': item.path,
                    'added': item.added,
                    'removed': item.removed,
                    'patch_sha256': _sha256(item.patch_bytes),
                }
            )

        total_added = sum(item.added for item in ordered_files)
        total_removed = sum(item.removed for item in ordered_files)
        checks_payload = [
            {'name': check.name, 'status': check.status}
            for check in sorted(repo.checks, key=lambda item: (item.name, item.status))
        ]

        repos_payload.append(
            {
                'repo': repo.repo,
                'base_commit': repo.base_commit,
                'target_commit': repo.target_commit,
                'files': files_payload,
                'total_added': total_added,
                'total_removed': total_removed,
                'checks': checks_payload,
            }
        )

    if segments:
        diff_text = '\n\n'.join(segments) + '\n'
    else:
        diff_text = '\n'

    diff_bytes = diff_text.encode('utf-8')
    change_set_obj = {'repos': repos_payload, 'totals': totals}
    change_set_bytes = _json_bytes(change_set_obj)

    file_meta = [
        {
            'path': 'all-changes.diff',
            'sha256': _sha256(diff_bytes),
            'size': len(diff_bytes),
        },
        {
            'path': 'change-set.json',
            'sha256': _sha256(change_set_bytes),
            'size': len(change_set_bytes),
        },
    ]
    manifest_source = ''.join(
        f'{item["path"]}:{item["sha256"]}\n' for item in file_meta
    ).encode('utf-8')
    delivery_obj = {
        'files': file_meta,
        'bundle_sha256': _sha256(manifest_source),
    }

    return {
        'all-changes.diff': diff_bytes,
        'change-set.json': change_set_bytes,
        'DELIVERY.json': _json_bytes(delivery_obj),
        'acceptance-report.json': _json_bytes(report_obj),
    }


def _remove_path(path: Path) -> None:
    if not os.path.lexists(path):
        return
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _replace_target(stage: Path, target: Path) -> None:
    backup: Path | None = None
    if os.path.lexists(target):
        backup = Path(
            tempfile.mkdtemp(prefix=f'.{target.name}.backup-', dir=os.fspath(target.parent))
        )
        backup.rmdir()
        os.replace(target, backup)

    try:
        os.replace(stage, target)
    except BaseException:
        if backup is not None and os.path.lexists(backup) and not os.path.lexists(target):
            os.replace(backup, target)
        raise
    else:
        if backup is not None and os.path.lexists(backup):
            _remove_path(backup)


def _write_output(target: Path, artifacts: dict[str, bytes]) -> None:
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    stage = Path(
        tempfile.mkdtemp(prefix=f'.{target.name}.tmp-', dir=os.fspath(parent))
    )

    try:
        for name in sorted(artifacts):
            (stage / name).write_bytes(artifacts[name])
        _replace_target(stage, target)
    finally:
        if os.path.lexists(stage):
            _remove_path(stage)


def build_project(input_dir: str | os.PathLike[str], coordination_path: str | os.PathLike[str], out_dir: str | os.PathLike[str]) -> int:
    changes_root = Path(input_dir)
    coordination_file = Path(coordination_path)

    if not coordination_file.is_file():
        raise InputError(f'coordination file does not exist: {coordination_file}')

    base_commits, required_checks, shared_paths = _validate_coordination(coordination_file)
    repos = _load_repos(changes_root)

    totals = _compute_totals(repos)
    issues, shared_used = _build_issues(
        repos=repos,
        base_commits=base_commits,
        required_checks=required_checks,
        shared_paths=shared_paths,
    )

    accepted = len(issues) == 0
    report_obj: dict[str, Any] = {
        'accepted': accepted,
        'issues': issues,
        'shared_paths_used': shared_used,
        'totals': totals,
    }

    if accepted:
        artifacts = _make_success_artifacts(repos, totals, report_obj)
    else:
        artifacts = {'acceptance-report.json': _json_bytes(report_obj)}

    _write_output(Path(out_dir), artifacts)
    return 0 if accepted else 1
