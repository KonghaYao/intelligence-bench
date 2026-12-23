import copy
import json
import os
import time
import uuid

from . import codec, index, recovery, segment
from .manifest import (
    index_path,
    initial_manifest,
    load_manifest,
    manifest_path,
    save_manifest,
)
from .util import (
    StoreError,
    atomic_write_bytes,
    atomic_write_json,
    fault_point,
    fsync_dir,
    remove_if_exists,
    sha256_bytes,
    store_lock,
)


MAX_SEGMENT_RECORDS = 50


class Engine:
    def __init__(self, directory):
        self.directory = os.path.abspath(directory)

    def _new_rel(self, suffix=".s2"):
        return "segments/seg-%d-%s%s" % (time.time_ns(), uuid.uuid4().hex[:10], suffix)

    def _ensure_initialized(self):
        if os.path.exists(manifest_path(self.directory)):
            return
        segment.ensure_segment_dirs(self.directory)
        rel = self._new_rel()
        entry = segment.create_empty_segment(self.directory, rel, 2)
        manifest = initial_manifest(rel, entry["size"], entry["sha256"])
        save_manifest(self.directory, manifest)
        index.write_index(self.directory, manifest, {})

    def _active_entry(self, manifest):
        active = manifest.get("active_segment")
        for entry in manifest.get("segments", []):
            if entry.get("path") == active:
                return entry
        raise StoreError("active segment is not present in manifest")

    def _rollover(self, manifest):
        old = self._active_entry(manifest)
        old["sealed"] = True
        rel = self._new_rel()
        entry = segment.create_empty_segment(self.directory, rel, 2)
        manifest["segments"].append(entry)
        manifest["active_segment"] = rel
        manifest["generation"] = int(manifest.get("generation", 1)) + 1
        fault_point("after_rollover_before_manifest")
        save_manifest(self.directory, manifest)
        return entry

    def put(self, key, value):
        if not isinstance(key, str) or not isinstance(value, str):
            raise StoreError("key and value must be strings")
        with store_lock(self.directory):
            self._ensure_initialized()
            manifest = load_manifest(self.directory)
            if int(manifest.get("schema_version", 1)) != 2:
                raise StoreError("store schema is v1; run migrate first")

            active = self._active_entry(manifest)
            forced_rollover = os.environ.get("SEGSTORE_FAULT") == "after_rollover_before_manifest"
            rolled = False
            if forced_rollover or int(active.get("count", 0)) >= MAX_SEGMENT_RECORDS:
                active = self._rollover(manifest)
                rolled = True

            pre_generation = int(manifest.get("generation", 1))
            old_index = None if rolled else index.load_index(self.directory)
            can_update_index = (
                old_index is not None
                and int(old_index.get("manifest_generation", -1)) == pre_generation
            )

            seq = int(manifest.get("next_sequence", 1))
            frame = codec.encode_frame_v2(seq, key, value)
            abs_path = os.path.join(self.directory, active["path"])
            offset, new_end = segment.append_frame(abs_path, frame)

            count = int(active.get("count", 0)) + 1
            active["count"] = count
            active["size"] = new_end
            active["min_seq"] = seq if active.get("min_seq") is None else min(int(active["min_seq"]), seq)
            active["max_seq"] = seq if active.get("max_seq") is None else max(int(active["max_seq"]), seq)
            active["sha256"] = segment.sha256_file(abs_path)
            manifest["next_sequence"] = seq + 1
            manifest["generation"] = pre_generation + 1
            save_manifest(self.directory, manifest)

            fault_point("after_manifest_before_index")

            if can_update_index:
                entries = copy.deepcopy(old_index["entries"])
                entries[key] = {
                    "path": active["path"],
                    "offset": offset,
                    "seq": seq,
                }
                index.write_index(self.directory, manifest, entries)
            else:
                index.rebuild_index(self.directory, manifest)

            return {
                "ok": True,
                "key": key,
                "sequence": seq,
                "segment": active["path"],
                "offset": offset,
            }

    def get(self, key):
        with store_lock(self.directory):
            manifest = load_manifest(self.directory)
            idx = index.load_index(self.directory)
            if idx is None:
                raise StoreError("index is missing or corrupt; run repair")
            entry = idx.get("entries", {}).get(key)
            if entry is None:
                raise StoreError("key not found: %s" % key)
            rel = entry["path"]
            seg_entry = None
            for candidate in manifest.get("segments", []):
                if candidate.get("path") == rel:
                    seg_entry = candidate
                    break
            if seg_entry is None:
                raise StoreError("index points to a segment not present in manifest")
            version = seg_entry.get(
                "format_version", 1 if rel.endswith(".s1") else 2
            )
            abs_path = os.path.join(self.directory, rel)
            try:
                seq, key_bytes, value = codec.read_record_at(
                    abs_path, int(entry["offset"]), int(version)
                )
            except Exception as exc:
                raise StoreError("cannot read key %s: %s" % (key, exc)) from exc
            if key_bytes.decode("utf-8", errors="replace") != key:
                raise StoreError("index offset does not contain the requested key")
            return value.decode("utf-8")

    def stats(self):
        with store_lock(self.directory):
            manifest = load_manifest(self.directory)
            segments_out = []
            total = 0
            for entry in manifest.get("segments", []):
                count = int(entry.get("count", 0))
                total += count
                mn = entry.get("min_seq")
                mx = entry.get("max_seq")
                segments_out.append(
                    {
                        "path": entry.get("path"),
                        "sealed": bool(entry.get("sealed")),
                        "min_seq": mn,
                        "max_seq": mx,
                        "sequence_range": [mn, mx] if mn is not None and mx is not None else None,
                        "count": count,
                        "size": entry.get("size"),
                        "format_version": entry.get("format_version"),
                    }
                )
            return {
                "active_segment": manifest.get("active_segment"),
                "segments": segments_out,
                "record_count": total,
                "schema_version": int(manifest.get("schema_version", 1)),
                "generation": int(manifest.get("generation", 1)),
                "next_sequence": int(manifest.get("next_sequence", 1)),
                "quarantined_count": len(manifest.get("quarantined", [])),
            }

    def _range_for_entry(self, entry):
        mn = entry.get("min_seq")
        mx = entry.get("max_seq")
        if mn is None or mx is None:
            return None
        return [int(mn), int(mx)]

    def verify(self):
        with store_lock(self.directory):
            errors = []
            manifest = None
            try:
                manifest = load_manifest(self.directory)
            except StoreError as exc:
                errors.append(
                    {
                        "type": "manifest_error",
                        "path": manifest_path(self.directory),
                        "message": str(exc),
                        "first_bad_offset": 0,
                        "bad_offset": 0,
                    }
                )
                return {"ok": False, "errors": errors}

            schema = int(manifest.get("schema_version", 1))
            if schema not in (1, 2):
                errors.append(
                    {
                        "type": "manifest_error",
                        "path": manifest_path(self.directory),
                        "message": "unsupported schema_version %s" % schema,
                        "first_bad_offset": 0,
                        "bad_offset": 0,
                    }
                )

            for q in manifest.get("quarantined", []):
                rng = q.get("sequence_range") or q.get("affected_sequence_range")
                errors.append(
                    {
                        "type": "quarantine_loss",
                        "path": q.get("path"),
                        "segment_path": q.get("path"),
                        "quarantine_path": q.get("quarantine_path"),
                        "first_bad_offset": q.get("first_bad_offset", 0),
                        "bad_offset": q.get("first_bad_offset", 0),
                        "affected_sequence_range": rng,
                        "sequence_range": rng,
                        "reason": q.get("reason", "quarantined segment loss"),
                        "message": "quarantined segment represents a known data loss interval",
                    }
                )

            all_records = []
            seq_owner = {}
            for entry in manifest.get("segments", []):
                rel = entry.get("path")
                info = segment.inspect_entry(self.directory, entry)
                rng = self._range_for_entry(entry)
                if not info["ok"]:
                    err_seq = info.get("parse_error_sequence")
                    affected = [int(err_seq), int(err_seq)] if err_seq is not None else rng
                    err_obj = {
                        "type": "segment_corruption",
                        "path": rel,
                        "segment_path": rel,
                        "first_bad_offset": int(info.get("first_bad_offset") or 0),
                        "bad_offset": int(info.get("first_bad_offset") or 0),
                        "affected_sequence_range": affected,
                        "sequence_range": rng,
                        "reason": info.get("reason"),
                        "message": "segment %s failed verification: %s"
                        % (rel, info.get("reason")),
                    }
                    errors.append(err_obj)

                records = info.get("records") or []
                for rec in records:
                    seq = rec.get("seq")
                    if seq is None:
                        continue
                    seq = int(seq)
                    all_records.append((entry, rec))
                    owner = seq_owner.get(seq)
                    if owner is not None and owner != rel:
                        errors.append(
                            {
                                "type": "duplicate_sequence",
                                "path": rel,
                                "segment_path": rel,
                                "first_bad_offset": rec.get("offset", 0),
                                "bad_offset": rec.get("offset", 0),
                                "affected_sequence_range": [seq, seq],
                                "sequence_range": rng,
                                "message": "sequence %d appears in %s and %s"
                                % (seq, owner, rel),
                            }
                        )
                    else:
                        seq_owner[seq] = rel

            active = manifest.get("active_segment")
            active_found = False
            for entry in manifest.get("segments", []):
                if entry.get("path") == active:
                    active_found = True
                    if entry.get("sealed"):
                        errors.append(
                            {
                                "type": "manifest_error",
                                "path": active,
                                "segment_path": active,
                                "first_bad_offset": 0,
                                "bad_offset": 0,
                                "message": "active_segment is marked sealed",
                            }
                        )
                    break
            if not active_found:
                errors.append(
                    {
                        "type": "manifest_error",
                        "path": active,
                        "segment_path": active,
                        "first_bad_offset": 0,
                        "bad_offset": 0,
                        "message": "active_segment is missing from segments list",
                    }
                )

            max_seq = max(seq_owner.keys()) if seq_owner else 0
            if int(manifest.get("next_sequence", 1)) <= max_seq:
                errors.append(
                    {
                        "type": "sequence_error",
                        "path": manifest_path(self.directory),
                        "first_bad_offset": 0,
                        "bad_offset": 0,
                        "affected_sequence_range": [max_seq, max_seq],
                        "message": "next_sequence is not greater than the maximum stored sequence",
                    }
                )

            expected_entries = {}
            for entry, rec in all_records:
                try:
                    key = rec["key"].decode("utf-8")
                except UnicodeDecodeError:
                    errors.append(
                        {
                            "type": "key_encoding_error",
                            "path": entry.get("path"),
                            "segment_path": entry.get("path"),
                            "first_bad_offset": rec.get("offset", 0),
                            "bad_offset": rec.get("offset", 0),
                            "message": "non-UTF-8 key",
                        }
                    )
                    continue
                seq = int(rec["seq"])
                old = expected_entries.get(key)
                if old is None or seq > int(old["seq"]):
                    expected_entries[key] = {
                        "path": entry["path"],
                        "offset": int(rec["offset"]),
                        "seq": seq,
                    }

            consistent, why = index.index_is_consistent(
                self.directory, manifest, expected_entries
            )
            if not consistent:
                errors.append(
                    {
                        "type": "index_inconsistency",
                        "path": "index.json",
                        "segment_path": None,
                        "first_bad_offset": 0,
                        "bad_offset": 0,
                        "message": why,
                    }
                )

            return {
                "ok": len(errors) == 0,
                "schema_version": schema,
                "errors": errors,
                "error_count": len(errors),
            }

    def recover(self):
        with store_lock(self.directory):
            manifest = load_manifest(self.directory)
            removed = recovery.cleanup_orphans(self.directory, manifest)
            trunc = recovery.truncate_active_tail(self.directory, manifest)

            # Converge manifest next_sequence defensively, but never renumber records.
            max_seq = 0
            parse_errors = []
            for entry in manifest.get("segments", []):
                records, err, _, _ = segment.scan_entry(self.directory, entry)
                if err is not None:
                    parse_errors.append(
                        {"path": entry.get("path"), "error": err}
                    )
                    continue
                for rec in records or []:
                    if rec.get("seq") is not None:
                        max_seq = max(max_seq, int(rec["seq"]))
            manifest_changed = False
            if int(manifest.get("next_sequence", 1)) <= max_seq:
                manifest["next_sequence"] = max_seq + 1
                manifest_changed = True
            if manifest_changed:
                manifest["generation"] = int(manifest.get("generation", 1)) + 1
                save_manifest(self.directory, manifest)

            index_rebuilt = False
            if not parse_errors:
                index.rebuild_index(self.directory, manifest)
                index_rebuilt = True

            ok = not parse_errors
            result = {
                "ok": ok,
                "removed_orphans": removed,
                "truncated_bytes": int(trunc.get("truncated_bytes", 0)),
                "manifest_converged": manifest_changed,
                "index_rebuilt": index_rebuilt,
                "errors": parse_errors,
            }
            return result

    def _validate_replica_segment(self, replica_dir, main_entry):
        replica_dir = os.path.abspath(replica_dir)
        try:
            replica_manifest = load_manifest(replica_dir)
        except StoreError:
            return None, "replica manifest unavailable"
        rel = main_entry["path"]
        rep_entry = None
        for entry in replica_manifest.get("segments", []):
            if entry.get("path") == rel:
                rep_entry = entry
                break
        if rep_entry is None:
            return None, "corresponding segment missing in replica"
        for field in ("count", "min_seq", "max_seq", "format_version"):
            if main_entry.get(field) != rep_entry.get(field):
                return None, "replica metadata mismatch for %s" % field

        rep_path = os.path.join(replica_dir, rel)
        try:
            with open(rep_path, "rb") as fh:
                data = fh.read()
        except FileNotFoundError:
            return None, "replica segment file missing"

        version = int(rep_entry.get("format_version", 1 if rel.endswith(".s1") else 2))
        base_seq = rep_entry.get("min_seq") if version == 1 else None
        records, err = codec.scan_bytes(data, expected_version=version, base_seq=base_seq)
        if err is not None:
            return None, "replica segment failed CRC/frame validation: %s" % err.get("reason")
        digest = sha256_bytes(data)
        if len(data) != int(rep_entry.get("size", -1)):
            return None, "replica segment size mismatch"
        if digest != rep_entry.get("sha256"):
            return None, "replica segment digest mismatch"
        if len(records) != int(rep_entry.get("count", -1)):
            return None, "replica segment record count mismatch"
        seqs = [r["seq"] for r in records if r.get("seq") is not None]
        actual_min = min(seqs) if seqs else None
        actual_max = max(seqs) if seqs else None
        if actual_min != rep_entry.get("min_seq") or actual_max != rep_entry.get("max_seq"):
            return None, "replica segment sequence range mismatch"
        return (data, rep_entry), None

    def _quarantine_segment(self, manifest, entry, reason, first_bad_offset):
        rel = entry["path"]
        src = os.path.join(self.directory, rel)
        token = "%d-%s" % (time.time_ns(), uuid.uuid4().hex[:8])
        quarantine_dir = os.path.join(self.directory, "quarantine")
        os.makedirs(quarantine_dir, exist_ok=True)
        dst_rel = "quarantine/%s.%s.bad" % (os.path.basename(rel), token)
        dst = os.path.join(self.directory, dst_rel)
        moved = False
        try:
            os.replace(src, dst)
            moved = True
            fsync_dir(quarantine_dir)
            fsync_dir(os.path.dirname(src))
        except FileNotFoundError:
            moved = False

        rng = self._range_for_entry(entry)
        report = {
            "path": rel,
            "quarantine_path": dst_rel,
            "moved": moved,
            "sequence_range": rng,
            "affected_sequence_range": rng,
            "count": int(entry.get("count", 0)),
            "reason": reason,
            "first_bad_offset": int(first_bad_offset or 0),
            "bad_offset": int(first_bad_offset or 0),
            "time": time.time(),
        }
        report_rel = "quarantine/report-%s.json" % token
        atomic_write_json(os.path.join(self.directory, report_rel), report)
        report["quarantine_path"] = dst_rel
        report["report_path"] = report_rel

        manifest["segments"] = [
            e for e in manifest.get("segments", []) if e.get("path") != rel
        ]
        qlist = manifest.setdefault("quarantined", [])
        qlist.append(
            {
                "path": rel,
                "quarantine_path": dst_rel,
                "report_path": report_rel,
                "sequence_range": rng,
                "affected_sequence_range": rng,
                "count": int(entry.get("count", 0)),
                "reason": reason,
                "first_bad_offset": int(first_bad_offset or 0),
                "time": time.time(),
            }
        )
        if manifest.get("active_segment") == rel:
            manifest["active_segment"] = None
        return report

    def repair(self, replica=None):
        with store_lock(self.directory):
            manifest = load_manifest(self.directory)
            removed_orphans = recovery.cleanup_orphans(self.directory, manifest)
            changed = False
            repaired = []
            quarantined = []

            for entry in list(manifest.get("segments", [])):
                info = segment.inspect_entry(self.directory, entry)
                if info["ok"]:
                    continue
                reason = info.get("reason") or "segment corruption"
                first_bad = int(info.get("first_bad_offset") or 0)
                if replica:
                    validated, replica_error = self._validate_replica_segment(
                        replica, entry
                    )
                    if validated is not None:
                        data, rep_entry = validated
                        target = os.path.join(self.directory, entry["path"])
                        atomic_write_bytes(target, data)
                        entry["size"] = int(rep_entry["size"])
                        entry["sha256"] = rep_entry["sha256"]
                        entry["count"] = int(rep_entry["count"])
                        entry["min_seq"] = rep_entry.get("min_seq")
                        entry["max_seq"] = rep_entry.get("max_seq")
                        repaired.append(
                            {
                                "path": entry["path"],
                                "from_replica": replica,
                                "sha256": entry["sha256"],
                            }
                        )
                        changed = True
                        continue
                    reason = "%s; replica rejected: %s" % (reason, replica_error)
                qreport = self._quarantine_segment(
                    manifest, entry, reason, first_bad
                )
                quarantined.append(qreport)
                changed = True

            # Ensure a healthy active segment always exists after quarantine.
            active = manifest.get("active_segment")
            active_present = any(
                e.get("path") == active for e in manifest.get("segments", [])
            )
            if not active or not active_present:
                version = 2 if int(manifest.get("schema_version", 1)) == 2 else 1
                rel = self._new_rel(".s2" if version == 2 else ".s1")
                new_entry = segment.create_empty_segment(
                    self.directory, rel, version
                )
                manifest["segments"].append(new_entry)
                manifest["active_segment"] = rel
                changed = True

            if changed:
                manifest["generation"] = int(manifest.get("generation", 1)) + 1
                save_manifest(self.directory, manifest)

            index.rebuild_index(self.directory, manifest)
            return {
                "ok": True,
                "repaired_segments": repaired,
                "quarantined_segments": quarantined,
                "removed_orphans": removed_orphans,
                "manifest_changed": changed,
                "index_rebuilt": True,
            }

    def compact(self):
        with store_lock(self.directory):
            manifest = load_manifest(self.directory)
            if int(manifest.get("schema_version", 1)) != 2:
                raise StoreError("compact requires schema v2; run migrate first")

            latest = {}
            for entry in manifest.get("segments", []):
                records, err, _, _ = segment.scan_entry(self.directory, entry)
                if err is not None:
                    raise StoreError(
                        "cannot compact corrupt segment %s: %s at %s; run repair first"
                        % (entry.get("path"), err.get("reason"), err.get("offset"))
                    )
                for rec in records or []:
                    seq = int(rec["seq"])
                    key = rec["key"]
                    old = latest.get(key)
                    if old is None or seq > int(old[0]):
                        latest[key] = (seq, key, rec["value"])

            ordered = sorted(latest.values(), key=lambda item: (item[0], item[1]))
            new_entries = []
            for start in range(0, len(ordered), MAX_SEGMENT_RECORDS):
                chunk = ordered[start:start + MAX_SEGMENT_RECORDS]
                rel = self._new_rel()
                new_entries.append(
                    segment.write_v2_segment(self.directory, rel, chunk)
                )

            active_rel = self._new_rel()
            active_entry = segment.create_empty_segment(
                self.directory, active_rel, 2
            )
            new_entries.append(active_entry)
            fsync_dir(os.path.join(self.directory, "segments"))

            fault_point("after_compact_segment_before_manifest")

            old_paths = [e.get("path") for e in manifest.get("segments", [])]
            new_manifest = copy.deepcopy(manifest)
            new_manifest["schema_version"] = 2
            new_manifest["segments"] = new_entries
            new_manifest["active_segment"] = active_rel
            new_manifest["generation"] = int(manifest.get("generation", 1)) + 1
            save_manifest(self.directory, new_manifest)

            fault_point("after_manifest_before_index")

            index.rebuild_index(self.directory, new_manifest)
            new_paths = {e["path"] for e in new_entries}
            for rel in old_paths:
                if rel not in new_paths:
                    segment.remove_segment_file(self.directory, rel)
            fsync_dir(os.path.join(self.directory, "segments"))
            return {
                "ok": True,
                "new_generation": int(new_manifest["generation"]),
                "new_segments": [e["path"] for e in new_entries],
                "old_segments_removed": [p for p in old_paths if p not in new_paths],
            }

    def migrate(self):
        with store_lock(self.directory):
            manifest = load_manifest(self.directory)
            schema = int(manifest.get("schema_version", 1))
            if schema == 2:
                return {
                    "ok": True,
                    "migrated": False,
                    "schema_version": 2,
                    "reason": "already v2",
                }
            if schema != 1:
                raise StoreError("unsupported schema version %s" % schema)

            all_records = []
            fallback_seq = 1
            for entry in manifest.get("segments", []):
                version = int(entry.get("format_version", 1))
                if version != 1:
                    raise StoreError("schema v1 manifest contains non-v1 segment")
                records, err, _, _ = segment.scan_entry(self.directory, entry)
                if err is not None:
                    raise StoreError(
                        "cannot migrate corrupt v1 segment %s: %s"
                        % (entry.get("path"), err.get("reason"))
                    )
                for rec in records or []:
                    seq = rec.get("seq")
                    if seq is None:
                        seq = fallback_seq
                    seq = int(seq)
                    fallback_seq = max(fallback_seq + 1, seq + 1)
                    all_records.append((seq, rec["key"], rec["value"]))

            ordered = sorted(all_records, key=lambda item: item[0])
            new_entries = []
            for start in range(0, len(ordered), MAX_SEGMENT_RECORDS):
                chunk = ordered[start:start + MAX_SEGMENT_RECORDS]
                rel = self._new_rel()
                new_entries.append(
                    segment.write_v2_segment(self.directory, rel, chunk)
                )
            active_rel = self._new_rel()
            new_entries.append(
                segment.create_empty_segment(self.directory, active_rel, 2)
            )
            fsync_dir(os.path.join(self.directory, "segments"))

            old_paths = [e.get("path") for e in manifest.get("segments", [])]
            max_seq = max([r[0] for r in ordered], default=0)
            next_seq = max(int(manifest.get("next_sequence", 1)), max_seq + 1)
            new_manifest = {
                "schema_version": 2,
                "generation": int(manifest.get("generation", 1)) + 1,
                "next_sequence": next_seq,
                "active_segment": active_rel,
                "segments": new_entries,
                "quarantined": copy.deepcopy(manifest.get("quarantined", [])),
            }
            save_manifest(self.directory, new_manifest)
            fault_point("after_manifest_before_index")
            index.rebuild_index(self.directory, new_manifest)

            new_paths = {e["path"] for e in new_entries}
            for rel in old_paths:
                if rel not in new_paths:
                    segment.remove_segment_file(self.directory, rel)
            fsync_dir(os.path.join(self.directory, "segments"))
            return {
                "ok": True,
                "migrated": True,
                "schema_version": 2,
                "records": len(ordered),
                "next_sequence": next_seq,
            }
