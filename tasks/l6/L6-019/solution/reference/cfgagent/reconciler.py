import os
import subprocess
import uuid
from pathlib import Path

from .bundle import BundleError, peek_version, validate_bundle
from .incident import record_incident
from .store import (
    clear_journal,
    ensure_snapshot,
    get_raw_schema,
    load_state,
    migrate_state_file,
    read_journal,
    save_state,
    snapshot_path,
    write_journal,
)
from .util import (
    copy_files_to_dir,
    directory_digest,
    files_digest,
    fsync_dir,
    remove_path,
    scan_dir,
    state_lock,
)


def _exists_any(path):
    return os.path.lexists(str(path))


def _active_map_digest(active):
    files = scan_dir(active)
    if files is None:
        return None, "missing"
    return files, files_digest(files)


def _maps_equal(actual, expected):
    if actual is None:
        actual = {}
    if expected is None:
        expected = {}
    return actual == expected


def _is_drift(active_map, state):
    current_version = state.get("current_version")
    expected = state.get("current_files") or {}
    if current_version is None:
        return bool(active_map)
    if active_map is None:
        return True
    return active_map != expected


def _threshold():
    try:
        value = int(os.environ.get("CFGAGENT_QUARANTINE_THRESHOLD", "2"))
        return value if value >= 1 else 2
    except Exception:
        return 2


def _txn_paths(active, txn_id):
    active = Path(active)
    parent = active.parent
    prefix = "." + active.name + ".cfgagent-"
    return (
        parent / (prefix + "stage-" + txn_id),
        parent / (prefix + "old-" + txn_id),
        parent / (prefix + "rollback-" + txn_id),
        parent / (prefix + "failed-" + txn_id),
    )


def _maybe_fault(name):
    if os.environ.get("CFGAGENT_FAULT") == name:
        os._exit(70)


def _cleanup_orphans(state_dir, active):
    active = Path(active)
    parent = active.parent
    prefix = "." + active.name + ".cfgagent-"
    if parent.exists():
        for child in list(parent.iterdir()):
            if child.name.startswith(prefix):
                remove_path(child)
    root = Path(state_dir) / "lkg"
    if root.exists():
        for child in list(root.iterdir()):
            if child.name.startswith(".tmp-"):
                remove_path(child)


def _cleanup_txn(state_dir, active, journal):
    for key in ("stage", "backup", "rollback_stage", "failed_backup"):
        val = journal.get(key)
        if val:
            remove_path(Path(val))
    clear_journal(state_dir)
    fsync_dir(Path(active).parent)


def _restore_from_directory(state_dir, active, journal, source_root, files):
    active = Path(active)
    parent = active.parent
    parent.mkdir(parents=True, exist_ok=True)
    stage = Path(journal["rollback_stage"])
    failed = Path(journal["failed_backup"])
    remove_path(stage)
    remove_path(failed)
    copy_files_to_dir(source_root, files, stage)
    if _exists_any(active):
        os.replace(str(active), str(failed))
    os.replace(str(stage), str(active))
    fsync_dir(parent)


def _restore_from_backup(state_dir, active, journal):
    active = Path(active)
    parent = active.parent
    backup = Path(journal["backup"])
    failed = Path(journal["failed_backup"])
    remove_path(failed)
    if _exists_any(active):
        os.replace(str(active), str(failed))
    if _exists_any(backup):
        os.replace(str(backup), str(active))
    else:
        active.mkdir(parents=True, exist_ok=True)
    fsync_dir(parent)


def _perform_rollback(state_dir, active, journal, inject=False):
    active = Path(active)
    rb_files = journal.get("rollback_files") or {}
    snap_digest = journal.get("rollback_snapshot_digest")
    restored = False
    if snap_digest:
        snap = snapshot_path(state_dir, snap_digest)
        if snap.exists() and scan_dir(snap) == rb_files:
            _restore_from_directory(state_dir, active, journal, snap, rb_files)
            restored = True
    if not restored:
        backup = Path(journal.get("backup", ""))
        if journal.get("backup") and _exists_any(backup):
            _restore_from_backup(state_dir, active, journal)
            restored = True
    if not restored:
        failed = Path(journal["failed_backup"])
        remove_path(failed)
        if _exists_any(active):
            os.replace(str(active), str(failed))
        active.mkdir(parents=True, exist_ok=True)
        fsync_dir(active.parent)
    if inject:
        _maybe_fault("after_rollback_copy_before_journal")


def _finalize_health_failure(state_dir, journal):
    state = load_state(state_dir)
    txn = journal["txn_id"]
    version = journal["version"]
    processed = list(state.get("processed_txns") or [])
    if txn not in processed:
        counts = dict(state.get("failure_counts") or {})
        counts[version] = int(counts.get(version, 0)) + 1
        quarantined = list(state.get("quarantined_versions") or [])
        if counts[version] >= _threshold() and version not in quarantined:
            quarantined.append(version)
            quarantined.sort()
        processed.append(txn)
        if len(processed) > 200:
            processed = processed[-200:]
        state["failure_counts"] = counts
        state["quarantined_versions"] = sorted(set(quarantined))
        state["processed_txns"] = processed
        save_state(state_dir, state)
    record_incident(
        state_dir,
        version=version,
        stage="healthcheck",
        reason=journal.get("health_reason", "healthcheck_failed"),
        rollback_target=journal.get("rollback_version"),
        before_digest=journal.get("candidate_digest"),
        after_digest=journal.get("rollback_digest"),
        dedupe_id=txn,
    )


def _recover_pending(state_dir, active):
    state_dir = Path(state_dir)
    active = Path(active)
    journal = read_journal(state_dir)
    if not journal:
        _cleanup_orphans(state_dir, active)
        return

    state = load_state(state_dir)
    active_map, active_dig = _active_map_digest(active)

    if (
        state.get("current_version") == journal.get("version")
        and state.get("current_digest") == journal.get("candidate_digest")
    ):
        candidate_files = journal.get("candidate_files") or {}
        if not _maps_equal(active_map, candidate_files):
            digest = journal.get("candidate_digest")
            snap = snapshot_path(state_dir, digest)
            if snap.exists() and scan_dir(snap) == candidate_files:
                _restore_from_directory(state_dir, active, journal, snap, candidate_files)
                record_incident(
                    state_dir,
                    version=journal.get("version"),
                    stage="crash_recovery",
                    reason="post_commit_active_repair",
                    rollback_target=journal.get("version"),
                    before_digest=active_dig,
                    after_digest=digest,
                    dedupe_id=journal.get("txn_id"),
                )
        _cleanup_txn(state_dir, active, journal)
        return

    rollback_files = journal.get("rollback_files") or {}
    if not _maps_equal(active_map, rollback_files):
        before_dig = active_dig
        _perform_rollback(state_dir, active, journal, inject=False)
        after_files, after_dig = _active_map_digest(active)
    else:
        before_dig = active_dig
        after_files, after_dig = active_map, active_dig

    if journal.get("health_failed"):
        _finalize_health_failure(state_dir, journal)
    else:
        record_incident(
            state_dir,
            version=journal.get("version"),
            stage="crash_recovery",
            reason="uncommitted_transaction",
            rollback_target=journal.get("rollback_version"),
            before_digest=before_dig,
            after_digest=after_dig,
            dedupe_id=journal.get("txn_id"),
        )
    _cleanup_txn(state_dir, active, journal)


def recover_pending(state_dir, active):
    state_dir = Path(state_dir)
    active = Path(active)
    state_dir.mkdir(parents=True, exist_ok=True)
    with state_lock(state_dir):
        _recover_pending(state_dir, active)


def _run_healthcheck(command, active):
    timeout = float(os.environ.get("CFGAGENT_HEALTH_TIMEOUT", "60"))
    try:
        proc = subprocess.run(command, shell=True, cwd=str(active), timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "healthcheck_timeout"
    except Exception as exc:
        return False, "healthcheck_error:%s" % exc
    if proc.returncode != 0:
        return False, "healthcheck_exit_%d" % proc.returncode
    return True, "ok"


def apply_package(state_dir, active, package_dir, healthcheck):
    state_dir = Path(state_dir)
    active = Path(active)
    state_dir.mkdir(parents=True, exist_ok=True)
    with state_lock(state_dir):
        _recover_pending(state_dir, active)
        if get_raw_schema(state_dir) != 2:
            migrate_state_file(state_dir)
        state = load_state(state_dir)
        active_map, before_dig = _active_map_digest(active)

        try:
            bundle = validate_bundle(package_dir)
        except BundleError as exc:
            version = peek_version(package_dir)
            record_incident(
                state_dir,
                version=version,
                stage="bundle_validation",
                reason=str(exc),
                rollback_target=state.get("lkg_version"),
                before_digest=before_dig,
                after_digest=before_dig,
            )
            return 1, {"ok": False, "error": str(exc), "stage": "bundle_validation"}

        version = bundle.version
        if version in (state.get("quarantined_versions") or []):
            record_incident(
                state_dir,
                version=version,
                stage="quarantine",
                reason="version_quarantined",
                rollback_target=state.get("lkg_version"),
                before_digest=before_dig,
                after_digest=before_dig,
            )
            return 1, {"ok": False, "error": "version quarantined", "version": version}

        txn_id = uuid.uuid4().hex
        stage, backup, rollback_stage, failed_backup = _txn_paths(active, txn_id)
        remove_path(stage)
        remove_path(backup)
        remove_path(rollback_stage)
        remove_path(failed_backup)
        active.parent.mkdir(parents=True, exist_ok=True)
        copy_files_to_dir(bundle.source_dir, bundle.files, stage)
        _maybe_fault("after_stage")

        lkg_digest = state.get("lkg_digest")
        lkg_files = state.get("lkg_files") or {}
        snapshot_ok = False
        if lkg_digest:
            snap = snapshot_path(state_dir, lkg_digest)
            snapshot_ok = snap.exists() and scan_dir(snap) == lkg_files

        if snapshot_ok:
            rollback_snapshot_digest = lkg_digest
            rollback_files = lkg_files
            rollback_digest = lkg_digest
            rollback_version = state.get("lkg_version")
            rollback_source = "snapshot"
        elif active_map is not None:
            rollback_snapshot_digest = None
            rollback_files = active_map
            rollback_digest = before_dig
            rollback_version = state.get("lkg_version") or state.get("current_version")
            rollback_source = "backup"
        else:
            rollback_snapshot_digest = None
            rollback_files = {}
            rollback_digest = "missing"
            rollback_version = state.get("lkg_version")
            rollback_source = "backup"

        journal = {
            "txn_id": txn_id,
            "operation": "apply",
            "phase": "prepared",
            "version": version,
            "candidate_digest": bundle.digest,
            "candidate_files": bundle.files,
            "rollback_version": rollback_version,
            "rollback_digest": rollback_digest,
            "rollback_files": rollback_files,
            "rollback_snapshot_digest": rollback_snapshot_digest,
            "rollback_source": rollback_source,
            "before_digest": before_dig,
            "stage": str(stage),
            "backup": str(backup),
            "rollback_stage": str(rollback_stage),
            "failed_backup": str(failed_backup),
        }
        write_journal(state_dir, journal)

        if _exists_any(active):
            os.replace(str(active), str(backup))
        os.replace(str(stage), str(active))
        fsync_dir(active.parent)
        _maybe_fault("after_swap_before_journal")
        journal["phase"] = "swapped"
        write_journal(state_dir, journal)

        healthy, reason = _run_healthcheck(healthcheck, active)
        if healthy:
            post_map = scan_dir(active)
            if post_map != bundle.files:
                healthy = False
                reason = "active_changed_by_healthcheck"

        if not healthy:
            journal["phase"] = "rollback"
            journal["health_failed"] = True
            journal["health_reason"] = reason
            write_journal(state_dir, journal)
            _perform_rollback(state_dir, active, journal, inject=True)
            _finalize_health_failure(state_dir, journal)
            _cleanup_txn(state_dir, active, journal)
            return 1, {
                "ok": False,
                "error": "healthcheck failed",
                "reason": reason,
                "version": version,
                "rolled_back_to": journal.get("rollback_version"),
            }

        ensure_snapshot(state_dir, bundle.digest, bundle.files, active)
        state = load_state(state_dir)
        state["current_version"] = version
        state["current_digest"] = bundle.digest
        state["current_files"] = bundle.files
        state["lkg_version"] = version
        state["lkg_digest"] = bundle.digest
        state["lkg_files"] = bundle.files
        counts = dict(state.get("failure_counts") or {})
        counts.pop(version, None)
        state["failure_counts"] = counts
        state["generation"] = int(state.get("generation", 0)) + 1
        history = list(state.get("history") or [])
        history.append({"version": version, "digest": bundle.digest, "operation": "apply"})
        state["history"] = history
        save_state(state_dir, state)
        _cleanup_txn(state_dir, active, journal)
        return 0, {"ok": True, "version": version, "digest": bundle.digest}


def repair_active(state_dir, active):
    state_dir = Path(state_dir)
    active = Path(active)
    state_dir.mkdir(parents=True, exist_ok=True)
    with state_lock(state_dir):
        _recover_pending(state_dir, active)
        if get_raw_schema(state_dir) != 2:
            migrate_state_file(state_dir)
        state = load_state(state_dir)
        active_map, before_dig = _active_map_digest(active)
        if not _is_drift(active_map, state):
            return 0, {"ok": True, "drift": False}

        lkg_version = state.get("lkg_version")
        lkg_digest = state.get("lkg_digest")
        lkg_files = state.get("lkg_files") or {}
        if not lkg_version or not lkg_digest:
            record_incident(
                state_dir,
                version=state.get("current_version"),
                stage="drift_repair",
                reason="no_lkg_available",
                rollback_target=None,
                before_digest=before_dig,
                after_digest=before_dig,
            )
            return 1, {"ok": False, "error": "no LKG available"}

        snap = snapshot_path(state_dir, lkg_digest)
        if not snap.exists() or scan_dir(snap) != lkg_files:
            record_incident(
                state_dir,
                version=lkg_version,
                stage="drift_repair",
                reason="lkg_snapshot_missing_or_corrupt",
                rollback_target=lkg_version,
                before_digest=before_dig,
                after_digest=before_dig,
            )
            return 1, {"ok": False, "error": "LKG snapshot unavailable"}

        txn_id = uuid.uuid4().hex
        stage, backup, _, _ = _txn_paths(active, txn_id)
        remove_path(stage)
        remove_path(backup)
        copy_files_to_dir(snap, lkg_files, stage)
        if _exists_any(active):
            os.replace(str(active), str(backup))
        os.replace(str(stage), str(active))
        fsync_dir(active.parent)
        remove_path(backup)

        if state.get("current_version") != lkg_version or state.get("current_files") != lkg_files:
            state["current_version"] = lkg_version
            state["current_digest"] = lkg_digest
            state["current_files"] = lkg_files
            save_state(state_dir, state)

        record_incident(
            state_dir,
            version=lkg_version,
            stage="drift_repair",
            reason="active_drift",
            rollback_target=lkg_version,
            before_digest=before_dig,
            after_digest=lkg_digest,
            dedupe_id=txn_id,
        )
        return 0, {"ok": True, "drift": False, "restored_version": lkg_version}


def inspect_active(state_dir, active):
    state_dir = Path(state_dir)
    active = Path(active)
    state_dir.mkdir(parents=True, exist_ok=True)
    with state_lock(state_dir):
        _recover_pending(state_dir, active)
        state = load_state(state_dir)
        active_map, _ = _active_map_digest(active)
        return {
            "state_schema": get_raw_schema(state_dir),
            "current_version": state.get("current_version"),
            "lkg_version": state.get("lkg_version"),
            "drift": _is_drift(active_map, state),
            "quarantined_versions": sorted(state.get("quarantined_versions") or []),
            "history": list(state.get("history") or []),
        }


def migrate_state(state_dir):
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    with state_lock(state_dir):
        migrated = migrate_state_file(state_dir)
        state = load_state(state_dir)
        return {
            "ok": True,
            "migrated": migrated,
            "state_schema": get_raw_schema(state_dir),
            "current_version": state.get("current_version"),
            "lkg_version": state.get("lkg_version"),
        }
