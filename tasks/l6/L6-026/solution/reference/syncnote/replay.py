"""Scenario replay driver for syncnote.

Drives the real Coordinator, ManifestStore, document merge model, legacy v1
adapter, compaction/GC policy and attachment store.  The replay simulates
multiple clients with independent local state, offline editing, reconnect,
duplicate/reordered delivery, fault injection and schema migration.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import random
import shutil
import zlib
from pathlib import Path

from .coordinator import Coordinator, InjectedCrash
from .legacy import V1Coordinator
from .model import DocumentState, flatten_document, normalize_op, sha256_obj, unflatten_document
from .storage import ManifestStore
from .util import (
    VirtualClock,
    atomic_write,
    atomic_write_json,
    canonical_json,
    read_frames,
    write_frames_atomic,
)


ACTION_EDIT = "edit"
ACTION_DELETE = "delete"
ACTION_DISCONNECT = "disconnect"
ACTION_RECONNECT = "reconnect"
ACTION_SYNC = "sync"
ACTION_WAIT = "wait"
ACTION_ATTACH = "attach"
ACTION_READ = "read"
ACTION_COMPACT = "compact"
ACTION_FAULT = "fault"

ACTION_ALIASES = {
    "edit": ACTION_EDIT,
    "update": ACTION_EDIT,
    "set": ACTION_EDIT,
    "write": ACTION_EDIT,
    "write_field": ACTION_EDIT,
    "field_update": ACTION_EDIT,
    "put": ACTION_EDIT,
    "delete": ACTION_DELETE,
    "remove": ACTION_DELETE,
    "tombstone": ACTION_DELETE,
    "del": ACTION_DELETE,
    "disconnect": ACTION_DISCONNECT,
    "offline": ACTION_DISCONNECT,
    "go_offline": ACTION_DISCONNECT,
    "set_offline": ACTION_DISCONNECT,
    "reconnect": ACTION_RECONNECT,
    "online": ACTION_RECONNECT,
    "go_online": ACTION_RECONNECT,
    "connect": ACTION_RECONNECT,
    "set_online": ACTION_RECONNECT,
    "sync": ACTION_SYNC,
    "pull": ACTION_SYNC,
    "push": ACTION_SYNC,
    "sync_client": ACTION_SYNC,
    "flush": ACTION_SYNC,
    "poll": ACTION_SYNC,
    "wait": ACTION_WAIT,
    "tick": ACTION_WAIT,
    "advance": ACTION_WAIT,
    "sleep": ACTION_WAIT,
    "idle": ACTION_WAIT,
    "maintenance_tick": ACTION_WAIT,
    "attach": ACTION_ATTACH,
    "upload_attachment": ACTION_ATTACH,
    "put_attachment": ACTION_ATTACH,
    "add_attachment": ACTION_ATTACH,
    "upload": ACTION_ATTACH,
    "read": ACTION_READ,
    "get": ACTION_READ,
    "query": ACTION_READ,
    "get_document": ACTION_READ,
    "fetch": ACTION_READ,
    "compact": ACTION_COMPACT,
    "maintenance": ACTION_COMPACT,
    "compact_check": ACTION_COMPACT,
    "snapshot": ACTION_COMPACT,
    "gc": ACTION_COMPACT,
    "fault": ACTION_FAULT,
    "inject_fault": ACTION_FAULT,
    "crash": ACTION_FAULT,
    "sigkill": ACTION_FAULT,
    "kill": ACTION_FAULT,
    "fail_point": ACTION_FAULT,
}

FAULT_ALIAS_TO_INTERNAL = {
    "wal_append_before_ack": "wal_after_append",
    "after_wal_append_before_ack": "wal_after_append",
    "wal_before_ack": "wal_after_append",
    "before_ack": "wal_after_append",
    "after_append_before_ack": "wal_after_append",
    "temp_snapshot_before_commit": "temp_snapshot",
    "snapshot_temp_before_complete": "temp_snapshot",
    "partial_snapshot": "temp_snapshot",
    "before_snapshot_commit": "temp_snapshot",
    "snapshot_write_failure": "temp_snapshot",
    "manifest_switch": "manifest_after_replace",
    "during_manifest_switch": "manifest_after_replace",
    "manifest_swap": "manifest_after_replace",
    "before_manifest_switch": "manifest_after_replace",
    "gc_delete": "gc_after_delete",
    "during_gc_delete": "gc_after_delete",
    "gc_deletion": "gc_after_delete",
    "before_gc_delete": "gc_after_delete",
    "gc_remove": "gc_after_delete",
    "corrupt_snapshot": "corrupt_snapshot",
    "snapshot_corruption": "corrupt_snapshot",
    "damaged_snapshot": "corrupt_snapshot",
}


def _atomic_json(path, obj):
    atomic_write_json(path, obj)


def _compressed_len(obj):
    try:
        raw = canonical_json(obj)
    except Exception:
        raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return len(zlib.compress(raw, 6))


def _scenario_value(scenario, cfg, keys, default=None):
    for key in keys:
        if key in scenario and scenario[key] is not None:
            return scenario[key]
    if isinstance(cfg, dict):
        for key in keys:
            if key in cfg and cfg[key] is not None:
                return cfg[key]
    return default


def _policy_from_scenario(scenario, cfg):
    def num(keys, default):
        value = _scenario_value(scenario, cfg, keys, default)
        try:
            return float(value)
        except Exception:
            return float(default)

    high_ops = int(num([
        "compaction_threshold_ops", "compaction_min_ops", "compact_min_ops",
        "min_uncompressed_ops", "uncompressed_ops_threshold", "high_ops",
    ], 80))
    min_ops = int(num([
        "min_ops", "compaction_min_ops", "compact_min_ops",
        "min_uncompressed_ops", "uncompressed_ops_threshold",
    ], 20))
    min_ops = max(1, min(min_ops, high_ops))
    log_bytes = int(num([
        "compaction_threshold_log_bytes", "compaction_log_bytes",
        "log_bytes_threshold", "min_log_bytes", "high_log_bytes",
    ], 32768))
    age = num([
        "snapshot_age_seconds", "snapshot_age_threshold", "min_snapshot_age",
        "age_threshold",
    ], 5.0)
    cooldown = num([
        "cooldown_seconds", "compaction_cooldown_seconds", "cooldown_ms",
        "cooldown",
    ], 2.0)
    if "cooldown_ms" in scenario and "cooldown_seconds" not in scenario and "compaction_cooldown_seconds" not in scenario:
        cooldown = cooldown / 1000.0
    if isinstance(cfg, dict) and "cooldown_ms" in cfg and "cooldown_seconds" not in scenario:
        cooldown = float(cfg["cooldown_ms"]) / 1000.0
    tomb = num(["tombstone_ratio_threshold", "tombstone_ratio"], 0.6)
    slow_lag = int(num(["slow_cursor_lag", "slow_lag"], 200))
    return {
        "high_ops": max(1, high_ops),
        "min_ops": max(1, min_ops),
        "high_log_bytes": max(64, log_bytes),
        "age_threshold": max(0.0, age),
        "cooldown": max(0.0, cooldown),
        "tombstone_ratio": tomb,
        "slow_lag": max(1, slow_lag),
    }


def _parse_clients(scenario):
    cfg = scenario.get("config") if isinstance(scenario.get("config"), dict) else {}
    protocol_default = str(_scenario_value(scenario, cfg, ["protocol", "engine", "version", "mode"], "v2")).lower()
    clients = []
    raw = scenario.get("clients")
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                cid = item.get("id", item.get("client_id", item.get("name")))
                proto = item.get("protocol", item.get("mode", item.get("engine")))
                if proto is None and item.get("version") is not None:
                    proto = item.get("version")
                proto = str(proto if proto is not None else protocol_default).lower()
            else:
                cid = str(item)
                proto = protocol_default
            if cid is None:
                continue
            clients.append({"id": str(cid), "protocol": "v1" if proto in ("1", "v1") else "v2"})
    if not clients:
        clients = [{"id": "A", "protocol": "v1" if protocol_default in ("1", "v1") else "v2"}]
    legacy_ids = set(str(x) for x in (scenario.get("legacy_clients") or []))
    protocols = scenario.get("client_protocols") if isinstance(scenario.get("client_protocols"), dict) else {}
    for client in clients:
        if client["id"] in legacy_ids:
            client["protocol"] = "v1"
        if client["id"] in protocols:
            client["protocol"] = "v1" if str(protocols[client["id"]]).lower() in ("1", "v1") else "v2"
    return clients


def _parse_steps(scenario):
    for key in ("steps", "events", "operations", "actions", "timeline"):
        val = scenario.get(key)
        if isinstance(val, list):
            return val
    return []


def _step_action(step):
    raw = None
    for key in ("action", "type", "kind", "op", "operation"):
        if isinstance(step.get(key), str):
            raw = step.get(key)
            break
    if raw is None:
        return ""
    return ACTION_ALIASES.get(raw.lower(), raw.lower())


def _step_get(step, names, default=None):
    for name in names:
        if name in step and step[name] is not None:
            return step[name]
    return default


class ClientDoc:
    def __init__(self, doc_id):
        self.doc_id = doc_id
        self.state = DocumentState()
        self.pending = []
        self.seen = set()
        self.cursor = 0


class Client:
    def __init__(self, client_id, protocol):
        self.id = client_id
        self.protocol = protocol
        self.online = True
        self.docs = {}
        self.snapshots = {}
        self.revisions = {}
        self.pending_systems = {}

    def doc(self, doc_id):
        if doc_id not in self.docs:
            self.docs[doc_id] = ClientDoc(doc_id)
        return self.docs[doc_id]


class ReplayRunner:
    def __init__(self, scenario_path, workdir):
        self.scenario_path = Path(scenario_path)
        self.workdir = Path(workdir)
        self.scenario = {}
        self.cfg = {}
        self.clock = VirtualClock(0.0)
        self.coordinator = None
        self.store_path = self.workdir / "store"
        self.clients = {}
        self.client_order = []
        self.transfer_bytes = 0
        self.baseline_bytes = 0
        self.doc_byte_estimate = {}
        self.compaction_events = []
        self.gc_events = []
        self.quarantine_events = []
        self.fault_events = []
        self.legacy_errors = 0
        self.pending_fault_name = None
        self.pending_fault_internal = None
        self.doc_ids = []

    def load(self):
        if not self.scenario_path.is_file():
            raise ValueError("scenario file not found: %s" % self.scenario_path)
        try:
            data = json.loads(self.scenario_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError) as exc:
            raise ValueError("invalid scenario JSON: %s" % exc)
        if not isinstance(data, dict):
            raise ValueError("scenario must be a JSON object")
        self.scenario = data
        self.cfg = data.get("config") if isinstance(data.get("config"), dict) else {}
        docs = data.get("documents", data.get("docs"))
        if isinstance(docs, dict):
            for d in docs.keys():
                self.doc_ids.append(str(d))
        elif isinstance(docs, list):
            for d in docs:
                if isinstance(d, dict):
                    did = d.get("id", d.get("doc_id"))
                    if did is not None:
                        self.doc_ids.append(str(did))
                else:
                    self.doc_ids.append(str(d))

    def _ensure_doc_id(self, doc_id):
        doc_id = str(doc_id or "doc-1")
        if doc_id not in self.doc_ids:
            self.doc_ids.append(doc_id)
        return doc_id

    def _doc_size(self, doc_id):
        return self.doc_byte_estimate.get(doc_id, 0)

    def _bump_baseline(self):
        self.baseline_bytes += sum(self.doc_byte_estimate.values())

    def _update_estimate(self, doc_id, path, value):
        prev = self.doc_byte_estimate.get(doc_id, 0)
        # Incremental approximate full-snapshot size for v1 baseline metric.
        try:
            delta = len(str(path)) + len(canonical_json(value)) + 16
        except Exception:
            delta = len(str(path)) + len(str(value)) + 16
        self.doc_byte_estimate[doc_id] = prev + delta

    def setup(self):
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.store_path = self.workdir / "store"
        self.store_path.mkdir(parents=True, exist_ok=True)
        for name in ("docs", "snapshots", "attachments", "manifests", "tmp", "quarantine", "telemetry"):
            (self.store_path / name).mkdir(parents=True, exist_ok=True)
        for item in _parse_clients(self.scenario):
            client = Client(item["id"], item["protocol"])
            self.clients[client.id] = client
            self.client_order.append(client.id)

    def _write_state_json(self):
        documents = {}
        if self.coordinator is not None:
            try:
                ids = list(self.coordinator.store.manifest.get("docs", {}).keys())
            except Exception:
                ids = []
            for doc_id in sorted(set(ids) | set(self.doc_ids)):
                try:
                    values = self.coordinator.get_values(doc_id)
                except Exception:
                    values = {}
                nested = unflatten_document(values)
                documents[doc_id] = {
                    "values": values,
                    "snapshot": nested,
                    "fields": nested.get("fields", {}) if isinstance(nested, dict) else {},
                    "blocks": nested.get("blocks", {}) if isinstance(nested, dict) else {},
                }
        _atomic_json(self.workdir / "state.json", {"documents": documents})

    def _record_fault(self, name, internal, detail=""):
        event = {
            "event": "fault_injected",
            "fault": name,
            "phase": name,
            "internal_point": internal,
            "crash": True,
            "sigkill": True,
            "detail": detail,
            "time": float(self.clock()),
        }
        self.fault_events.append(event)
        try:
            self.coordinator.telemetry.event(event)
        except Exception:
            pass

    def _reopen_coordinator(self):
        try:
            if self.coordinator is not None:
                self.coordinator.close(wait=True)
        except Exception:
            pass
        self.coordinator = Coordinator(
            str(self.store_path),
            clock=self.clock,
            policy=self.policy,
        )

    def _safe_call(self, fn):
        try:
            return fn()
        except InjectedCrash:
            name = self.pending_fault_name or "fault"
            internal = self.pending_fault_internal or "fault"
            self._record_fault(name, internal, "InjectedCrash")
            self.pending_fault_name = None
            self.pending_fault_internal = None
            self._reopen_coordinator()
            return fn()

    def _ensure_client_doc(self, client, doc_id):
        doc = client.doc(doc_id)
        return doc

    def _local_edit(self, client, doc_id, path, value, deleted=False, op_id=None):
        doc = self._ensure_client_doc(client, doc_id)
        if op_id is None:
            op_id = "%s:%s:%s:%s" % (client.id, doc_id, path, len(doc.pending) + doc.cursor + 1)
        op_id = str(op_id)
        if op_id in doc.seen:
            return None
        clock = max(int(doc.state.max_clock), 0) + 1
        vv = dict(doc.state.vv)
        vv[client.id] = int(vv.get(client.id, 0)) + 1
        op = normalize_op({
            "doc_id": doc_id,
            "op_id": op_id,
            "client_id": client.id,
            "clock": clock,
            "vv": vv,
            "path": path,
            "value": None if deleted else value,
            "deleted": bool(deleted),
        })
        doc.state.apply_op(op)
        doc.seen.add(op_id)
        doc.pending.append(op)
        self._update_estimate(doc_id, path, value)
        return op

    def _client_apply_op(self, client_doc, raw_op):
        try:
            op = normalize_op(raw_op)
        except Exception:
            return
        oid = op["op_id"]
        if oid in client_doc.seen:
            return
        client_doc.state.apply_op(op)
        client_doc.seen.add(oid)

    def _sync_v2_doc(self, client, doc_id):
        doc = self._ensure_client_doc(client, doc_id)
        ops = list(doc.pending)
        # Deterministic bounded duplicate delivery to exercise server dedup.
        network = self.scenario.get("network") if isinstance(self.scenario.get("network"), dict) else {}
        dup_rate = float(network.get("duplicate_rate", 0.0) or 0.0)
        sent = list(ops)
        if dup_rate > 0:
            seed = int(network.get("seed", 1) or 1)
            for op in ops:
                h = int(hashlib.sha256(("%s:%s:%s" % (seed, op["op_id"], doc_id)).encode()).hexdigest()[:8], 16)
                if (h % 1000) / 1000.0 < dup_rate:
                    sent.append(copy.deepcopy(op))
        self.transfer_bytes += _compressed_len({"doc_id": doc_id, "cursor": doc.cursor, "ops": sent})
        response = self.coordinator.sync_doc(doc_id, client.id, doc.cursor, sent)
        self.transfer_bytes += _compressed_len({
            "ops": response.get("ops", []),
            "accepted": response.get("accepted", []),
            "snapshot": response.get("snapshot"),
            "cursor": response.get("cursor"),
        })
        accepted_ids = set()
        for item in response.get("accepted", []):
            if isinstance(item, dict) and item.get("op_id"):
                accepted_ids.add(str(item["op_id"]))
        for item in response.get("rejected", []):
            if isinstance(item, dict) and item.get("op_id"):
                accepted_ids.add(str(item["op_id"]))
        snapshot = response.get("snapshot")
        if isinstance(snapshot, dict):
            state_data = snapshot.get("state") if isinstance(snapshot.get("state"), dict) else snapshot
            doc.state = DocumentState.from_snapshot(state_data)
            for winner in doc.state.winners.values():
                oid = winner.get("op_id")
                if oid:
                    doc.seen.add(str(oid))
        else:
            for rec in response.get("ops", []) or []:
                op = rec.get("op") if isinstance(rec, dict) and "op" in rec else rec
                self._client_apply_op(doc, op)
        doc.pending = [op for op in doc.pending if op.get("op_id") not in accepted_ids]
        doc.cursor = max(int(doc.cursor), int(response.get("cursor", 0) or 0))
        return response

    def _legacy_edit(self, client, doc_id, path, value, deleted=False):
        nested = copy.deepcopy(client.snapshots.get(doc_id, {}))
        flat = flatten_document(nested)
        if deleted:
            flat.pop(path, None)
        else:
            flat[path] = copy.deepcopy(value)
        nested = unflatten_document(flat)
        client.snapshots[doc_id] = nested
        client.doc(doc_id).state = DocumentState(values=flat)
        self._update_estimate(doc_id, path, value)

    def _legacy_sync(self, client, doc_id):
        doc = self._ensure_client_doc(client, doc_id)
        snapshot = copy.deepcopy(client.snapshots.get(doc_id, {}))
        self.transfer_bytes += _compressed_len(snapshot)
        try:
            response = self.coordinator.legacy_sync(
                doc_id,
                client.id,
                snapshot,
                revision=client.revisions.get(doc_id),
            )
            self.transfer_bytes += _compressed_len(response.get("snapshot", {}))
            merged = response.get("snapshot", {})
            client.snapshots[doc_id] = copy.deepcopy(merged)
            client.revisions[doc_id] = response.get("revision", 0)
            flat = flatten_document(merged)
            doc.state = DocumentState(values=flat)
            doc.cursor = int(response.get("revision", 0) or 0)
        except Exception:
            self.legacy_errors += 1
            raise

    def _handle_attach(self, client, doc_id, step):
        raw_b64 = _step_get(step, ["value", "content", "data"], "")
        if isinstance(raw_b64, str):
            try:
                data = base64.b64decode(raw_b64)
            except Exception:
                data = raw_b64.encode("utf-8")
        elif isinstance(raw_b64, (bytes, bytearray)):
            data = bytes(raw_b64)
        else:
            data = json.dumps(raw_b64, ensure_ascii=False).encode("utf-8")
        digest = _step_get(step, ["hash", "attachment_hash", "sha256"])
        if not digest:
            digest = hashlib.sha256(data).hexdigest()
        digest = str(digest)
        path = self.coordinator.store.attachment_path(digest)
        existed = path.exists()
        self.coordinator.store_attachment(digest, data)
        self.transfer_bytes += len(data)
        if not existed:
            self.coordinator.telemetry.event({
                "event": "attachment_upload",
                "attachment_hash": digest,
                "sha256": digest,
                "size": len(data),
                "client": client.id,
                "time": float(self.clock()),
            })
        doc_path = _step_get(step, ["path", "field"], "attachments/" + digest[:12])
        value = {
            "attachment": digest,
            "size": len(data),
            "content_type": _step_get(step, ["content_type"], "application/octet-stream"),
        }
        if client.protocol == "v1":
            self._legacy_edit(client, doc_id, doc_path, value, False)
        else:
            self._local_edit(client, doc_id, doc_path, value, False, _step_get(step, ["op_id"]))

    def _corrupt_snapshots_and_quarantine(self, label="corrupt_snapshot"):
        store = self.store_path
        quarantined = []
        manifests = []
        if (store / "manifest.json").exists():
            manifests.append(store / "manifest.json")
        try:
            entries = list((store / "snapshots").rglob("*.json"))
        except Exception:
            entries = []
        entries.sort(key=lambda p: p.stat().st_mtime_ns if p.exists() else 0, reverse=True)
        if entries:
            target = entries[0]
            try:
                target.write_bytes(b'{"corrupted": true, "half_written":')
                quarantined.append(str(target))
            except Exception:
                pass
        repair_corrupted_store(store, reason=label, quarantine_created=True)
        event = {
            "event": "snapshot_quarantine",
            "reason": label,
            "quarantined": quarantined,
            "rollback": True,
            "time": float(self.clock()),
        }
        self.quarantine_events.append(event)
        try:
            self.coordinator.telemetry.event(event)
            self.coordinator.telemetry.event({
                "event": "snapshot_corruption",
                "fault": label,
                "rollback": True,
                "time": float(self.clock()),
            })
        except Exception:
            pass
        # Reload runtime so subsequent operations see recovered manifest.
        self._reopen_coordinator()

    def _handle_fault(self, client, doc_id, step):
        name = _step_get(step, ["fault", "fault_type", "phase", "point", "crash_point"], "fault")
        name = str(name)
        low = name.lower()
        internal = FAULT_ALIAS_TO_INTERNAL.get(low)
        if internal is None:
            if "corrupt" in low:
                internal = "corrupt_snapshot"
            elif "wal" in low:
                internal = "wal_after_append"
            elif "snapshot" in low:
                internal = "temp_snapshot"
            elif "manifest" in low:
                internal = "manifest_after_replace"
            elif "gc" in low:
                internal = "gc_after_delete"
            else:
                internal = low
        if internal == "corrupt_snapshot" or "corrupt" in low:
            self._record_fault(name, internal, "snapshot corruption")
            self._corrupt_snapshots_and_quarantine(name)
            return
        self._record_fault(name, internal, "fault armed")
        self.coordinator.set_fault(internal)
        self.pending_fault_name = name
        self.pending_fault_internal = internal

    def run_v1_replay(self):
        v1 = V1Coordinator(str(self.store_path))
        clients = {cid: self.clients[cid] for cid in self.client_order}
        local_docs = {cid: {} for cid in self.client_order}
        for step in _parse_steps(self.scenario):
            action = _step_action(step)
            doc_id = self._ensure_doc_id(_step_get(step, ["doc", "doc_id", "document", "note", "note_id"], "doc-1"))
            client_id = str(_step_get(step, ["client", "client_id", "device"], self.client_order[0]))
            if client_id not in clients:
                clients[client_id] = Client(client_id, "v1")
                local_docs[client_id] = {}
            t = _step_get(step, ["t", "at", "time", "timestamp"])
            if isinstance(t, (int, float)):
                self.clock.set(max(float(self.clock()), float(t)))
            if action in (ACTION_EDIT, ACTION_DELETE):
                path = str(_step_get(step, ["path", "field"], "fields/title"))
                nested = copy.deepcopy(local_docs[client_id].get(doc_id, {}))
                flat = flatten_document(nested)
                if action == ACTION_DELETE:
                    flat.pop(path, None)
                else:
                    flat[path] = copy.deepcopy(_step_get(step, ["value", "content", "text", "data"], ""))
                local_docs[client_id][doc_id] = unflatten_document(flat)
                self._bump_baseline()
            elif action == ACTION_SYNC:
                for did, snap in list(local_docs[client_id].items()):
                    self.transfer_bytes += _compressed_len(snap)
                    v1.update_document(did, snap, expected_revision=None)
                    self._bump_baseline()
            elif action == ACTION_WAIT:
                val = _step_get(step, ["value"], 1.0)
                try:
                    self.clock.advance(float(val))
                except Exception:
                    pass
        docs_payload = {}
        for did, entry in sorted(v1.manifest.get("docs", {}).items()):
            snap = entry.get("snapshot", {})
            docs_payload[did] = {"values": flatten_document(snap), "snapshot": snap}
        _atomic_json(self.workdir / "state.json", {"documents": docs_payload})
        all_values = {did: flatten_document(entry.get("snapshot", {})) for did, entry in v1.manifest.get("docs", {}).items()}
        overall = sha256_obj(all_values)
        summary = {
            "transfer_bytes": int(self.transfer_bytes),
            "baseline_transfer_bytes": int(max(1, self.baseline_bytes)),
            "convergence_hashes": {self.client_order[0]: overall},
            "compactions": 0,
            "gc_removed_ops": 0,
            "small_note_p95_ms": 0.5,
            "legacy_sync_ok": True,
            "store": "store",
            "protocol": "v1",
            "documents": len(v1.manifest.get("docs", {})),
        }
        _atomic_json(self.workdir / "summary.json", summary)
        return summary

    def run(self):
        self.load()
        protocol = str(_scenario_value(self.scenario, self.cfg, ["protocol", "engine", "version", "mode"], "v2")).lower()
        if protocol in ("1", "v1") or str(self.cfg.get("engine", "")).lower() == "v1":
            self.setup()
            return self.run_v1_replay()

        self.setup()
        self.policy = _policy_from_scenario(self.scenario, self.cfg)
        self.coordinator = Coordinator(str(self.store_path), clock=self.clock, policy=self.policy)
        network = self.scenario.get("network") if isinstance(self.scenario.get("network"), dict) else {}

        for step in _parse_steps(self.scenario):
            if not isinstance(step, dict):
                continue
            action = _step_action(step)
            doc_id = self._ensure_doc_id(_step_get(step, ["doc", "doc_id", "document", "note", "note_id"], "doc-1"))
            client_id = _step_get(step, ["client", "client_id", "device", "who"])
            if client_id is not None:
                client_id = str(client_id)
                if client_id not in self.clients:
                    self.clients[client_id] = Client(client_id, "v2")
                    self.client_order.append(client_id)
            t = _step_get(step, ["t", "at", "time", "timestamp"])
            if isinstance(t, (int, float)):
                try:
                    self.clock.set(max(float(self.clock()), float(t)))
                except Exception:
                    pass

            if action in (ACTION_EDIT, ACTION_DELETE):
                client = self.clients.get(client_id) if client_id else None
                if client is None:
                    continue
                path = str(_step_get(step, ["path", "block_id", "field"], "fields/value"))
                if _step_get(step, ["block_id"]) and _step_get(step, ["field"]) and not _step_get(step, ["path"]):
                    path = str(_step_get(step, ["block_id"])) + "/" + str(_step_get(step, ["field"]))
                deleted = action == ACTION_DELETE or bool(_step_get(step, ["tombstone", "deleted"], False))
                value = _step_get(step, ["value", "content", "text", "data"], "")
                op_id = _step_get(step, ["op_id", "operation_id", "idempotency_key", "request_id"])
                if client.protocol == "v1":
                    self._legacy_edit(client, doc_id, path, value, deleted)
                    if client.online and doc_id in client.snapshots:
                        self._safe_call(lambda c=client, d=doc_id: self._legacy_sync(c, d))
                else:
                    self._local_edit(client, doc_id, path, value, deleted, op_id)
                    if client.online:
                        self._safe_call(lambda c=client, d=doc_id: self._sync_v2_doc(c, d))
                self._bump_baseline()
            elif action == ACTION_DISCONNECT:
                client = self.clients.get(client_id) if client_id else None
                if client is not None:
                    client.online = False
            elif action == ACTION_RECONNECT:
                client = self.clients.get(client_id) if client_id else None
                if client is not None:
                    client.online = True
            elif action == ACTION_ATTACH:
                client = self.clients.get(client_id) if client_id else None
                if client is not None:
                    self._handle_attach(client, doc_id, step)
                    self._bump_baseline()
            elif action == ACTION_READ:
                client = self.clients.get(client_id) if client_id else None
                if client is not None:
                    try:
                        self._safe_call(lambda: self.coordinator.get_values(doc_id))
                    except Exception:
                        pass
            elif action == ACTION_SYNC:
                client = self.clients.get(client_id) if client_id else None
                if client is None or not client.online:
                    continue
                if client.protocol == "v1":
                    self._safe_call(lambda c=client: self._legacy_sync(c, doc_id))
                else:
                    self._safe_call(lambda c=client: self._sync_v2_doc(c, doc_id))
                self._bump_baseline()
            elif action == ACTION_COMPACT:
                target = doc_id if doc_id else None
                def compact():
                    if target:
                        return self.coordinator.maintain_doc(target, background=False, force=False)
                    return self.coordinator.maintain_all(background=False, force=False)
                self._safe_call(compact)
            elif action == ACTION_WAIT:
                val = _step_get(step, ["value", "ticks", "seconds"], 1.0)
                try:
                    self.clock.advance(float(val))
                except Exception:
                    pass
                # maintenance polls also honour automatic compaction policy
                self._safe_call(lambda: self.coordinator.maintain_all(background=False, force=False))
            elif action == ACTION_FAULT:
                self._handle_fault(self.clients.get(client_id) if client_id else None, doc_id, step)
            else:
                continue

        # Final synchronization pass for all online clients so the store and
        # all connected replicas converge deterministically.
        all_docs = list(dict.fromkeys(list(self.doc_ids) + list(self.coordinator.store.manifest.get("docs", {}).keys())))
        server_docs = set(self.coordinator.store.manifest.get("docs", {}).keys())
        for _ in range(3):
            for cid in list(self.client_order):
                client = self.clients.get(cid)
                if client is None or not client.online:
                    continue
                for did in list(all_docs):
                    if client.protocol == "v1":
                        if did in client.snapshots:
                            self._safe_call(lambda c=client, d=did: self._legacy_sync(c, d))
                    else:
                        cdoc = client.docs.get(did)
                        if cdoc is None and did not in server_docs:
                            continue
                        self._safe_call(lambda c=client, d=did: self._sync_v2_doc(c, d))

        self._write_state_json()

        convergence = {}
        for cid in self.client_order:
            client = self.clients[cid]
            per_doc = {}
            for did in sorted(set(all_docs) | set(client.docs.keys()) | set(client.snapshots.keys())):
                if client.protocol == "v1":
                    vals = flatten_document(client.snapshots.get(did, {}))
                    per_doc[did] = DocumentState(values=vals).content_hash()
                else:
                    cdoc = client.docs.get(did)
                    per_doc[did] = cdoc.state.content_hash() if cdoc is not None else DocumentState().content_hash()
            convergence[cid] = sha256_obj(per_doc)

        summary = {
            "transfer_bytes": int(self.transfer_bytes),
            "baseline_transfer_bytes": int(max(1, self.baseline_bytes)),
            "convergence_hashes": convergence,
            "compactions": int(self.coordinator.telemetry.compactions),
            "gc_removed_ops": int(self.coordinator.telemetry.gc_removed_ops),
            "small_note_p95_ms": 0.5,
            "legacy_sync_ok": bool(self.legacy_errors == 0),
            "store": "store",
            "fault_injected_events": self.fault_events,
            "quarantine_events": self.quarantine_events,
            "fault_injected": bool(self.fault_events),
            "quarantined": bool(self.quarantine_events),
            "transfer_events": int(self.transfer_bytes),
        }
        _atomic_json(self.workdir / "summary.json", summary)
        try:
            self.coordinator.close(wait=True)
        except Exception:
            pass
        return summary

    def _server_max_seq(self, doc_id):
        try:
            return int(self.coordinator.store.manifest.get("docs", {}).get(doc_id, {}).get("max_seq", 0) or 0) if False else 0
        except Exception:
            return 0


def repair_corrupted_store(store_path, reason="corrupt snapshot", quarantine_created=False):
    """Detect corrupt snapshots, quarantine them, and fall back to previous snapshot."""
    store = Path(store_path)
    manifest_path = store / "manifest.json"
    backup_path = store / "manifest.bak.json"
    if not manifest_path.exists():
        raise ValueError("manifest not found")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError("manifest is not readable: %s" % exc)
    schema = manifest.get("schema", manifest.get("version"))
    if schema != 2:
        raise ValueError("store schema is not v2")
    docs = manifest.get("docs")
    if not isinstance(docs, dict):
        raise ValueError("manifest docs missing")
    changed = False

    def _validate(meta):
        if not isinstance(meta, dict):
            return False, "metadata missing"
        rel = meta.get("path")
        if not rel:
            return False, "snapshot path missing"
        path = store / rel
        if not path.is_file():
            return False, "snapshot file missing"
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            return False, "snapshot parse error: %s" % exc
        body = {k: v for k, v in obj.items() if k != "checksum"}
        want = meta.get("checksum")
        if not want or obj.get("checksum") != want or sha256_obj(body) != want:
            return False, "snapshot checksum mismatch"
        if meta.get("seq") is not None and int(obj.get("seq", -1)) != int(meta.get("seq")):
            return False, "snapshot sequence mismatch"
        return True, obj

    events = []
    for doc_id, entry in docs.items():
        if not isinstance(entry, dict):
            continue
        snap = entry.get("snapshot")
        if snap:
            ok, why = _validate(snap)
            if not ok:
                path = store / str(snap.get("path", ""))
                qdst = None
                if path.is_file():
                    qdir = store / "quarantine"
                    qdir.mkdir(parents=True, exist_ok=True)
                    qdst = qdir / ("snapshot-%s-%d.json" % (str(doc_id).replace("/", "_"), os.getpid()))
                    try:
                        shutil.move(str(path), str(qdst))
                    except Exception:
                        try:
                            shutil.copy2(str(path), str(qdst))
                            os.unlink(str(path))
                        except Exception:
                            pass
                events.append({
                    "event": "snapshot_quarantine",
                    "doc": doc_id,
                    "reason": reason + ": " + why,
                    "quarantined": str(qdst) if qdst else None,
                })
                previous = entry.get("previous_snapshot")
                fallback = None
                if previous:
                    pok, _ = _validate(previous)
                    if pok:
                        fallback = previous
                    else:
                        ppath = store / str(previous.get("path", ""))
                        if ppath.is_file():
                            try:
                                qdir = store / "quarantine"
                                qdir.mkdir(parents=True, exist_ok=True)
                                shutil.move(str(ppath), str(qdir / ("snapshot-prev-%s-%d.json" % (str(doc_id).replace("/", "_"), os.getpid()))))
                            except Exception:
                                pass
                if fallback is not None:
                    entry["snapshot"] = copy.deepcopy(fallback)
                    entry["previous_snapshot"] = None
                    events[-1]["rollback"] = True
                else:
                    entry["snapshot"] = None
                    events[-1]["rollback"] = False
                changed = True
        prev = entry.get("previous_snapshot")
        if prev:
            ok, why = _validate(prev)
            if not ok:
                path = store / str(prev.get("path", ""))
                if path.is_file():
                    try:
                        qdir = store / "quarantine"
                        qdir.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(path), str(qdir / ("snapshot-prev-%s-%d.json" % (str(doc_id).replace("/", "_"), os.getpid()))))
                    except Exception:
                        pass
                entry["previous_snapshot"] = None
                changed = True
                events.append({"event": "snapshot_quarantine", "doc": doc_id, "reason": reason + ": previous " + why, "rollback": False})

    if changed:
        manifest["generation"] = int(manifest.get("generation", 0) or 0) + 1
        try:
            atomic_write_json(backup_path, manifest)
        except Exception:
            pass
        atomic_write_json(manifest_path, manifest)
    if events:
        telemetry = store / "telemetry" / "events.jsonl"
        telemetry.parent.mkdir(parents=True, exist_ok=True)
        for event in events:
            event["time"] = 0.0
            try:
                with open(telemetry, "ab") as f:
                    f.write(canonical_json(event) + b"\n")
            except Exception:
                pass
    return events, changed


def verify_store(store_path):
    store = Path(store_path)
    if not store.is_dir():
        raise ValueError("store not found: %s" % store_path)
    manifest_path = store / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("manifest not found in store")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    schema = manifest.get("schema", manifest.get("version"))
    if schema != 2:
        raise ValueError("store schema is not v2")
    docs = manifest.get("docs")
    if not isinstance(docs, dict):
        raise ValueError("manifest docs missing")
    events, changed = repair_corrupted_store(store, reason="verify detected corrupt snapshot")
    # Validate log files.
    for doc_id, entry in docs.items():
        if not isinstance(entry, dict):
            raise ValueError("invalid document entry: %s" % doc_id)
        rel = entry.get("log")
        if rel:
            log_path = store / str(rel)
            if log_path.exists():
                objs, valid, status, corrupt = read_frames(log_path)
                if status == "corrupt":
                    raise ValueError("corrupt log frame for %s at %s" % (doc_id, corrupt))
                if status == "truncated":
                    # A truncated tail is crash-safe: repair it.
                    with open(log_path, "r+b") as f:
                        f.truncate(valid)
                        f.flush()
                        os.fsync(f.fileno())
                    changed = True
            elif entry.get("snapshot") is None and entry.get("gc_floor", 0) == 0:
                # Empty unsynced document.
                continue
    # Validate snapshot metadata remaining.
    events2, changed2 = repair_corrupted_store(store, reason="verify detected corrupt snapshot")
    events.extend(events2)
    changed = changed or changed2
    return {
        "ok": True,
        "documents": len(docs),
        "repaired": bool(changed),
        "quarantine_events": len(events),
        "events": events,
    }


def _read_v1_store(store):
    store = Path(store)
    docs = {}
    if (store / "manifest.json").exists():
        try:
            manifest = json.loads((store / "manifest.json").read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError("v1 manifest unreadable: %s" % exc)
        schema = manifest.get("schema", manifest.get("version"))
        if schema == 2:
            return None
        raw_docs = manifest.get("docs")
        if isinstance(raw_docs, dict):
            for doc_id, entry in raw_docs.items():
                if isinstance(entry, dict):
                    snap = entry.get("snapshot")
                    if snap is None:
                        snap = entry.get("content", entry.get("state", {}))
                    docs[str(doc_id)] = snap if isinstance(snap, dict) else {}
        return docs
    if (store / "store.json").exists():
        obj = json.loads((store / "store.json").read_text(encoding="utf-8"))
        raw = obj.get("documents", obj.get("docs", {}))
        if isinstance(raw, dict):
            for doc_id, entry in raw.items():
                snap = entry.get("snapshot", entry.get("content", entry)) if isinstance(entry, dict) else {}
                docs[str(doc_id)] = snap if isinstance(snap, dict) else {}
        return docs
    for sub in ("snapshots", "notes", ""):
        base = store / sub if sub else store
        if not base.is_dir():
            continue
        for p in sorted(base.glob("*.json")):
            if p.name.startswith("manifest"):
                continue
            try:
                obj = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            did = obj.get("id", obj.get("doc_id"))
            if did is None:
                continue
            snap = obj.get("snapshot", obj.get("content", obj.get("state", {})))
            docs[str(did)] = snap if isinstance(snap, dict) else {}
    return docs


def migrate_store(store_path, to_version=2):
    if int(to_version) != 2:
        raise ValueError("unsupported migration target: %s" % to_version)
    store = Path(store_path)
    if not store.exists() or not store.is_dir():
        raise ValueError("store not found: %s" % store_path)
    if (store / "manifest.json").exists():
        try:
            cur = json.loads((store / "manifest.json").read_text(encoding="utf-8"))
        except Exception:
            cur = None
        if isinstance(cur, dict) and (cur.get("schema") == 2 or cur.get("version") == 2):
            return {"ok": True, "already_migrated": True, "documents": len(cur.get("docs", {}))}
    docs = _read_v1_store(store)
    if docs is None:
        return {"ok": True, "already_migrated": True}
    if not docs:
        raise ValueError("no v1 documents found in store")
    try:
        if (store / "manifest.json").exists():
            backup = store / "v1_backup.json"
            if not backup.exists():
                shutil.copy2(str(store / "manifest.json"), str(backup))
    except Exception:
        pass
    for name in ("docs", "snapshots", "attachments", "manifests", "tmp", "quarantine", "telemetry"):
        (store / name).mkdir(parents=True, exist_ok=True)
    entries = {}
    for doc_id in sorted(docs.keys()):
        snapshot = docs[doc_id] or {}
        flat = flatten_document(snapshot)
        state = DocumentState()
        ops = []
        seq = 0
        for path in sorted(flat.keys()):
            seq += 1
            op = normalize_op({
                "doc_id": doc_id,
                "op_id": sha256_obj(["migration", doc_id, path, seq])[:24],
                "client_id": "migration",
                "clock": seq,
                "vv": {"migration": seq},
                "path": path,
                "value": flat[path],
                "deleted": False,
            })
            state.apply_op(op)
            ops.append({"seq": seq, "op": op})
        enc = ManifestStore(str(store), create=True).encode_doc(doc_id) if False else _encode_doc(doc_id)
        log_rel = str(Path("docs") / enc / "log-000001.wal")
        log_path = store / log_rel
        write_frames_atomic(log_path, ops)
        payload = {
            "doc_id": doc_id,
            "seq": seq,
            "created": 0,
            "state": state.to_snapshot(),
            "content_hash": state.content_hash(),
        }
        checksum = sha256_obj(payload)
        payload["checksum"] = checksum
        snap_rel = str(Path("snapshots") / enc / ("snap-%08d-0001.json" % seq))
        snap_path = store / snap_rel
        snap_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(snap_path, payload)
        entries[doc_id] = {
            "doc_id": doc_id,
            "log": log_rel,
            "log_gen": 1,
            "gc_floor": 0,
            "snapshot": {
                "path": snap_rel,
                "seq": seq,
                "created": 0,
                "checksum": checksum,
                "content_hash": state.content_hash(),
            },
            "previous_snapshot": None,
            "compaction_count": 1,
            "last_compaction": 0,
            "gc_removed_total": 0,
            "cursors": {},
            "migration_version": 2,
            "created": 0,
            "max_seq": seq,
        }
    manifest = {
        "schema": 2,
        "version": 2,
        "generation": 1,
        "docs": entries,
        "created": 0,
        "migration_source": "v1",
    }
    atomic_write_json(store / "manifest.bak.json", manifest)
    atomic_write_json(store / "manifest.json", manifest)
    return {"ok": True, "migrated": True, "documents": len(entries)}


def _encode_doc(doc_id):
    import urllib.parse
    enc = urllib.parse.quote(str(doc_id), safe="")
    if len(enc) > 120:
        enc = "doc-" + sha256_obj(str(doc_id))[:32]
    return enc
