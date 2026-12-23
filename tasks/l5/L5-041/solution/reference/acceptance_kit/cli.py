'''Offline acceptance verification for component deliverables.'''

from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class InvalidInput(Exception):
    '''Raised when input manifests or workspace layout are invalid.'''


_VERSION_PART = r'(?:0|[1-9][0-9]*)'
_VERSION_RE = re.compile(rf'^{_VERSION_PART}[.]{_VERSION_PART}[.]{_VERSION_PART}$')
_CONSTRAINT_RE = re.compile(
    rf'^(>=|<|=)[ ]*({_VERSION_PART}[.]{_VERSION_PART}[.]{_VERSION_PART})$'
)
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_DEPENDENCY_VALUE_KEYS = (
    'constraint',
    'version',
    'version_constraint',
    'constraints',
    'range',
    'version_range',
    'spec',
)


@dataclass(frozen=True)
class ArtifactSpec:
    path: str
    required: bool
    sha256: str


@dataclass(frozen=True)
class ConstraintSpec:
    op: str
    version: tuple[int, int, int]


@dataclass(frozen=True)
class DependencySpec:
    component: str
    constraints: tuple[ConstraintSpec, ...]
    text: str


@dataclass(frozen=True)
class ComponentManifest:
    component: str
    version_text: str
    version: tuple[int, int, int]
    artifacts: tuple[ArtifactSpec, ...]
    tests_passed: int
    tests_failed: int
    test_log: str
    depends_on: tuple[DependencySpec, ...]
    source_dir: Path


@dataclass(frozen=True)
class VerifiedArtifact:
    path: str
    source: Path
    sha256: str
    size: int


def _is_nonnegative_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def _parse_version(value: Any, label: str) -> tuple[int, int, int]:
    if type(value) is not str or _VERSION_RE.fullmatch(value) is None:
        raise InvalidInput(f'{label} must be a semantic version x.y.z')
    parts = value.split('.')
    return (int(parts[0]), int(parts[1]), int(parts[2]))


def _normalize_relative_path(value: Any, label: str) -> str:
    if type(value) is not str or value == '':
        raise InvalidInput(f'{label} must be a non-empty relative path string')
    if chr(0) in value or chr(92) in value:
        raise InvalidInput(f'{label} contains an unsupported character')
    if value.startswith('/'):
        raise InvalidInput(f'{label} must not start with /')
    if value.endswith('/'):
        raise InvalidInput(f'{label} must identify a file')
    parts = value.split('/')
    if any(part == '..' for part in parts):
        raise InvalidInput(f'{label} must not contain ..')
    normalized = posixpath.normpath(value)
    if (
        normalized in ('', '.', '..')
        or normalized.startswith('../')
        or normalized.startswith('/')
    ):
        raise InvalidInput(f'{label} escapes the component directory')
    return normalized


def _parse_constraints(value: Any, label: str) -> tuple[tuple[ConstraintSpec, ...], str]:
    if type(value) is not str or value.strip() == '':
        raise InvalidInput(f'{label} must be a non-empty constraint string')
    constraints: list[ConstraintSpec] = []
    canonical: list[str] = []
    for raw_part in value.split(','):
        part = raw_part.strip()
        if part == '':
            raise InvalidInput(f'{label} contains an empty constraint')
        match = _CONSTRAINT_RE.fullmatch(part)
        if match is None:
            raise InvalidInput(f'{label} contains an invalid constraint: {part}')
        operator = match.group(1)
        version_text = match.group(2)
        version = _parse_version(version_text, label)
        constraints.append(ConstraintSpec(operator, version))
        canonical.append(operator + version_text)
    return tuple(constraints), ','.join(canonical)


def _load_json_file(path: Path) -> Any:
    try:
        text = path.read_text(encoding='utf-8')
    except (OSError, UnicodeError) as exc:
        raise InvalidInput(f'cannot read {path}: {exc}') from exc

    def no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate JSON object key')
            result[key] = value
        return result

    def reject_constant(token: str) -> Any:
        raise ValueError(f'unsupported JSON constant: {token}')

    try:
        return json.loads(
            text,
            object_pairs_hook=no_duplicate_keys,
            parse_constant=reject_constant,
        )
    except (json.JSONDecodeError, ValueError) as exc:
        raise InvalidInput(f'invalid JSON in {path}: {exc}') from exc


def _parse_manifest(data: Any, directory_name: str, source_dir: Path) -> ComponentManifest:
    if type(data) is not dict:
        raise InvalidInput('manifest root must be a JSON object')

    for required_key in ('component', 'version', 'artifacts', 'tests'):
        if required_key not in data:
            raise InvalidInput(f'manifest is missing field: {required_key}')

    component = data['component']
    if type(component) is not str or component == '':
        raise InvalidInput('component must be a non-empty string')
    if component != directory_name:
        raise InvalidInput(
            f'component {component!r} does not match directory name {directory_name!r}'
        )

    version_value = data['version']
    version = _parse_version(version_value, 'version')
    version_text = version_value

    artifacts_value = data['artifacts']
    if type(artifacts_value) is not list or len(artifacts_value) == 0:
        raise InvalidInput('artifacts must be a non-empty array')

    artifacts: list[ArtifactSpec] = []
    for index, item in enumerate(artifacts_value):
        label = f'artifacts[{index}]'
        if type(item) is not dict:
            raise InvalidInput(f'{label} must be an object')
        for required_key in ('path', 'required', 'sha256'):
            if required_key not in item:
                raise InvalidInput(f'{label} is missing field: {required_key}')
        artifact_path = _normalize_relative_path(item['path'], f'{label}.path')
        required = item['required']
        if type(required) is not bool:
            raise InvalidInput(f'{label}.required must be a boolean')
        sha256 = item['sha256']
        if type(sha256) is not str or _SHA256_RE.fullmatch(sha256) is None:
            raise InvalidInput(f'{label}.sha256 must be lowercase 64-digit hexadecimal')
        artifacts.append(ArtifactSpec(artifact_path, required, sha256))

    tests_value = data['tests']
    if type(tests_value) is not dict:
        raise InvalidInput('tests must be an object')
    for required_key in ('passed', 'failed', 'log'):
        if required_key not in tests_value:
            raise InvalidInput(f'tests is missing field: {required_key}')
    passed = tests_value['passed']
    failed = tests_value['failed']
    if not _is_nonnegative_int(passed):
        raise InvalidInput('tests.passed must be a non-negative integer')
    if not _is_nonnegative_int(failed):
        raise InvalidInput('tests.failed must be a non-negative integer')
    test_log = _normalize_relative_path(tests_value['log'], 'tests.log')

    if 'depends_on' in data:
        dependencies_value = data['depends_on']
        if type(dependencies_value) is not list:
            raise InvalidInput('depends_on must be an array when present')
    else:
        dependencies_value = []

    dependencies: list[DependencySpec] = []
    for index, item in enumerate(dependencies_value):
        label = f'depends_on[{index}]'
        if type(item) is not dict:
            raise InvalidInput(f'{label} must be an object')
        if 'component' not in item:
            raise InvalidInput(f'{label} is missing field: component')
        dependency_component = item['component']
        if type(dependency_component) is not str or dependency_component == '':
            raise InvalidInput(f'{label}.component must be a non-empty string')
        present_values = [
            item[key] for key in _DEPENDENCY_VALUE_KEYS if key in item
        ]
        if len(present_values) == 0:
            raise InvalidInput(f'{label} is missing a version constraint')
        first_value = present_values[0]
        if any(other != first_value for other in present_values[1:]):
            raise InvalidInput(f'{label} contains conflicting version constraints')
        constraints, constraint_text = _parse_constraints(
            first_value, f'{label} version constraint'
        )
        dependencies.append(
            DependencySpec(dependency_component, constraints, constraint_text)
        )

    return ComponentManifest(
        component=component,
        version_text=version_text,
        version=version,
        artifacts=tuple(artifacts),
        tests_passed=passed,
        tests_failed=failed,
        test_log=test_log,
        depends_on=tuple(dependencies),
        source_dir=source_dir,
    )


def _collect_regular_files(root: Path) -> list[str]:
    files: list[str] = []
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as iterator:
                entries = list(iterator)
        except OSError as exc:
            raise InvalidInput(f'cannot scan directory {current}: {exc}') from exc
        entries.sort(key=lambda entry: entry.name)
        for entry in entries:
            entry_path = Path(entry.path)
            if entry.is_symlink():
                raise InvalidInput(f'symbolic link is not allowed: {entry_path}')
            if entry.is_dir(follow_symlinks=False):
                stack.append(entry_path)
            elif entry.is_file(follow_symlinks=False):
                files.append(entry_path.relative_to(root).as_posix())
            else:
                raise InvalidInput(f'unsupported filesystem entry: {entry_path}')
    return files


def load_manifests(deliverables: Path) -> list[ComponentManifest]:
    if not deliverables.exists() or not deliverables.is_dir():
        raise InvalidInput(f'deliverables directory does not exist: {deliverables}')
    try:
        with os.scandir(deliverables) as iterator:
            entries = list(iterator)
    except OSError as exc:
        raise InvalidInput(f'cannot scan deliverables directory: {exc}') from exc

    component_dirs: list[tuple[str, Path]] = []
    for entry in entries:
        if entry.is_symlink():
            raise InvalidInput(f'symbolic link is not allowed: {entry.path}')
        if not entry.is_dir(follow_symlinks=False):
            raise InvalidInput(f'unexpected non-directory entry: {entry.path}')
        component_dirs.append((entry.name, Path(entry.path)))

    if len(component_dirs) == 0:
        raise InvalidInput('deliverables directory contains no component directories')

    component_dirs.sort(key=lambda pair: pair[0])
    manifests: list[ComponentManifest] = []
    seen_components: set[str] = set()

    for directory_name, component_dir in component_dirs:
        manifest_path = component_dir / 'manifest.json'
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise InvalidInput(f'manifest.json is missing or invalid: {manifest_path}')
        manifest_data = _load_json_file(manifest_path)
        manifest = _parse_manifest(manifest_data, directory_name, component_dir)

        if manifest.component in seen_components:
            raise InvalidInput(f'duplicate component: {manifest.component}')
        seen_components.add(manifest.component)

        actual_files = _collect_regular_files(component_dir)
        allowed_files = {'manifest.json', manifest.test_log}
        allowed_files.update(artifact.path for artifact in manifest.artifacts)
        extras = sorted(set(actual_files) - allowed_files)
        if extras:
            raise InvalidInput(
                f'undeclared file(s) in component {manifest.component}: '
                + ', '.join(extras)
            )

        manifests.append(manifest)

    manifests.sort(key=lambda item: item.component)
    return manifests


def _sha256_and_size(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open('rb') as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _constraints_satisfied(
    version: tuple[int, int, int], constraints: tuple[ConstraintSpec, ...]
) -> bool:
    for constraint in constraints:
        if constraint.op == '>=':
            if version < constraint.version:
                return False
        elif constraint.op == '<':
            if not version < constraint.version:
                return False
        elif constraint.op == '=':
            if version != constraint.version:
                return False
        else:
            return False
    return True


def evaluate_manifests(
    manifests: list[ComponentManifest],
) -> tuple[list[dict[str, Any]], list[dict[str, str]], dict[str, tuple[VerifiedArtifact, ...]]]:
    by_name = {manifest.component: manifest for manifest in manifests}
    component_reports: list[dict[str, Any]] = []
    all_issues: list[dict[str, str]] = []
    verified_by_component: dict[str, tuple[VerifiedArtifact, ...]] = {}

    for manifest in sorted(manifests, key=lambda item: item.component):
        component_issues: list[dict[str, str]] = []

        def add_issue(code: str, detail: str) -> None:
            component_issues.append(
                {
                    'code': code,
                    'component': manifest.component,
                    'detail': detail,
                }
            )

        artifact_count = 0
        total_bytes = 0
        verified_artifacts: list[VerifiedArtifact] = []

        for artifact in manifest.artifacts:
            artifact_path = manifest.source_dir.joinpath(*artifact.path.split('/'))
            if not artifact_path.is_file():
                if artifact.required:
                    add_issue(
                        'MISSING_ARTIFACT',
                        f'artifact {artifact.path} is missing',
                    )
                continue

            try:
                actual_sha256, actual_size = _sha256_and_size(artifact_path)
            except OSError:
                add_issue(
                    'HASH_MISMATCH',
                    f'artifact {artifact.path} could not be read',
                )
                continue

            if actual_sha256 != artifact.sha256:
                add_issue(
                    'HASH_MISMATCH',
                    f'artifact {artifact.path}: expected {artifact.sha256}, got {actual_sha256}',
                )
                continue

            artifact_count += 1
            total_bytes += actual_size
            verified_artifacts.append(
                VerifiedArtifact(
                    path=artifact.path,
                    source=artifact_path,
                    sha256=actual_sha256,
                    size=actual_size,
                )
            )

        if manifest.tests_failed != 0:
            add_issue(
                'TEST_FAILED',
                f'tests reported {manifest.tests_failed} failure(s)',
            )

        log_path = manifest.source_dir.joinpath(*manifest.test_log.split('/'))
        if not log_path.is_file():
            add_issue(
                'MISSING_TEST_LOG',
                f'test log {manifest.test_log} is missing',
            )
        else:
            try:
                log_data = log_path.read_bytes()
            except OSError:
                add_issue(
                    'MISSING_TEST_LOG',
                    f'test log {manifest.test_log} could not be read',
                )
            else:
                if b'RESULT: PASS' not in log_data.splitlines():
                    add_issue(
                        'INVALID_TEST_LOG',
                        f'test log {manifest.test_log} does not contain a RESULT: PASS line',
                    )

        for dependency in manifest.depends_on:
            target = by_name.get(dependency.component)
            if target is None:
                add_issue(
                    'MISSING_DEPENDENCY',
                    f'dependency {dependency.component} is missing',
                )
                continue
            if not _constraints_satisfied(target.version, dependency.constraints):
                add_issue(
                    'VERSION_UNSATISFIED',
                    f'dependency {dependency.component} version {target.version_text} '
                    f'does not satisfy {dependency.text}',
                )

        status = 'accepted' if len(component_issues) == 0 else 'rejected'
        component_reports.append(
            {
                'component': manifest.component,
                'version': manifest.version_text,
                'artifact_count': artifact_count,
                'total_bytes': total_bytes,
                'status': status,
            }
        )
        all_issues.extend(component_issues)
        verified_by_component[manifest.component] = tuple(verified_artifacts)

    all_issues.sort(
        key=lambda issue: (issue['code'], issue['component'], issue['detail'])
    )
    return component_reports, all_issues, verified_by_component


def _build_acceptance_report(
    component_reports: list[dict[str, Any]], issues: list[dict[str, str]]
) -> dict[str, Any]:
    artifact_count = sum(report['artifact_count'] for report in component_reports)
    total_bytes = sum(report['total_bytes'] for report in component_reports)
    accepted_count = sum(
        1 for report in component_reports if report['status'] == 'accepted'
    )
    return {
        'accepted': len(issues) == 0,
        'components': component_reports,
        'issues': issues,
        'summary': {
            'component_count': len(component_reports),
            'artifact_count': artifact_count,
            'total_bytes': total_bytes,
            'issue_count': len(issues),
            'accepted_count': accepted_count,
        },
    }


def _json_bytes(value: Any) -> bytes:
    text = json.dumps(value, ensure_ascii=False, indent=2) + chr(10)
    return text.encode('utf-8')


def _assert_safe_output_path(out: Path, deliverables: Path) -> None:
    out_real = out.resolve(strict=False)
    deliverables_real = deliverables.resolve(strict=False)
    if deliverables_real == out_real or deliverables_real.is_relative_to(out_real):
        raise InvalidInput('--out must not be the deliverables directory or its parent')


def _ensure_output_directory(out: Path) -> None:
    if out.is_symlink():
        raise OSError('output path must not be a symbolic link')
    if out.exists():
        if not out.is_dir():
            raise OSError('output path is not a directory')
        return
    out.mkdir(parents=True, exist_ok=True)


def _write_failure_output(out: Path, report_bytes: bytes) -> None:
    _ensure_output_directory(out)
    delivery_manifest_path = out / 'DELIVERY_MANIFEST.json'
    if delivery_manifest_path.is_symlink() or delivery_manifest_path.is_file():
        delivery_manifest_path.unlink()
    elif delivery_manifest_path.exists():
        shutil.rmtree(delivery_manifest_path)
    report_path = out / 'acceptance-report.json'
    if report_path.is_symlink() or (report_path.exists() and not report_path.is_file()):
        if report_path.is_symlink() or report_path.is_file():
            report_path.unlink()
        else:
            shutil.rmtree(report_path)
    report_path.write_bytes(report_bytes)


def _reset_output_directory(out: Path) -> None:
    if out.is_symlink():
        raise OSError('output path must not be a symbolic link')
    if out.exists():
        if not out.is_dir():
            raise OSError('output path is not a directory')
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)


def _write_success_output(
    out: Path,
    manifests: list[ComponentManifest],
    verified_by_component: dict[str, tuple[VerifiedArtifact, ...]],
    report_bytes: bytes,
) -> None:
    _reset_output_directory(out)

    copy_items: list[tuple[str, VerifiedArtifact]] = []
    for manifest in sorted(manifests, key=lambda item: item.component):
        for artifact in verified_by_component.get(manifest.component, ()):
            relative_path = manifest.component + '/' + artifact.path
            copy_items.append((relative_path, artifact))
    copy_items.sort(key=lambda pair: pair[0])

    file_entries: dict[str, tuple[str, int]] = {}
    for relative_path, artifact in copy_items:
        if relative_path in file_entries:
            continue
        destination = out.joinpath(*relative_path.split('/'))
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(artifact.source, destination)
        copied_sha256, copied_size = _sha256_and_size(destination)
        file_entries[relative_path] = (copied_sha256, copied_size)

    report_sha256 = hashlib.sha256(report_bytes).hexdigest()
    file_entries['acceptance-report.json'] = (report_sha256, len(report_bytes))

    files: list[dict[str, Any]] = []
    for relative_path in sorted(file_entries):
        sha256_value, size_value = file_entries[relative_path]
        files.append(
            {
                'path': relative_path,
                'sha256': sha256_value,
                'size': size_value,
            }
        )

    bundle_lines: list[str] = []
    for entry in files:
        bundle_lines.append(entry['path'] + ':' + entry['sha256'])
    bundle_payload = chr(10).join(bundle_lines).encode('utf-8')
    bundle_sha256 = hashlib.sha256(bundle_payload).hexdigest()

    delivery_total_bytes = sum(entry['size'] for entry in files)
    delivery_manifest = {
        'files': files,
        'bundle_sha256': bundle_sha256,
        'summary': {
            'component_count': len(manifests),
            'file_count': len(files),
            'total_bytes': delivery_total_bytes,
        },
    }
    delivery_bytes = _json_bytes(delivery_manifest)

    (out / 'acceptance-report.json').write_bytes(report_bytes)
    (out / 'DELIVERY_MANIFEST.json').write_bytes(delivery_bytes)


def run_verify(deliverables: Path, out: Path) -> int:
    _assert_safe_output_path(out, deliverables)
    manifests = load_manifests(deliverables)
    component_reports, issues, verified_by_component = evaluate_manifests(manifests)
    report = _build_acceptance_report(component_reports, issues)
    report_bytes = _json_bytes(report)

    if issues:
        _write_failure_output(out, report_bytes)
        return 1

    _write_success_output(out, manifests, verified_by_component, report_bytes)
    return 0


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise InvalidInput(message)


def main(argv: list[str] | None = None) -> int:
    parser = _ArgumentParser(prog='acceptance_kit')
    subparsers = parser.add_subparsers(dest='command', required=True)
    verify_parser = subparsers.add_parser('verify')
    verify_parser.add_argument('--deliverables', required=True)
    verify_parser.add_argument('--out', required=True)

    try:
        args = parser.parse_args(argv)
        if args.command != 'verify':
            raise InvalidInput('unsupported command')
        return run_verify(Path(args.deliverables), Path(args.out))
    except InvalidInput as exc:
        print('INVALID_INPUT: ' + str(exc), file=sys.stderr)
        return 2
    except OSError as exc:
        print('ERROR: ' + str(exc), file=sys.stderr)
        return 2
