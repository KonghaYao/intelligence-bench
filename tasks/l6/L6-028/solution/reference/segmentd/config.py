import os
import copy
from .util import atomic_write_json, read_json
from .errors import SegmentDError

DEFAULT_CONFIG = {
    'format_version': 2,
    'small_segment_docs': 64,
    'small_segment_bytes': 8192,
    'small_segment_threshold': 8,
    'max_segments_before_merge': 32,
    'tombstone_ratio_threshold': 0.15,
    'segment_tombstone_ratio_threshold': 0.25,
    'latency_threshold_ms': 500.0,
    'max_segments_per_merge': 32,
    'max_merges_per_round': 8,
    'merge_budget_bytes': 8000000,
    'merge_cooldown_seconds': 2.0,
    'write_amplification_limit': 8.0,
    'write_amp_window_seconds': 300,
    'disk_limit_bytes': 104857600,
    'disk_pressure_ratio': 0.80,
    'disk_emergency_ratio': 0.92,
    'disk_recover_ratio': 0.70,
    'reader_lease_ttl_seconds': 15.0,
    'metrics_window': 1000,
    'max_field_length': 64,
    'max_doc_id_length': 256,
    'max_commit_docs': 10000,
}

def schema_v2():
    return {
        'version': 2,
        'fields': {
            'category': {
                'type': 'string',
                'filterable': True,
                'default': 'uncategorized',
                'max_length': 64,
            }
        },
    }

def config_path(store):
    return os.path.join(store, 'config.json')

def ensure_config(store, overrides=None):
    os.makedirs(store, exist_ok=True)
    path = config_path(store)
    data = read_json(path, {}) or {}
    if not isinstance(data, dict):
        data = {}
    merged = dict(DEFAULT_CONFIG)
    merged.update(data)
    if overrides:
        merged.update(overrides)
    changed = (not os.path.exists(path)) or (not isinstance(read_json(path, None), dict)) or (merged != data)
    if changed:
        atomic_write_json(path, merged)
    return merged

def load_config(store):
    return ensure_config(store)

def update_config(store, updates):
    return ensure_config(store, overrides=updates)

def validate_schema(schema):
    if not isinstance(schema, dict) or not isinstance(schema.get('fields'), dict):
        raise SegmentDError('INVALID_SCHEMA', 'schema must contain a fields object')
    return True

def _check_value(name, value, fdef, default_max_len=64):
    typ = fdef.get('type', 'string')
    if typ == 'string':
        if not isinstance(value, str):
            raise SegmentDError('SCHEMA_TYPE_ERROR', 'field ' + name + ' must be a string', details={'field': name})
        ml = fdef.get('max_length', default_max_len)
        if len(value) > int(ml):
            raise SegmentDError('SCHEMA_LIMIT_EXCEEDED', 'field ' + name + ' exceeds max_length', details={'field': name, 'length': len(value), 'max_length': int(ml)})
    elif typ == 'integer':
        if isinstance(value, bool) or not isinstance(value, int):
            raise SegmentDError('SCHEMA_TYPE_ERROR', 'field ' + name + ' must be an integer', details={'field': name})
    elif typ == 'boolean':
        if not isinstance(value, bool):
            raise SegmentDError('SCHEMA_TYPE_ERROR', 'field ' + name + ' must be a boolean', details={'field': name})
    else:
        raise SegmentDError('INVALID_SCHEMA', 'unsupported field type ' + str(typ))

def validate_fields(fields, schema, cfg=None):
    if fields is None:
        fields = {}
    if not isinstance(fields, dict):
        raise SegmentDError('INVALID_FIELD', 'fields must be an object')
    defs = schema.get('fields', {})
    default_max = (cfg or {}).get('max_field_length', 64)
    for name, value in fields.items():
        if name not in defs:
            raise SegmentDError('INVALID_FIELD', 'unknown field: ' + str(name), details={'field': name})
        _check_value(name, value, defs[name], default_max)
    return True

def extract_fields(op, schema):
    raw = op.get('fields')
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise SegmentDError('INVALID_FIELD', 'fields must be an object')
    fields = dict(raw)
    for name in schema.get('fields', {}).keys():
        if name in op and name not in fields:
            fields[name] = op[name]
    return fields

def effective_fields(stored_fields, schema):
    result = {}
    if isinstance(stored_fields, dict):
        result.update(stored_fields)
    for name, fdef in schema.get('fields', {}).items():
        if name not in result and 'default' in fdef:
            result[name] = fdef['default']
    return result
