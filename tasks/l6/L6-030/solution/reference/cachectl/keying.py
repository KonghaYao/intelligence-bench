import os
import sys
import json
import shlex
import hashlib
from .util import canonical, sha256_bytes, safe_rel, safe_join


def normalize_inputs(inputs):
    if inputs is None:
        return []
    if isinstance(inputs, dict):
        items = list(inputs.keys())
    elif isinstance(inputs, list):
        items = []
        for x in inputs:
            if isinstance(x, str):
                items.append(x)
            elif isinstance(x, dict):
                p = x.get('path') or x.get('name')
                if p:
                    items.append(p)
    else:
        items = [str(inputs)]
    result = []
    seen = set()
    for p in items:
        r = safe_rel(p)
        if r not in seen:
            seen.add(r)
            result.append(r)
    return sorted(result)


def collect_input_files(workspace, inputs):
    paths = []
    for rel in normalize_inputs(inputs):
        full = safe_join(workspace, rel)
        if not os.path.exists(full):
            raise FileNotFoundError('declared input missing: ' + rel)
        if os.path.isdir(full):
            for base, dirs, files in os.walk(full):
                dirs.sort()
                files.sort()
                for name in files:
                    fp = os.path.join(base, name)
                    rp = os.path.relpath(fp, workspace).replace(os.sep, '/')
                    paths.append(safe_rel(rp))
        else:
            paths.append(rel)
    return sorted(set(paths))


def input_digest(workspace, inputs):
    rows = []
    for rel in collect_input_files(workspace, inputs):
        full = safe_join(workspace, rel)
        h = hashlib.sha256()
        size = 0
        with open(full, 'rb') as f:
            while True:
                b = f.read(1024 * 1024)
                if not b:
                    break
                size += len(b)
                h.update(b)
        rows.append([rel, size, h.hexdigest()])
    return sha256_bytes(canonical(rows).encode('utf-8'))


def _norm_text(text, workspace):
    s = str(text)
    ws = os.path.realpath(workspace).rstrip(os.sep)
    if ws:
        s = s.replace(ws, '$WORKSPACE')
        ws2 = os.path.abspath(workspace).rstrip(os.sep)
        if ws2:
            s = s.replace(ws2, '$WORKSPACE')
    return s


def normalize_command(command, workspace):
    if isinstance(command, list):
        tokens = [str(x) for x in command]
    else:
        tokens = shlex.split(str(command))
    result = []
    for tok in tokens:
        if tok == sys.executable:
            tok = 'python'
        tok = _norm_text(tok, workspace)
        result.append(tok)
    return result


def compute_logical_key(command, workspace, inputs, toolchain, declared_env=None, input_digest_override=None):
    norm_cmd = normalize_command(command, workspace)
    if input_digest_override is None:
        idig = input_digest(workspace, inputs)
    else:
        idig = str(input_digest_override)
    env = {}
    for k, v in sorted((declared_env or {}).items()):
        env[str(k)] = _norm_text(v, workspace)
    payload = {
        'schema': 2,
        'command': norm_cmd,
        'input_digest': idig,
        'toolchain': str(toolchain or ''),
        'env': env
    }
    return sha256_bytes(canonical(payload).encode('utf-8')), idig


def v1_command_text(command):
    if isinstance(command, list):
        return shlex.join([str(x) for x in command])
    return str(command)


def v1_key_candidates(workspace, command):
    ws = os.path.realpath(workspace)
    cmd = v1_command_text(command)
    z = chr(0)
    values = [
        sha256_bytes((ws + z + cmd).encode('utf-8')),
        sha256_bytes((ws + cmd).encode('utf-8')),
        sha256_bytes((ws + chr(10) + cmd).encode('utf-8'))
    ]
    out = []
    for x in values:
        if x not in out:
            out.append(x)
    return out
