import base64
import copy
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from .storage import ManifestStore
from .model import DocumentState, collect_attachment_hashes, flatten_document, normalize_op, op_key, unflatten_document
from .metrics import Telemetry
from .util import append_frame, atomic_write, canonical_json, fsync_dir, read_frames, repair_log_tail, sha256_bytes, sha256_obj, write_frames_atomic


class InjectedCrash(Exception):
    pass


class StorageCorruption(Exception):
    pass


class DocRuntime:
    def __init__(self, doc_id, entry, state, retained, seen, max_seq, log_path):
        self.doc_id = doc_id
        self.entry = entry
        self.state = state
        self.retained = retained
        self.seen = seen
        self.max_seq = max_seq
        self.log_path = log_path


DEFAULT_POLICY = {
    "high_ops": 80,
    "min_ops": 20,
    "high_log_bytes": 32768,
    "age_threshold": 5.0,
    "cooldown": 2.0,
    "tombstone_ratio": 0.6,
    "slow_lag": 200
}


class Coordinator:
    def __init__(self, root, clock=None, policy=None, fault_callback=None):
        self.root = Path(root)
        self.store = ManifestStore(self.root, create=True)
        self.clock = clock or time.time
        self.policy = dict(DEFAULT_POLICY)
        if policy:
            self.policy.update(policy)
        self.telemetry = Telemetry(self.root)
        self._locks = {}
        self._locks_guard = threading.Lock()
        self._runtimes = {}
        self._compacting = set()
        self._snapshot_counter = 0
        self._legacy_lock = threading.RLock()
        self._legacy_path = self.root / "legacy_clients.json"
        self._legacy_state = {}
        if self._legacy_path.exists():
            try:
                import json
                self._legacy_state = json.loads(self._legacy_path.read_text(encoding="utf-8"))
            except Exception:
                self._legacy_state = {}
        self._faults = set()
        self.fault_callback = fault_callback
        self.recovery_warnings = []
        self.executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="syncnote-compact")

    def close(self, wait=True):
        try:
            self.executor.shutdown(wait=wait)
        except Exception:
            pass

    def _get_lock(self, doc_id):
        with self._locks_guard:
            if doc_id not in self._locks:
                self._locks[doc_id] = threading.RLock()
            return self._locks[doc_id]

    @contextmanager
    def _doc_guard(self, doc_id):
        lock = self._get_lock(doc_id)
        t0 = time.perf_counter()
        lock.acquire()
        self.telemetry.record_lock_wait(doc_id, (time.perf_counter() - t0) * 1000.0)
        try:
            yield
        finally:
            lock.release()

    def set_fault(self, point):
        p = str(point)
        low = p.lower()
        if "wal" in low:
            internal = "wal_after_append"
        elif "temp" in low and "snapshot" in low:
            internal = "temp_snapshot"
        elif "manifest" in low:
            internal = "manifest_after_replace"
        elif "gc" in low:
            internal = "gc_after_delete"
        else:
            internal = p
        self._faults.add(internal)

    def _fault(self, point):
        if point in self._faults:
            self._faults.discard(point)
            if self.fault_callback:
                try:
                    self.fault_callback(point)
                except Exception:
                    pass
            raise InjectedCrash(point)

    def _snapshot_file(self, meta):
        if not meta:
            return None
        return self.store.resolve(meta.get("path", ""))

    def _read_and_verify_snapshot(self, meta):
        if not meta:
            return None, "missing metadata"
        path = self._snapshot_file(meta)
        if not path.exists():
            return None, "snapshot file missing"
        try:
            import json
            obj = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            return None, "snapshot parse error: %s" % e
        body = {k: v for k, v in obj.items() if k != "checksum"}
        want = meta.get("checksum")
        if not want or obj.get("checksum") != want or sha256_obj(body) != want:
            return None, "snapshot checksum mismatch"
        if meta.get("seq") is not None and int(obj.get("seq", -1)) != int(meta.get("seq")):
            return None, "snapshot sequence mismatch"
        return obj, None

    def _quarantine_snapshot(self, meta, reason):
        if meta:
            p = self._snapshot_file(meta)
            if p and p.exists():
                q = self.store.quarantine_path(p, "snapshot")
                self.recovery_warnings.append({"reason": reason, "quarantined": str(q)})
        self.telemetry.event({"event": "snapshot_quarantine", "reason": reason, "time": self.clock()})

    def _ensure_doc(self, doc_id):
        with self._doc_guard(doc_id):
            if doc_id in self._runtimes:
                return self._runtimes[doc_id]
            entry = self.store.ensure_doc(doc_id)
            ddir = self.store.doc_dir(doc_id)
            dedup_path = ddir / "dedup.wal"
            state = DocumentState()
            changed_manifest = False
            smeta = entry.get("snapshot")
            if smeta:
                snap, err = self._read_and_verify_snapshot(smeta)
                if snap is None:
                    self._quarantine_snapshot(smeta, err)
                    prev = entry.get("previous_snapshot")
                    if prev:
                        psnap, perr = self._read_and_verify_snapshot(prev)
                        if psnap is not None:
                            entry["snapshot"] = copy.deepcopy(prev)
                            entry["previous_snapshot"] = None
                            state = DocumentState.from_snapshot(psnap.get("state", {}))
                            changed_manifest = True
                        else:
                            self._quarantine_snapshot(prev, perr)
                    if not entry.get("snapshot"):
                        if int(entry.get("gc_floor", 0)) > 0:
                            raise StorageCorruption("current and previous snapshots are corrupt after GC")
                        entry["snapshot"] = None
                        changed_manifest = True
                else:
                    state = DocumentState.from_snapshot(snap.get("state", {}))
            log_path = self.store.resolve(entry["log"])
            log_path.parent.mkdir(parents=True, exist_ok=True)
            if not log_path.exists():
                log_path.touch()
            records, _ = repair_log_tail(log_path)
            dedup_objs, _ = repair_log_tail(dedup_path)
            seen = {}
            max_seq = int(entry.get("max_seq", 0) or 0)
            for obj in dedup_objs:
                oid = obj.get("op_id")
                if oid:
                    seq = int(obj.get("seq", 0))
                    seen[oid] = seq
                    if seq > max_seq:
                        max_seq = seq
            retained = []
            for rec in sorted(records, key=lambda r: int(r.get("seq", 0))):
                op = normalize_op(rec.get("op", {}))
                seq = int(rec.get("seq", 0))
                retained.append({"seq": seq, "op": op})
                if seq > max_seq:
                    max_seq = seq
                oid = op["op_id"]
                if oid not in seen:
                    append_frame(dedup_path, {"op_id": oid, "seq": seq})
                    seen[oid] = seq
                state.apply_op(op)
            if changed_manifest:
                self.store.save_manifest()
            rt = DocRuntime(doc_id, entry, state, retained, seen, max_seq, log_path)
            self._runtimes[doc_id] = rt
            return rt

    def append_op(self, doc_id, op):
        self._ensure_doc(doc_id)
        t0 = time.perf_counter()
        try:
            with self._doc_guard(doc_id):
                rt = self._runtimes[doc_id]
                op = copy.deepcopy(op)
                if not op.get("doc_id"):
                    op["doc_id"] = doc_id
                if op.get("doc_id") != doc_id:
                    raise ValueError("doc_id mismatch")
                op = normalize_op(op)
                oid = op["op_id"]
                if oid in rt.seen:
                    return int(rt.seen[oid]), True
                seq = rt.max_seq + 1
                rec = {"seq": seq, "op": op}
                append_frame(rt.log_path, rec)
                self._fault("wal_after_append")
                dedup_path = self.store.doc_dir(doc_id) / "dedup.wal"
                append_frame(dedup_path, {"op_id": oid, "seq": seq})
                rt.seen[oid] = seq
                rt.max_seq = seq
                rt.retained.append(rec)
                rt.state.apply_op(op)
                return seq, False
        finally:
            self.telemetry.record_latency(doc_id, (time.perf_counter() - t0) * 1000.0)

    def sync_doc(self, doc_id, client_id, cursor, ops):
        self._ensure_doc(doc_id)
        accepted = []
        rejected = []
        for raw in ops or []:
            try:
                op = copy.deepcopy(raw)
                op.setdefault("doc_id", doc_id)
                seq, dup = self.append_op(doc_id, op)
                accepted.append({"op_id": op.get("op_id"), "seq": seq, "duplicate": dup})
            except InjectedCrash:
                raise
            except Exception as e:
                rejected.append({"op_id": raw.get("op_id") if isinstance(raw, dict) else None, "error": str(e)})
        with self._doc_guard(doc_id):
            rt = self._runtimes[doc_id]
            entry = rt.entry
            cursor = int(cursor or 0)
            old_cursor = entry.get("cursors", {}).get(client_id)
            cursors = entry.setdefault("cursors", {})
            new_cursor = cursor if old_cursor is None else max(int(old_cursor), cursor)
            cursor_changed = old_cursor is None or new_cursor != old_cursor
            if cursor_changed:
                cursors[client_id] = new_cursor
                self.store.save_manifest()
            accepted_ids = {a["op_id"] for a in accepted if a.get("op_id")}
            snapshot_payload = None
            send_ops = []
            retained_sorted = sorted(rt.retained, key=lambda r: int(r.get("seq", 0)))
            if int(entry.get("gc_floor", 0)) > cursor and entry.get("snapshot"):
                snap, err = self._read_and_verify_snapshot(entry["snapshot"])
                if snap is None:
                    raise StorageCorruption(err or "snapshot unavailable")
                snapshot_payload = snap
                base_seq = int(snap.get("seq", 0))
                for rec in retained_sorted:
                    if int(rec["seq"]) > base_seq and rec["op"]["op_id"] not in accepted_ids:
                        send_ops.append(rec)
            else:
                for rec in retained_sorted:
                    if int(rec["seq"]) > cursor and rec["op"]["op_id"] not in accepted_ids:
                        send_ops.append(rec)
            resp = {
                "doc_id": doc_id,
                "accepted": accepted,
                "rejected": rejected,
                "ops": send_ops,
                "snapshot": snapshot_payload,
                "cursor": int(rt.max_seq),
                "vv": dict(rt.state.vv),
                "content_hash": rt.state.content_hash()
            }
        try:
            self.gc_doc(doc_id, force=False)
        except InjectedCrash:
            raise
        except Exception:
            pass
        return resp

    def store_attachment(self, digest, data):
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("attachment data must be bytes")
        data = bytes(data)
        actual = sha256_bytes(data)
        if digest and digest != actual:
            raise ValueError("attachment digest mismatch")
        digest = actual
        path = self.store.attachment_path(digest)
        if path.exists():
            return digest
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, data)
        return digest

    def handle_wire(self, request):
        rtype = request.get("type", "sync")
        if rtype != "sync":
            return {"ok": False, "error": "unsupported request type"}
        client_id = request.get("client_id", "unknown")
        accepted_attachments = []
        for att in request.get("attachments", []) or []:
            try:
                raw = base64.b64decode(att.get("data", ""))
                h = self.store_attachment(att.get("hash"), raw)
                accepted_attachments.append(h)
            except Exception as e:
                accepted_attachments.append({"error": str(e)})
        docs = request.get("docs", {}) or {}
        responses = {}
        for doc_id, payload in docs.items():
            try:
                responses[doc_id] = self.sync_doc(doc_id, client_id, payload.get("cursor", 0), payload.get("ops", []))
            except InjectedCrash:
                raise
            except Exception as e:
                responses[doc_id] = {"error": str(e), "doc_id": doc_id}
        return {"type": "sync_response", "request_id": request.get("request_id"), "docs": responses, "accepted_attachments": accepted_attachments}

    def get_values(self, doc_id):
        self._ensure_doc(doc_id)
        t0 = time.perf_counter()
        try:
            with self._doc_guard(doc_id):
                return copy.deepcopy(self._runtimes[doc_id].state.values)
        finally:
            self.telemetry.record_latency(doc_id, (time.perf_counter() - t0) * 1000.0)

    def get_content_hash(self, doc_id):
        self._ensure_doc(doc_id)
        t0 = time.perf_counter()
        try:
            with self._doc_guard(doc_id):
                return self._runtimes[doc_id].state.content_hash()
        finally:
            self.telemetry.record_latency(doc_id, (time.perf_counter() - t0) * 1000.0)

    def _collect_metrics(self, rt):
        entry = rt.entry
        snap = entry.get("snapshot")
        snap_seq = int(snap.get("seq", 0)) if snap else 0
        uncomp = [r for r in rt.retained if int(r.get("seq", 0)) > snap_seq]
        tomb = sum(1 for r in uncomp if r["op"].get("deleted"))
        try:
            log_bytes = os.path.getsize(rt.log_path)
        except OSError:
            log_bytes = 0
        cursors = [int(v) for v in entry.get("cursors", {}).values()]
        min_cursor = min(cursors) if cursors else None
        max_lag = max([rt.max_seq - c for c in cursors], default=0)
        age = None
        if snap:
            try:
                age = max(0.0, float(self.clock()) - float(snap.get("created", self.clock())))
            except Exception:
                age = 0.0
        return {
            "uncompressed_ops": len(uncomp),
            "log_bytes": log_bytes,
            "snapshot_age": age,
            "min_active_cursor": min_cursor,
            "max_cursor_lag": max_lag,
            "tombstone_count": tomb,
            "tombstone_ratio": (float(tomb) / len(uncomp)) if uncomp else 0.0,
            "max_seq": rt.max_seq,
            "snapshot_seq": snap_seq
        }

    def _decide_compaction(self, doc_id, force=False):
        rt = self._runtimes[doc_id]
        m = self._collect_metrics(rt)
        p = self.policy
        reasons = []
        if force:
            reasons.append("forced")
        else:
            if m["uncompressed_ops"] >= p["high_ops"]:
                reasons.append("uncompressed_ops_high")
            if m["log_bytes"] >= p["high_log_bytes"]:
                reasons.append("log_bytes_high")
            age = m["snapshot_age"]
            if (age is None or age >= p["age_threshold"]) and m["uncompressed_ops"] >= p["min_ops"]:
                reasons.append("snapshot_age_and_ops")
            if m["tombstone_ratio"] >= p["tombstone_ratio"] and m["uncompressed_ops"] >= p["min_ops"]:
                reasons.append("tombstone_ratio")
            if m["max_cursor_lag"] >= p.get("slow_lag", 200) and m["uncompressed_ops"] >= p["min_ops"]:
                reasons.append("slow_cursor_traffic")
        now = float(self.clock())
        last = rt.entry.get("last_compaction")
        cooldown_ok = last is None or (now - float(last)) >= float(p["cooldown"])
        if reasons and not cooldown_ok and not force:
            self.telemetry.event({
                "event": "maintenance_deferred",
                "doc": doc_id,
                "trigger": False,
                "reason": "cooldown",
                "time": now,
                "metrics": m,
                "cooldown_remaining": float(p["cooldown"]) - (now - float(last))
            })
            return False, {"metrics": m, "reasons": reasons}
        if not reasons or (not cooldown_ok and not force):
            return False, {"metrics": m, "reasons": reasons}
        return True, {"metrics": m, "reasons": reasons}

    def maintain_doc(self, doc_id, background=False, force=False):
        self._ensure_doc(doc_id)
        with self._doc_guard(doc_id):
            should, evidence = self._decide_compaction(doc_id, force=force)
            if not should:
                return None
            if background:
                if doc_id in self._compacting:
                    return None
                self._compacting.add(doc_id)
                def work():
                    try:
                        return self._compact_impl(doc_id, evidence)
                    finally:
                        self._compacting.discard(doc_id)
                return self.executor.submit(work)
        return self._compact_impl(doc_id, evidence)

    def maintain_all(self, background=False, force=False):
        futures = []
        for doc_id in list(self.store.manifest.get("docs", {}).keys()):
            try:
                f = self.maintain_doc(doc_id, background=background, force=force)
                if background and f is not None:
                    futures.append(f)
            except InjectedCrash:
                raise
            except Exception:
                pass
        return futures

    def _compact_impl(self, doc_id, evidence):
        rt = self._ensure_doc(doc_id)
        with self._doc_guard(doc_id):
            self._snapshot_counter += 1
            seq = rt.max_seq
            state_snap = copy.deepcopy(rt.state.to_snapshot())
            counter = self._snapshot_counter
            content_hash = rt.state.content_hash()
            created = float(self.clock())
        payload = {
            "doc_id": doc_id,
            "seq": seq,
            "created": created,
            "state": state_snap,
            "content_hash": content_hash
        }
        checksum = sha256_obj(payload)
        payload["checksum"] = checksum
        enc = self.store.encode_doc(doc_id)
        snap_dir = self.root / "snapshots" / enc
        snap_dir.mkdir(parents=True, exist_ok=True)
        name = "snap-%08d-%04d.json" % (seq, counter)
        final_path = snap_dir / name
        rel_path = str(Path("snapshots") / enc / name)
        data = canonical_json(payload)
        tmp = self.root / "tmp" / (name + ".tmp.%d" % os.getpid())
        with open(tmp, "wb") as f:
            half = max(1, len(data) // 2)
            f.write(data[:half])
            f.flush()
            os.fsync(f.fileno())
            self._fault("temp_snapshot")
            f.write(data[half:])
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, final_path)
        fsync_dir(snap_dir)
        meta = {
            "path": rel_path,
            "seq": seq,
            "created": created,
            "checksum": checksum,
            "content_hash": content_hash
        }
        with self._doc_guard(doc_id):
            rt = self._runtimes[doc_id]
            entry = rt.entry
            old = entry.get("snapshot")
            if old:
                entry["previous_snapshot"] = copy.deepcopy(old)
            entry["snapshot"] = meta
            entry["compaction_count"] = int(entry.get("compaction_count", 0)) + 1
            entry["last_compaction"] = float(self.clock())
            self.store.save_manifest(fault=self._fault)
            self.telemetry.compactions += 1
            self.telemetry.event({
                "event": "compaction",
                "doc": doc_id,
                "time": float(self.clock()),
                "seq": seq,
                "reasons": evidence.get("reasons", []),
                "metrics": evidence.get("metrics", {}),
                "snapshot": rel_path,
                "checksum": checksum
            })
        try:
            self.gc_doc(doc_id, force=False)
        except InjectedCrash:
            raise
        except Exception:
            pass
        return meta

    def gc_doc(self, doc_id, force=False):
        self._ensure_doc(doc_id)
        with self._doc_guard(doc_id):
            rt = self._runtimes[doc_id]
            entry = rt.entry
            snap = entry.get("snapshot")
            if not snap:
                return 0
            snap_seq = int(snap.get("seq", 0))
            cursors = [int(v) for v in entry.get("cursors", {}).values()]
            if cursors:
                if min(cursors) < snap_seq:
                    return 0
                floor = snap_seq
            elif force:
                floor = snap_seq
            else:
                return 0
            old_floor = int(entry.get("gc_floor", 0))
            if floor <= old_floor:
                return 0
            keep = [r for r in rt.retained if int(r.get("seq", 0)) > floor]
            removed = len(rt.retained) - len(keep)
            new_gen = int(entry.get("log_gen", 1)) + 1
            enc = self.store.encode_doc(doc_id)
            rel_new = str(Path("docs") / enc / ("log-%06d.wal" % new_gen))
            new_path = self.store.resolve(rel_new)
            write_frames_atomic(new_path, keep)
            old_path = rt.log_path
            entry["log"] = rel_new
            entry["log_gen"] = new_gen
            entry["gc_floor"] = floor
            entry["gc_removed_total"] = int(entry.get("gc_removed_total", 0)) + removed
            self.store.save_manifest()
            rt.log_path = new_path
            rt.retained = keep
            try:
                if old_path.resolve() != new_path.resolve() and old_path.exists():
                    os.unlink(old_path)
                    fsync_dir(old_path.parent)
            except OSError:
                pass
            self._fault("gc_after_delete")
            self.telemetry.gc_removed_ops += removed
            self.telemetry.event({
                "event": "gc",
                "doc": doc_id,
                "time": float(self.clock()),
                "floor": floor,
                "removed_ops": removed,
                "remaining_ops": len(keep),
                "active_cursors": entry.get("cursors", {})
            })
            return removed

    def _save_legacy_state(self):
        from .util import atomic_write_json
        atomic_write_json(self._legacy_path, self._legacy_state)

    def legacy_sync(self, doc_id, client_id, snapshot, revision=None):
        from .util import sha256_obj
        self._ensure_doc(doc_id)
        with self._legacy_lock:
            key = doc_id + "|" + client_id
            rec = self._legacy_state.get(key, {"base": {}, "last_revision": -1, "counter": 0})
            rev = int(revision) if revision is not None else int(rec.get("last_revision", -1)) + 1
            if rev <= int(rec.get("last_revision", -1)):
                cur = unflatten_document(self.get_values(doc_id))
                return {"snapshot": cur, "revision": self._runtimes[doc_id].max_seq, "duplicate": True}
            base_flat = flatten_document(rec.get("base", {}))
            theirs_flat = flatten_document(snapshot)
            keys = sorted(set(base_flat.keys()) | set(theirs_flat.keys()))
            changed = []
            for path in keys:
                old_present = path in base_flat
                new_present = path in theirs_flat
                if old_present == new_present and (not old_present or base_flat[path] == theirs_flat[path]):
                    continue
                if old_present != new_present or base_flat.get(path) != theirs_flat.get(path):
                    changed.append(path)
            rt = self._ensure_doc(doc_id)
            clock_val = rt.state.max_clock
            counter = int(rec.get("counter", 0))
            legacy_client = "legacy-" + client_id
            vv = dict(rt.state.vv)
            for path in changed:
                counter += 1
                clock_val += 1
                deleted = path not in theirs_flat
                value = None if deleted else theirs_flat[path]
                vv[legacy_client] = counter
                op = {
                    "doc_id": doc_id,
                    "op_id": sha256_obj(["legacy", doc_id, client_id, rev, path, deleted, value])[:32],
                    "client_id": legacy_client,
                    "clock": clock_val,
                    "vv": dict(vv),
                    "path": path,
                    "value": value,
                    "deleted": deleted
                }
                self.append_op(doc_id, op)
            merged = unflatten_document(self.get_values(doc_id))
            rec["base"] = copy.deepcopy(merged)
            rec["last_revision"] = rev
            rec["counter"] = counter
            self._legacy_state[key] = rec
            self._save_legacy_state()
            return {"snapshot": merged, "revision": self._runtimes[doc_id].max_seq, "duplicate": False}
