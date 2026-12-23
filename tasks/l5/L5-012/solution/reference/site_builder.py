import argparse
import hashlib
import json
import os
import posixpath
import re
import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


STAGES = [
    {
        'name': 'discover',
        'parallel': False,
        'task_ids': ['discover-assets', 'discover-content', 'hash-sources'],
    },
    {
        'name': 'render',
        'parallel': True,
        'task_ids': ['render-pages'],
    },
    {
        'name': 'copy_assets',
        'parallel': True,
        'task_ids': ['copy-static-assets'],
    },
    {
        'name': 'verify',
        'parallel': False,
        'task_ids': ['link-integrity', 'output-presence'],
    },
    {
        'name': 'commit_manifest',
        'parallel': False,
        'task_ids': ['update-manifest', 'write-report'],
    },
]


LINK_RE = re.compile(r'\[([^\]]*)\]\(([^)]*)\)')
BLOCK_SEP_RE = re.compile(r'\n[ \t]*\n+')


@dataclass(frozen=True)
class SourceFile:
    key: str
    path: Path
    rel_in_root: PurePosixPath
    out_rel: PurePosixPath


def root_prefix(root: Path) -> PurePosixPath:
    try:
        rel = root.resolve().relative_to(Path.cwd().resolve())
        text = rel.as_posix()
        if text == '.':
            return PurePosixPath()
        return PurePosixPath(text)
    except ValueError:
        return PurePosixPath(root.name)


def sorted_regular_files(root: Path):
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        for name in filenames:
            path = Path(dirpath) / name
            if path.is_file():
                found.append(path)
    found.sort(key=lambda p: p.relative_to(root).as_posix())
    return found


def collect_content(root: Path):
    prefix = root_prefix(root)
    items = []
    for path in sorted_regular_files(root):
        if path.suffix != '.md':
            continue
        rel_path = path.relative_to(root)
        rel = PurePosixPath(rel_path.as_posix())
        key = (prefix / rel).as_posix()
        out_rel = PurePosixPath(rel.as_posix()).with_suffix('.html')
        items.append(SourceFile(key=key, path=path, rel_in_root=rel, out_rel=out_rel))
    items.sort(key=lambda item: item.key)
    return items


def collect_assets(root: Path):
    prefix = root_prefix(root)
    items = []
    for path in sorted_regular_files(root):
        rel_path = path.relative_to(root)
        rel = PurePosixPath(rel_path.as_posix())
        key = (prefix / rel).as_posix()
        out_rel = prefix / rel
        items.append(SourceFile(key=key, path=path, rel_in_root=rel, out_rel=out_rel))
    items.sort(key=lambda item: item.key)
    return items


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def load_manifest(path: Path):
    try:
        with path.open('r', encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}
    if isinstance(data, dict) and isinstance(data.get('files'), dict):
        data = data['files']
    if not isinstance(data, dict):
        return {}
    result = {}
    for key, value in data.items():
        if isinstance(key, str) and isinstance(value, str):
            result[key] = value
    return result


def output_path(out_dir: Path, rel: PurePosixPath) -> Path:
    return out_dir.joinpath(*rel.parts)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='.' + path.name + '.', suffix='.tmp', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
        os.replace(tmp_name, path)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode('utf-8'))


def atomic_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='.' + dst.name + '.', suffix='.tmp', dir=str(dst.parent))
    os.close(fd)
    try:
        shutil.copyfile(src, tmp_name)
        os.replace(tmp_name, dst)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass


def convert_inline(text: str) -> str:
    def replace(match):
        label = match.group(1)
        target = match.group(2)
        href = target[:-3] + '.html' if target.endswith('.md') else target
        return '<a href="' + href + '">' + label + '</a>'
    return LINK_RE.sub(replace, text)


def render_markdown(markdown: str, page_name: str) -> str:
    text = markdown.replace('\r\n', '\n').replace('\r', '\n').strip('\n')
    blocks = [] if not text else BLOCK_SEP_RE.split(text)
    body_parts = []
    for block in blocks:
        lines = block.split('\n')
        if lines and lines[0].startswith('# '):
            body_parts.append('<h1>' + convert_inline(lines[0][2:]) + '</h1>')
        else:
            body_parts.append('<p>' + convert_inline('\n'.join(lines)) + '</p>')
    body = '\n'.join(body_parts)
    return (
        '<!doctype html><html><head><meta charset="utf-8"><title>'
        + page_name
        + '</title></head><body>'
        + body
        + '</body></html>'
    )


def render_page(item: SourceFile, out_dir: Path) -> None:
    markdown = item.path.read_text(encoding='utf-8')
    html = render_markdown(markdown, item.rel_in_root.stem)
    atomic_write_bytes(output_path(out_dir, item.out_rel), html.encode('utf-8'))


def copy_asset(item: SourceFile, out_dir: Path) -> None:
    atomic_copy(item.path, output_path(out_dir, item.out_rel))


def run_parallel(stage_name: str, items, worker_count: int, func):
    if not items:
        return []
    errors = []
    max_workers = min(worker_count, len(items))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(func, item): item for item in items}
        for future in as_completed(futures):
            item = futures[future]
            try:
                future.result()
            except Exception as exc:
                errors.append(stage_name + ': ' + item.key + ': ' + type(exc).__name__ + ': ' + str(exc))
    return errors


def resolve_content_target(page_rel: PurePosixPath, target: str):
    if target.startswith('/'):
        combined = target.lstrip('/')
    else:
        parent = page_rel.parent.as_posix()
        combined = target if parent == '.' else parent + '/' + target
    normalized = posixpath.normpath(combined)
    if normalized in ('', '.', '..') or normalized.startswith('../') or normalized.startswith('/'):
        return None
    return normalized


def verify_build(content_items, asset_items, out_dir: Path):
    errors = []
    content_rel_set = {item.rel_in_root.as_posix() for item in content_items}
    for item in content_items:
        try:
            text = item.path.read_text(encoding='utf-8')
        except OSError as exc:
            errors.append('link-integrity: ' + item.key + ': read failed: ' + str(exc))
            continue
        for match in LINK_RE.finditer(text):
            target = match.group(2)
            if target.endswith('.md'):
                resolved = resolve_content_target(item.rel_in_root, target)
                if resolved is None or resolved not in content_rel_set:
                    errors.append('link-integrity: ' + item.key + ': missing target ' + target)
    for item in content_items:
        if not output_path(out_dir, item.out_rel).is_file():
            errors.append('output-presence: missing ' + item.out_rel.as_posix())
    for item in asset_items:
        if not output_path(out_dir, item.out_rel).is_file():
            errors.append('output-presence: missing ' + item.out_rel.as_posix())
    return errors


def plan_snapshot(include_commit: bool = True):
    limit = len(STAGES) if include_commit else len(STAGES) - 1
    result = []
    for stage in STAGES[:limit]:
        result.append({
            'name': stage['name'],
            'parallel': stage['parallel'],
            'task_ids': list(stage['task_ids']),
        })
    return result


def run_build(args):
    content_root = Path(args.content).resolve()
    assets_root = Path(args.assets).resolve()
    out_dir = Path(args.out)

    if not content_root.is_dir():
        raise FileNotFoundError('content directory does not exist: ' + str(content_root))
    if not assets_root.is_dir():
        raise FileNotFoundError('assets directory does not exist: ' + str(assets_root))

    content_items = collect_content(content_root)
    asset_items = collect_assets(assets_root)
    all_items = content_items + asset_items
    all_items.sort(key=lambda item: item.key)

    hashes = {}
    for item in all_items:
        hashes[item.key] = sha256_file(item.path)

    manifest_path = out_dir / 'manifest.json'
    previous = load_manifest(manifest_path)
    all_keys = sorted(hashes.keys())
    changed = [key for key in all_keys if previous.get(key) != hashes[key]]
    reused = [key for key in all_keys if previous.get(key) == hashes[key]]
    changed_set = set(changed)

    render_items = [item for item in content_items if item.key in changed_set]
    copy_items = [item for item in asset_items if item.key in changed_set]

    render_errors = run_parallel(
        'render',
        render_items,
        args.workers,
        lambda item: render_page(item, out_dir),
    )
    copy_errors = run_parallel(
        'copy_assets',
        copy_items,
        args.workers,
        lambda item: copy_asset(item, out_dir),
    )

    verify_errors = verify_build(content_items, asset_items, out_dir)
    errors = sorted(set(render_errors + copy_errors + verify_errors))
    verified = len(errors) == 0

    if verified:
        manifest_text = json.dumps(hashes, ensure_ascii=False, indent=2, sort_keys=True) + '\n'
        atomic_write_text(manifest_path, manifest_text)

    report = {
        'verified': verified,
        'changed': sorted(changed),
        'reused': sorted(reused),
        'stages': plan_snapshot(include_commit=verified),
        'errors': errors,
    }
    report_text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + '\n'
    atomic_write_text(out_dir / 'report.json', report_text)
    return 0 if verified else 1


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError('must be an integer')
    if number < 1:
        raise argparse.ArgumentTypeError('must be >= 1')
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(prog='site_builder.py')
    subparsers = parser.add_subparsers(dest='command', required=True)

    plan_parser = subparsers.add_parser('plan')
    plan_parser.add_argument('--content', required=True)
    plan_parser.add_argument('--assets', required=True)
    plan_parser.add_argument('--out', required=True)

    build_parser = subparsers.add_parser('build')
    build_parser.add_argument('--content', required=True)
    build_parser.add_argument('--assets', required=True)
    build_parser.add_argument('--out', required=True)
    build_parser.add_argument('--workers', type=positive_int, default=4)

    args = parser.parse_args(argv)
    try:
        if args.command == 'plan':
            print(json.dumps(plan_snapshot(True), ensure_ascii=False, indent=2))
            return 0
        return run_build(args)
    except Exception as exc:
        print('error: ' + str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
