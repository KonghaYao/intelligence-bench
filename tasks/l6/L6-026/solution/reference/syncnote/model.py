import copy
import hashlib
import json
from .util import canonical_json, sha256_obj


def normalize_op(op):
    if not isinstance(op, dict):
        raise ValueError("operation must be an object")
    op = copy.deepcopy(op)
    required = ["op_id", "client_id", "path"]
    for key in required:
        if not isinstance(op.get(key), str) or not op.get(key):
            raise ValueError("missing or invalid %s" % key)
    if "doc_id" not in op or not isinstance(op.get("doc_id"), str):
        raise ValueError("missing doc_id")
    try:
        op["clock"] = int(op.get("clock", 0))
    except Exception:
        raise ValueError("invalid clock")
    if op["clock"] < 0:
        raise ValueError("negative clock")
    op["deleted"] = bool(op.get("deleted", False))
    vv = op.get("vv", {})
    if not isinstance(vv, dict):
        raise ValueError("invalid version vector")
    clean_vv = {}
    for k, v in vv.items():
        if not isinstance(k, str):
            raise ValueError("invalid vv key")
        clean_vv[k] = int(v)
    op["vv"] = clean_vv
    if not op["deleted"] and "value" not in op:
        op["value"] = None
    if op["deleted"]:
        op.setdefault("value", None)
    checksum = op_checksum(op)
    if op.get("checksum") and op["checksum"] != checksum:
        raise ValueError("operation checksum mismatch")
    op["checksum"] = checksum
    return op


def op_checksum(op):
    body = {k: v for k, v in op.items() if k != "checksum"}
    return sha256_obj(body)


def op_key(op):
    return (int(op.get("clock", 0)), str(op.get("client_id", "")), str(op.get("op_id", "")))


def winner_key(winner):
    return (int(winner.get("clock", 0)), str(winner.get("client_id", "")), str(winner.get("op_id", "")))


class DocumentState:
    def __init__(self, values=None, winners=None, vv=None, max_clock=0):
        self.values = copy.deepcopy(values or {})
        self.winners = copy.deepcopy(winners or {})
        self.vv = {str(k): int(v) for k, v in (vv or {}).items()}
        self.max_clock = int(max_clock or 0)

    @classmethod
    def from_snapshot(cls, snap):
        if not isinstance(snap, dict):
            return cls()
        if "values" in snap or "winners" in snap:
            return cls(snap.get("values", {}), snap.get("winners", {}), snap.get("vv", {}), snap.get("max_clock", 0))
        return cls()

    def to_snapshot(self):
        return {
            "values": copy.deepcopy(self.values),
            "winners": copy.deepcopy(self.winners),
            "vv": dict(self.vv),
            "max_clock": int(self.max_clock)
        }

    def apply_op(self, op):
        for k, v in (op.get("vv") or {}).items():
            iv = int(v)
            if iv > self.vv.get(k, 0):
                self.vv[k] = iv
        clk = int(op.get("clock", 0))
        if clk > self.max_clock:
            self.max_clock = clk
        path = op["path"]
        old = self.winners.get(path)
        nk = op_key(op)
        if old is not None and winner_key(old) >= nk:
            return False
        deleted = bool(op.get("deleted", False))
        self.winners[path] = {
            "clock": clk,
            "client_id": op.get("client_id", ""),
            "op_id": op.get("op_id", ""),
            "deleted": deleted
        }
        if deleted:
            self.values.pop(path, None)
        else:
            self.values[path] = copy.deepcopy(op.get("value"))
        return True

    def content_hash(self):
        return sha256_obj(self.values)


def _is_attachment_leaf(obj):
    return isinstance(obj, dict) and isinstance(obj.get("attachment"), str)


def flatten_document(obj, prefix=""):
    out = {}
    if isinstance(obj, dict) and not _is_attachment_leaf(obj):
        if not obj:
            if prefix:
                out[prefix] = {}
            return out
        for k in sorted(obj.keys(), key=lambda x: str(x)):
            key = str(k)
            nxt = (prefix + "/" + key) if prefix else key
            val = obj[k]
            if isinstance(val, dict) and not _is_attachment_leaf(val):
                out.update(flatten_document(val, nxt))
            else:
                out[nxt] = copy.deepcopy(val)
        return out
    if isinstance(obj, list):
        if prefix:
            out[prefix] = copy.deepcopy(obj)
        return out
    if prefix:
        out[prefix] = copy.deepcopy(obj)
    elif isinstance(obj, dict) and _is_attachment_leaf(obj):
        out["$"] = copy.deepcopy(obj)
    return out


def unflatten_document(flat):
    if not isinstance(flat, dict):
        return flat
    if "$" in flat and len(flat) == 1:
        return copy.deepcopy(flat["$"])
    root = {}
    for path in sorted(flat.keys()):
        val = copy.deepcopy(flat[path])
        if not path:
            continue
        parts = str(path).split("/")
        cur = root
        for part in parts[:-1]:
            if not isinstance(cur.get(part), dict):
                cur[part] = {}
            cur = cur[part]
        cur[parts[-1]] = val
    return root


def collect_attachment_hashes(obj, out=None):
    if out is None:
        out = set()
    if isinstance(obj, dict):
        att = obj.get("attachment")
        if isinstance(att, str):
            out.add(att)
        for v in obj.values():
            collect_attachment_hashes(v, out)
    elif isinstance(obj, list):
        for v in obj:
            collect_attachment_hashes(v, out)
    return out
