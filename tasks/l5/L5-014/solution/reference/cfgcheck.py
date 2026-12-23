#!/usr/bin/env python3
import argparse
import json
import os
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ALLOWED_ENV = {'dev', 'staging', 'prod'}

PLAN = {
    'stages': [
        {'name': 'schema', 'parallel': True, 'depends_on': []},
        {'name': 'crossref', 'parallel': False, 'depends_on': ['schema']},
        {'name': 'policy', 'parallel': False, 'depends_on': ['crossref']},
        {'name': 'report', 'parallel': False, 'depends_on': ['policy']},
    ]
}


class InputError(Exception):
    pass


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def load_rules(path):
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InputError('rules 文件不可读或不是合法 JSON') from exc

    if not isinstance(data, dict):
        raise InputError('rules 顶层必须是 JSON 对象')

    ports = data.get('ports')
    replicas = data.get('replicas')
    if not isinstance(ports, dict) or not isinstance(replicas, dict):
        raise InputError('rules 缺少 ports 或 replicas 对象')

    pmin = ports.get('min')
    pmax = ports.get('max')
    rmin = replicas.get('min')
    rmax = replicas.get('max')
    prod_min_replicas = data.get('prod_min_replicas')
    prod_debug_forbidden = data.get('prod_debug_forbidden')

    if not _is_int(pmin) or not _is_int(pmax):
        raise InputError('rules.ports.min/max 必须为整数')
    if not _is_int(rmin) or not _is_int(rmax):
        raise InputError('rules.replicas.min/max 必须为整数')
    if not _is_int(prod_min_replicas):
        raise InputError('rules.prod_min_replicas 必须为整数')
    if not isinstance(prod_debug_forbidden, bool):
        raise InputError('rules.prod_debug_forbidden 必须为布尔值')
    if pmin > pmax or rmin > rmax or prod_min_replicas < 0:
        raise InputError('rules 范围非法')

    return {
        'ports': {'min': pmin, 'max': pmax},
        'replicas': {'min': rmin, 'max': rmax},
        'prod_min_replicas': prod_min_replicas,
        'prod_debug_forbidden': prod_debug_forbidden,
    }


def make_error(stage, file_name, field, message):
    return {
        'stage': stage,
        'file': file_name,
        'field': field,
        'message': message,
    }


def validate_config_file(path, rules):
    file_id = path.name
    errors = []

    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
    except json.JSONDecodeError as exc:
        message = 'JSON 解析失败（第 %d 行，第 %d 列）' % (exc.lineno, exc.colno)
        errors.append(make_error('schema', file_id, '$', message))
        return file_id, None, errors
    except (OSError, UnicodeDecodeError):
        errors.append(make_error('schema', file_id, '$', '配置文件不可读或编码非法'))
        return file_id, None, errors

    if not isinstance(data, dict):
        errors.append(make_error('schema', file_id, '$', '配置顶层必须是 JSON 对象'))
        return file_id, None, errors

    cfg = {}
    ports_rule = rules['ports']
    replicas_rule = rules['replicas']

    if 'service' not in data:
        errors.append(make_error('schema', file_id, 'service', '缺少必填字段'))
    elif not isinstance(data['service'], str):
        errors.append(make_error('schema', file_id, 'service', 'service 必须为字符串'))
    else:
        cfg['service'] = data['service']

    if 'port' not in data:
        errors.append(make_error('schema', file_id, 'port', '缺少必填字段'))
    elif not _is_int(data['port']):
        errors.append(make_error('schema', file_id, 'port', 'port 必须为整数'))
    else:
        port = data['port']
        cfg['port'] = port
        if port < ports_rule['min'] or port > ports_rule['max']:
            errors.append(make_error('schema', file_id, 'port', 'port 超出规则允许范围'))

    if 'replicas' not in data:
        errors.append(make_error('schema', file_id, 'replicas', '缺少必填字段'))
    elif not _is_int(data['replicas']):
        errors.append(make_error('schema', file_id, 'replicas', 'replicas 必须为整数'))
    else:
        replicas = data['replicas']
        cfg['replicas'] = replicas
        if replicas < replicas_rule['min'] or replicas > replicas_rule['max']:
            errors.append(make_error('schema', file_id, 'replicas', 'replicas 超出规则允许范围'))

    if 'env' not in data:
        errors.append(make_error('schema', file_id, 'env', '缺少必填字段'))
    elif not isinstance(data['env'], str) or data['env'] not in ALLOWED_ENV:
        errors.append(make_error('schema', file_id, 'env', 'env 必须为 dev、staging 或 prod 之一'))
    else:
        cfg['env'] = data['env']

    if 'depends_on' not in data:
        errors.append(make_error('schema', file_id, 'depends_on', '缺少必填字段'))
    elif not isinstance(data['depends_on'], list):
        errors.append(make_error('schema', file_id, 'depends_on', 'depends_on 必须为数组'))
    else:
        valid_deps = []
        for idx, item in enumerate(data['depends_on']):
            if not isinstance(item, str):
                message = 'depends_on[%d] 必须为字符串' % idx
                errors.append(make_error('schema', file_id, 'depends_on', message))
            else:
                valid_deps.append(item)
        cfg['depends_on'] = valid_deps

    if 'debug' in data:
        if not isinstance(data['debug'], bool):
            errors.append(make_error('schema', file_id, 'debug', 'debug 必须为布尔值'))
            cfg['debug'] = False
        else:
            cfg['debug'] = data['debug']
    else:
        cfg['debug'] = False

    return file_id, cfg, errors


def discover_config_files(config_dir):
    root = Path(config_dir)
    if not root.is_dir():
        raise InputError('configs 目录不可读')

    try:
        files = [
            path
            for path in root.iterdir()
            if path.is_file() and path.name.endswith('.json')
        ]
    except OSError as exc:
        raise InputError('configs 目录不可读') from exc

    files.sort(key=lambda path: path.name)
    return files


def run_schema(paths, rules):
    if paths:
        workers = min(32, len(paths))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            results = list(
                executor.map(lambda path: validate_config_file(path, rules), paths)
            )
    else:
        results = []

    seen_services = {}
    all_errors = []
    configs = []

    for file_id, cfg, errors in results:
        if cfg is not None and isinstance(cfg.get('service'), str):
            service = cfg['service']
            if service in seen_services:
                message = 'service 重复: ' + service
                errors.append(make_error('schema', file_id, 'service', message))
            else:
                seen_services[service] = file_id

        all_errors.extend(errors)
        if cfg is not None:
            configs.append((file_id, cfg))

    return all_errors, configs


def run_crossref(configs):
    service_set = {cfg['service'] for _, cfg in configs}
    port_counts = Counter(cfg['port'] for _, cfg in configs)
    errors = []

    for file_id, cfg in sorted(configs, key=lambda item: item[0]):
        service = cfg['service']
        dependencies = sorted(set(cfg.get('depends_on', [])))

        for dependency in dependencies:
            if dependency == service:
                message = '服务不能依赖自身: ' + dependency
                errors.append(make_error('crossref', file_id, 'depends_on', message))
            elif dependency not in service_set:
                message = '依赖的服务不存在: ' + dependency
                errors.append(make_error('crossref', file_id, 'depends_on', message))

        port = cfg['port']
        if port_counts[port] > 1:
            message = '端口 %d 在配置文件中不唯一' % port
            errors.append(make_error('crossref', file_id, 'port', message))

    return errors


def run_policy(configs, rules):
    errors = []

    for file_id, cfg in sorted(configs, key=lambda item: item[0]):
        if cfg['env'] != 'prod':
            continue

        if cfg['replicas'] < rules['prod_min_replicas']:
            message = 'prod 环境 replicas 不得小于 %d' % rules['prod_min_replicas']
            errors.append(make_error('policy', file_id, 'replicas', message))

        if rules['prod_debug_forbidden'] and cfg['debug'] is True:
            errors.append(make_error('policy', file_id, 'debug', 'prod 环境禁止启用 debug'))

    return errors


def sort_errors(errors):
    return sorted(
        errors,
        key=lambda error: (
            error['stage'],
            error['file'],
            error['field'],
            error['message'],
        ),
    )


def atomic_write_json(path, obj):
    target = os.path.abspath(path)
    directory = os.path.dirname(target) or '.'
    text = json.dumps(obj, ensure_ascii=False, indent=2) + chr(10)

    fd = None
    tmp_path = None

    try:
        fd, tmp_path = tempfile.mkstemp(
            prefix='.cfgcheck-', suffix='.tmp', dir=directory
        )
        file_obj = os.fdopen(fd, 'w', encoding='utf-8')
        fd = None
        with file_obj:
            file_obj.write(text)
            file_obj.flush()
            os.fsync(file_obj.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        raise InputError('报告文件不可写') from exc
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def run_check(configs_dir, rules_path, report_path):
    rules = load_rules(rules_path)
    paths = discover_config_files(configs_dir)

    schema_errors, configs = run_schema(paths, rules)
    crossref_errors = []
    policy_errors = []

    if schema_errors:
        schema_status = 'failed'
        crossref_status = 'skipped'
        policy_status = 'skipped'
    else:
        schema_status = 'passed'
        crossref_errors = run_crossref(configs)
        if crossref_errors:
            crossref_status = 'failed'
            policy_status = 'skipped'
        else:
            crossref_status = 'passed'
            policy_errors = run_policy(configs, rules)
            policy_status = 'failed' if policy_errors else 'passed'

    stages = [
        {
            'name': 'schema',
            'status': schema_status,
            'errors': sort_errors(schema_errors),
        },
        {
            'name': 'crossref',
            'status': crossref_status,
            'errors': sort_errors(crossref_errors),
        },
        {
            'name': 'policy',
            'status': policy_status,
            'errors': sort_errors(policy_errors),
        },
        {
            'name': 'report',
            'status': 'passed',
            'errors': [],
        },
    ]

    total_errors = sum(len(stage['errors']) for stage in stages)
    ok = all(stage['status'] == 'passed' for stage in stages)

    payload = {
        'ok': ok,
        'stages': stages,
        'summary': {
            'errors': total_errors,
            'files': len(paths),
        },
    }

    atomic_write_json(report_path, payload)
    return 0 if ok else 1


def build_parser():
    parser = argparse.ArgumentParser(prog='cfgcheck.py')
    subparsers = parser.add_subparsers(dest='command', required=True)

    plan_parser = subparsers.add_parser('plan')
    plan_parser.add_argument('--configs', required=True)
    plan_parser.add_argument('--rules', required=True)

    check_parser = subparsers.add_parser('check')
    check_parser.add_argument('--configs', required=True)
    check_parser.add_argument('--rules', required=True)
    check_parser.add_argument('--report', required=True)

    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)

    try:
        if args.command == 'plan':
            load_rules(args.rules)
            print(json.dumps(PLAN, ensure_ascii=False))
            return 0

        return run_check(args.configs, args.rules, args.report)
    except InputError as exc:
        sys.stderr.write('cfgcheck: ' + str(exc) + chr(10))
        return 2


if __name__ == '__main__':
    sys.exit(main())
