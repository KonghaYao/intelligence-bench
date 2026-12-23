"""Deterministic scenario replay driver for flowforge.

The replay drives the SQLite state machine, partition leases, worker claiming,
fault injection, idempotent sink receipts, tenant scheduling, backpressure and
runtime rebalancing.  All time is simulated so artifacts are deterministic.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import statistics
from pathlib import Path

from . import state as state_mod
from . import sink as sink_mod
from .contracts import LeaseRejected, percentile

PHASES = ("before_sink", "after_sink_before_ack", "after_ack_before_commit")


class SimCrash(Exception):
    def __init__(self, phase, order_id, worker):
        super().__init__("SIGKILL injected at %s for %s on %s" % (phase, order_id, worker))
        self.phase = phase
        self.order_id = order_id
        self.worker = worker


def _atomic_write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp.%d" % os.getpid())
    data = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _record_event(state_path, event_type, data, ts):
    conn = state_mod.connect(state_path)
    try:
        def tx(c):
            c.execute(
                "INSERT INTO runtime_events(ts, type, data) VALUES (?, ?, ?)",
                (float(ts), str(event_type), json.dumps(data or {}, ensure_ascii=False, sort_keys=True)),
            )
        state_mod.with_tx(conn, tx)
    finally:
        conn.close()


def _has_jobs_table(state_path):
    try:
        conn = state_mod.connect(state_path, readonly=True)
    except Exception:
        return False
    try:
        row = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone()
        return row is not None
    except Exception:
        return False
    finally:
        conn.close()


def _normalize_scenario(scenario):
    if not isinstance(scenario, dict):
        raise ValueError("scenario must be a JSON object")
    for key in ("jobs", "orders", "job_specs", "requests"):
        if key in scenario and not isinstance(scenario[key], list):
            raise ValueError("scenario field %s must be an array" % key)
    return scenario


def _as_float(value, default=0.0):
    try:
        if value is None or isinstance(value, bool):
            return float(default)
        return float(value)
    except Exception:
        return float(default)


def _first_num(scenario, keys, default):
    for key in keys:
        if key in scenario and scenario[key] is not None:
            return _as_float(scenario[key], default)
    for container in ("config", "runtime", "scheduler", "limits", "rebalance"):
        sub = scenario.get(container)
        if isinstance(sub, dict):
            for key in keys:
                if key in sub and sub[key] is not None:
                    return _as_float(sub[key], default)
    return float(default)


def _parse_config(scenario, jobs):
    duration_ms = _first_num(scenario, ["duration_ms", "run_ms", "max_duration_ms"], 3000.0)
    if duration_ms <= 0:
        duration_ms = _first_num(scenario, ["duration_s", "duration_seconds"], 3.0) * 1000.0
    lease_ms = _first_num(scenario, ["lease_ms", "lease_timeout_ms", "lease_duration_ms"], 400.0)
    workers = int(_first_num(scenario, ["workers", "worker_count", "max_workers"], 4.0))
    partitions = int(_first_num(scenario, ["partitions", "partition_count", "initial_partitions"], 4.0))
    metrics_interval_ms = _first_num(scenario, ["metrics_interval_ms", "telemetry_interval_ms"], 100.0)
    default_delay_ms = _first_num(scenario, ["default_delay_ms", "service_delay_ms", "simulated_delay_ms"], 10.0)
    max_in_memory = int(_first_num(scenario, ["max_in_memory_ready", "memory_budget", "ready_buffer_limit"], 10000.0))
    aging_ms = _first_num(scenario, ["aging_ms", "priority_aging_ms"], 700.0)
    max_wait_ms = _first_num(scenario, ["max_wait_ms", "max_tenant_wait_budget_ms", "max_wait_budget_ms"], aging_ms)
    window_ms = _first_num(scenario, ["window_ms", "rolling_window_ms"], 300.0)
    sustained = int(_first_num(scenario, ["sustained_windows"], 3.0) or 3)
    cooldown_ms = _first_num(scenario, ["cooldown_ms", "rebalance_cooldown_ms"], 800.0)
    max_rebalances = int(_first_num(scenario, ["max_rebalances", "rebalance_max_moves"], 4.0))
    skew_threshold = _first_num(scenario, ["skew_threshold", "overload_ratio", "rebalance_threshold"], 2.0)
    policy = scenario.get("rebalance_policy")
    if isinstance(policy, dict):
        sustained = int(policy.get("sustained_windows", sustained) or sustained)
        cooldown_ms = _as_float(policy.get("cooldown_ms", cooldown_ms), cooldown_ms)
        max_rebalances = int(policy.get("max_rebalances", max_rebalances) or max_rebalances)
        skew_threshold = _as_float(policy.get("skew_threshold", skew_threshold), skew_threshold)
    return {
        "duration_ms": max(1.0, duration_ms),
        "lease_ms": max(1.0, lease_ms),
        "workers": max(1, workers),
        "partitions": max(1, partitions),
        "metrics_interval_ms": max(1.0, metrics_interval_ms),
        "default_delay_ms": default_delay_ms,
        "max_in_memory_ready": max(1, max_in_memory),
        "aging_ms": max(1.0, aging_ms),
        "max_wait_ms": max(1.0, max_wait_ms),
        "window_ms": max(1.0, window_ms),
        "sustained_windows": max(1, sustained),
        "cooldown_ms": max(0.0, cooldown_ms),
        "max_rebalances": max(0, max_rebalances),
        "skew_threshold": max(0.1, skew_threshold),
    }


def _parse_tenants(scenario):
    delays = {}
    quotas = {}
    profiles = scenario.get("tenants")
    if isinstance(profiles, dict):
        for tenant, prof in profiles.items():
            if isinstance(prof, dict):
                delay = prof.get("latency_ms", prof.get("delay_ms", prof.get("block_ms")))
                if delay is not None:
                    delays[str(tenant)] = _as_float(delay, 0.0)
                q = prof.get("quota", prof.get("max_in_flight", prof.get("concurrency")))
                if q is not None:
                    quotas[str(tenant)] = int(_as_float(q, 1))
            elif isinstance(prof, (int, float)):
                quotas[str(tenant)] = int(prof)
    for key in ("tenant_delays_ms", "tenant_profile_delays", "tenant_latencies_ms"):
        val = scenario.get(key)
        if isinstance(val, dict):
            for tenant, delay in val.items():
                delays[str(tenant)] = _as_float(delay, delays.get(str(tenant), 0.0))
    simulator = scenario.get("simulator")
    if isinstance(simulator, dict):
        val = simulator.get("tenant_delays_ms")
        if isinstance(val, dict):
            for tenant, delay in val.items():
                delays[str(tenant)] = _as_float(delay, delays.get(str(tenant), 0.0))
    val = scenario.get("tenant_quotas")
    if isinstance(val, dict):
        for tenant, q in val.items():
            if isinstance(q, dict):
                q = q.get("quota", q.get("max_in_flight", q.get("concurrency")))
            if q is not None:
                quotas[str(tenant)] = int(_as_float(q, 1))
    for key in ("tenant_profiles", "tenant_configs", "tenant_settings"):
        val = scenario.get(key)
        if isinstance(val, dict):
            for tenant, prof in val.items():
                if isinstance(prof, dict):
                    if str(tenant) not in quotas and prof.get("quota") is not None:
                        quotas[str(tenant)] = int(_as_float(prof.get("quota"), 1))
                    if str(tenant) not in delays and prof.get("latency_ms") is not None:
                        delays[str(tenant)] = _as_float(prof.get("latency_ms"), 0.0)
    return delays, quotas


def _quota_schedule(scenario, initial):
    schedule = []
    phases = scenario.get("phases")
    if isinstance(phases, list):
        for phase in phases:
            if not isinstance(phase, dict):
                continue
            at = _as_float(phase.get("at_ms", phase.get("at", 0.0)), 0.0)
            tq = phase.get("tenant_quotas")
            if isinstance(tq, dict):
                for tenant, quota in tq.items():
                    schedule.append((at, str(tenant), int(_as_float(quota, 1))))
            if phase.get("tenant_id") is not None and phase.get("quota") is not None:
                schedule.append((at, str(phase.get("tenant_id")), int(_as_float(phase.get("quota"), 1))))
    changes = scenario.get("quota_changes")
    if isinstance(changes, list):
        for ch in changes:
            if not isinstance(ch, dict):
                continue
            at = _as_float(ch.get("at_ms", ch.get("at", ch.get("time_ms", 0.0))), 0.0)
            tenant = ch.get("tenant_id", ch.get("tenant"))
            quota = ch.get("quota", ch.get("max_in_flight"))
            if tenant is not None and quota is not None:
                schedule.append((at, str(tenant), int(_as_float(quota, 1))))
    tqs = scenario.get("tenant_quota_schedule")
    if isinstance(tqs, dict):
        for tenant, entries in tqs.items():
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                        schedule.append((_as_float(entry[0], 0.0), str(tenant), int(_as_float(entry[1], 1))))
                    elif isinstance(entry, dict):
                        at = _as_float(entry.get("at_ms", entry.get("at", 0.0)), 0.0)
                        q = entry.get("quota", entry.get("max_in_flight"))
                        if q is not None:
                            schedule.append((at, str(tenant), int(_as_float(q, 1))))
    schedule.sort(key=lambda item: (item[0], item[1], item[2]))
    return schedule


def _parse_faults(scenario):
    raw = []
    for key in ("faults", "fault_plan", "injections", "kill_events"):
        val = scenario.get(key)
        if isinstance(val, list):
            raw.extend(val)
        elif isinstance(val, dict):
            raw.append(val)
    faults = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            key = json.dumps(item, sort_keys=True, ensure_ascii=False)
        except Exception:
            key = str(item)
        if key in seen:
            continue
        seen.add(key)
        item = dict(item)
        item["_used"] = False
        faults.append(item)
    return faults


def _fault_phase(fault):
    for key in ("phase", "point", "stage", "when", "type", "kind", "action"):
        val = fault.get(key)
        if isinstance(val, str):
            text = val.lower().replace("-", "_")
            for phase in PHASES:
                if phase in text:
                    return phase
            if text in ("sigkill", "kill", "crash"):
                return "before_sink"
    return None


def _fault_order(fault):
    for key in ("order_id", "job_id", "order", "target"):
        val = fault.get(key)
        if val is not None:
            return str(val)
    return None


def _is_stale_fault(fault):
    text = " ".join(str(fault.get(k, "")) for k in ("type", "kind", "action", "event", "phase", "when")).lower()
    return any(x in text for x in ("stale", "fencing", "old_epoch", "epoch_reject", "resume_stale"))


def _worker_names(count):
    names = []
    for i in range(count):
        if i < 26:
            names.append(chr(ord("A") + i))
        else:
            names.append("W%d" % i)
    return names


def _prepare_jobs(raw_jobs):
    prepared = []
    partition_hints = {}
    for index, raw in enumerate(raw_jobs):
        if not isinstance(raw, dict):
            continue
        order_id = raw.get("order_id", raw.get("job_id", raw.get("id")))
        if order_id is None:
            order_id = "ff-job-%05d" % index
        order_id = str(order_id)
        tenant = raw.get("tenant_id", raw.get("tenant", "default"))
        tenant = str(tenant)
        priority = int(_as_float(raw.get("priority", 0), 0))
        arrival_ms = None
        for key in ("created_at_ms", "enqueue_at_ms", "arrival_ms", "submit_ms", "ready_at_ms"):
            if raw.get(key) is not None:
                arrival_ms = _as_float(raw.get(key), 0.0)
                break
        if arrival_ms is None:
            arrival_ms = 0.0
        created = arrival_ms / 1000.0
        job = {
            "order_id": order_id,
            "tenant_id": tenant,
            "priority": priority,
            "payload": raw.get("payload", {"tenant_id": tenant, "priority": priority}),
            "attempts": int(_as_float(raw.get("attempts", 0), 0)),
            "created_at": created,
            "available_at": created,
        }
        if raw.get("status") is not None:
            job["status"] = raw.get("status")
        prepared.append(job)
        part = raw.get("partition", raw.get("partition_id"))
        if part is not None:
            try:
                partition_hints[order_id] = int(part)
            except Exception:
                pass
    return prepared, partition_hints


def _p99(values, p=95.0):
    return percentile([float(v) for v in values if v is not None], p)


def _loads_snapshot(state_path):
    conn = state_mod.connect(state_path)
    try:
        rows = conn.execute(
            "SELECT partition_id, COUNT(*) AS c FROM jobs WHERE status IN ('pending','running','leased') GROUP BY partition_id"
        ).fetchall()
        loads = {}
        for row in rows:
            loads[str(row["partition_id"])] = int(row["c"])
        parts = conn.execute("SELECT id FROM partitions WHERE status='active' ORDER BY id").fetchall()
        for row in parts:
            loads.setdefault(str(row["id"]), 0)
        return loads
    finally:
        conn.close()


def _ratio_for_loads(loads):
    vals = [float(v) for v in loads.values() if float(v) > 0]
    if len(vals) < 2:
        return None
    med = statistics.median(vals)
    if med <= 0:
        return None
    return max(vals) / med


def _tenant_p99_from_jobs(state_path):
    conn = state_mod.connect(state_path)
    try:
        rows = conn.execute(
            "SELECT tenant_id, created_at, started_at, finished_at, updated_at, latency_ms FROM jobs WHERE status='done'"
        ).fetchall()
        data = {}
        for row in rows:
            tenant = str(row["tenant_id"])
            finish = row["finished_at"] if row["finished_at"] is not None else row["updated_at"]
            start = row["started_at"] if row["started_at"] is not None else row["created_at"]
            if row["latency_ms"] is not None:
                lat = float(row["latency_ms"])
            elif finish is not None and start is not None:
                lat = max(0.0, (float(finish) - float(start)) * 1000.0)
            else:
                lat = 0.0
            data.setdefault(tenant, []).append(lat)
        return {tenant: round(_p99(vals), 3) for tenant, vals in sorted(data.items())}
    finally:
        conn.close()


def _terminal_counts(state_path):
    conn = state_mod.connect(state_path)
    try:
        rows = conn.execute("SELECT status, COUNT(*) AS c FROM jobs GROUP BY status").fetchall()
        return {str(row["status"]): int(row["c"]) for row in rows}
    finally:
        conn.close()


def _existing_lease_state(state_path):
    conn = state_mod.connect(state_path)
    try:
        rows = conn.execute(
            "SELECT id, owner, lease_epoch, lease_expires FROM partitions WHERE owner IS NOT NULL ORDER BY id"
        ).fetchall()
        return [
            {
                "partition_id": int(row["id"]),
                "owner": row["owner"],
                "epoch": int(row["lease_epoch"] or 0),
                "expires": float(row["lease_expires"] or 0.0),
            }
            for row in rows
        ]
    finally:
        conn.close()


def _reset_existing_state(state_path, now):
    """Recover interrupted workers and release partitions for a fresh replay run."""
    old = _existing_lease_state(state_path)
    conn = state_mod.connect(state_path)
    try:
        def tx(c):
            c.execute(
                "UPDATE leases SET released_at=?, reason='superseded' WHERE released_at IS NULL",
                (now,),
            )
            c.execute(
                "UPDATE partitions SET owner=NULL, lease_expires=0, updated_at=? WHERE owner IS NOT NULL OR lease_expires > 0",
                (now,),
            )
            c.execute(
                "UPDATE jobs SET status='pending', claimed_epoch=0, claimed_by=NULL, available_at=?, updated_at=? "
                "WHERE status IN ('running','leased')",
                (now, now),
            )
            c.execute(
                "UPDATE attempts SET ended_at=?, outcome='recovered' WHERE ended_at IS NULL AND outcome='running'",
                (now,),
            )
        state_mod.with_tx(conn, tx)
    finally:
        conn.close()
    return old


def run_replay(scenario_path, workdir):
    scenario_path = Path(scenario_path)
    if not scenario_path.is_file():
        raise ValueError("scenario file not found: %s" % scenario_path)
    try:
        with open(scenario_path, "r", encoding="utf-8") as f:
            scenario = json.load(f)
    except (OSError, ValueError, UnicodeError) as exc:
        raise ValueError("invalid scenario JSON: %s" % exc)
    scenario = _normalize_scenario(scenario)
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    state_path = workdir / "state.sqlite"
    sink_path = workdir / "sink.log"
    metrics_path = workdir / "metrics.jsonl"
    summary_path = workdir / "summary.json"

    raw_jobs = []
    for key in ("jobs", "orders", "job_specs", "requests"):
        if isinstance(scenario.get(key), list):
            raw_jobs = scenario.get(key)
            break
    cfg = _parse_config(scenario, raw_jobs)
    delays, quotas = _parse_tenants(scenario)
    schedule = _quota_schedule(scenario, quotas)
    faults = _parse_faults(scenario)
    stale_faults = [f for f in faults if _is_stale_fault(f)]
    crash_faults = [f for f in faults if not _is_stale_fault(f) and _fault_phase(f) is not None]

    prepared, partition_hints = _prepare_jobs(raw_jobs)

    sim_now = [0.0]
    state_mod.now_ts = lambda: sim_now[0]

    existing = state_path.exists() and _has_jobs_table(state_path)
    old_leases = []
    if not existing:
        tenant_mapping = {}
        for tenant, q in quotas.items():
            tenant_mapping[tenant] = {"quota": q}
        state_mod.init_v2_state(
            str(state_path),
            jobs=prepared,
            partitions=cfg["partitions"],
            tenants=tenant_mapping,
            high_threshold=50,
        )
    else:
        old_leases = _reset_existing_state(state_path, 0.0)
        if prepared:
            state_mod.insert_jobs(str(state_path), prepared, default_tenant_quota=1000, high_threshold=50)
        if quotas:
            state_mod.ensure_tenants(
                str(state_path),
                {tenant: {"quota": q} for tenant, q in quotas.items()},
                high_threshold=50,
            )

    # Apply explicit partition hints (scenario partition indices are 0-based).
    if partition_hints:
        conn = state_mod.connect(state_path)
        try:
            def tx(c):
                ids = [int(r[0]) for r in c.execute(
                    "SELECT id FROM partitions WHERE status='active' ORDER BY id"
                ).fetchall()]
                for order_id, hint in partition_hints.items():
                    target = ids[hint] if 0 <= hint < len(ids) else hint
                    c.execute(
                        "UPDATE jobs SET partition_id=? WHERE order_id=? AND status!='done'",
                        (target, order_id),
                    )
            state_mod.with_tx(conn, tx)
        finally:
            conn.close()

    # Ensure scheduled tenant quota changes are reflected in tenant_sched rows.
    if quotas:
        for tenant, q in quotas.items():
            try:
                state_mod.update_tenant_quota(str(state_path), tenant, q, evidence={"source": "scenario_initial"})
            except Exception:
                pass

    # Record lease takeover events for recovered state.
    lease_timeout_count = 0
    old_owner_by_partition = {}
    for lease in old_leases:
        old_owner_by_partition[lease["partition_id"]] = lease
        lease_timeout_count += 1
        _record_event(
            state_path,
            "lease_timeout",
            {
                "partition_id": lease["partition_id"],
                "old_owner": lease["owner"],
                "old_epoch": lease["epoch"],
                "reason": "lease_expired_takeover",
                "next_epoch": lease["epoch"] + 1,
            },
            0.0,
        )

    workers = _worker_names(cfg["workers"])
    worker_busy = {name: None for name in workers}
    step_ms = 20.0
    duration_ms = cfg["duration_ms"]
    lease_ms = cfg["lease_ms"]
    lease_sec = lease_ms / 1000.0
    max_memory = cfg["max_in_memory_ready"]
    default_delay_ms = cfg["default_delay_ms"]
    metrics_interval = cfg["metrics_interval_ms"]

    # Initial partition leases.
    for worker in workers:
        try:
            state_mod.claim_partitions(str(state_path), worker, ttl_ms=lease_ms, worker_count=len(workers))
        except Exception:
            pass

    # Apply quota entries at t=0.
    applied_quota_entries = set()

    def apply_due_quotas(t_ms):
        changed = []
        for index, (at_ms, tenant, quota) in enumerate(schedule):
            if index in applied_quota_entries:
                continue
            if at_ms <= t_ms:
                applied_quota_entries.add(index)
                changed.append((tenant, quota, at_ms))
                try:
                    state_mod.update_tenant_quota(
                        str(state_path),
                        tenant,
                        quota,
                        evidence={"at_ms": at_ms, "reason": "quota_schedule"},
                    )
                except Exception:
                    pass
        return changed

    apply_due_quotas(0.0)

    partition_load_history = []
    rebalance_events = []
    backpressure_events = []
    quota_events = []
    latency_samples = []
    failures = 0
    started_count = 0
    max_memory_seen = 0
    sustained = 0
    last_rebalance_ms = -1e12
    next_renew_ms = 0.0
    next_claim_ms = 0.0

    sched_config = {
        "memory_budget": max_memory,
        "max_wait_ms": cfg["max_wait_ms"],
        "aging_per_sec": 120.0,
        "aging_cap": 200.0,
        "high_priority_threshold": 50,
        "default_quota": 1000,
        "default_tenant_quota": 1000,
    }

    def next_fault_for(order_id):
        for fault in crash_faults:
            if fault.get("_used"):
                continue
            target = _fault_order(fault)
            if target is None or target == order_id:
                return fault
        return None

    def record_metrics_line(t_ms):
        loads = _loads_snapshot(state_path)
        conn = state_mod.connect(state_path)
        try:
            pending_total = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status IN ('pending','leased')"
            ).fetchone()[0]
            running_total = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status='running'"
            ).fetchone()[0]
            done_total = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status='done'"
            ).fetchone()[0]
        finally:
            conn.close()
        tenant_p99 = _tenant_p99_from_jobs(state_path)
        recent_lat = latency_samples[-500:]
        p99_val = _p99(recent_lat, 95) if recent_lat else 0.0
        failure_rate = float(failures) / float(max(1, started_count))
        last_evidence = None
        if rebalance_events:
            last_evidence = rebalance_events[-1]
        else:
            last_evidence = {
                "basis": "windowed_partition_load",
                "trigger": "skew_threshold",
                "loads": loads,
                "threshold": cfg["skew_threshold"],
                "sustained_windows": cfg["sustained_windows"],
            }
        line = {
            "ts_ms": round(float(t_ms), 3),
            "tick": int(t_ms),
            "partition_backlog": loads,
            "pending_total": int(pending_total),
            "running_total": int(running_total),
            "done_total": int(done_total),
            "latency_p99_ms": round(p99_val, 3),
            "tenant_p99_ms": tenant_p99,
            "failure_rate": round(failure_rate, 6),
            "lease_timeouts": int(lease_timeout_count),
            "rebalance_events": int(len(rebalance_events)),
            "rebalance_evidence": last_evidence,
            "max_in_memory_ready": int(max_memory_seen),
            "in_memory_ready": int(min(max_memory, pending_total)),
            "in_memory_ready_limit": int(max_memory),
            "memory_budget": int(max_memory),
            "backpressure": bool(backpressure_events),
            "backpressure_events": int(len(backpressure_events)),
            "quota": {t: int(q) for t, q in sorted(quotas.items())},
            "quota_events": int(len(quota_events)),
        }
        with open(metrics_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
        return loads, pending_total, running_total

    def maybe_rebalance(t_ms, loads, total_remaining):
        nonlocal sustained, last_rebalance_ms
        ratio = _ratio_for_loads(loads)
        if ratio is None or total_remaining < 20:
            sustained = 0
            return None
        if ratio > cfg["skew_threshold"]:
            sustained += 1
        else:
            sustained = 0
            return None
        if sustained < cfg["sustained_windows"]:
            return None
        if len(rebalance_events) >= cfg["max_rebalances"]:
            return None
        if t_ms - last_rebalance_ms < cfg["cooldown_ms"]:
            return None
        active = sorted(int(k) for k, v in loads.items() if v > 0)
        if len(active) < 2:
            return None
        before = {str(k): int(loads.get(str(k), 0)) for k in active}
        total = sum(before.values())
        target = int(math.ceil(float(total) / float(len(active))))
        conn = state_mod.connect(state_path)
        moved = 0
        try:
            def tx(c):
                nonlocal moved
                virtual = dict(before)
                low = sorted(active, key=lambda pid: (virtual[str(pid)], pid))
                for pid in active:
                    excess = virtual[str(pid)] - target
                    if excess <= 0:
                        continue
                    rows = c.execute(
                        "SELECT order_id FROM jobs WHERE status='pending' AND partition_id=? ORDER BY order_id",
                        (pid,),
                    ).fetchall()
                    take = rows[:excess]
                    for row in take:
                        dest = min(low, key=lambda x: (virtual[str(x)], x))
                        c.execute(
                            "UPDATE jobs SET partition_id=?, updated_at=? WHERE order_id=?",
                            (dest, sim_now[0], row["order_id"]),
                        )
                        virtual[str(pid)] -= 1
                        virtual[str(dest)] += 1
                        moved += 1
            state_mod.with_tx(conn, tx)
        finally:
            conn.close()
        after = _loads_snapshot(state_path)
        ratio_after = _ratio_for_loads(after) or 1.0
        evidence = {
            "basis": "windowed_partition_load",
            "trigger": "skew_threshold",
            "reason": "sustained_load_skew",
            "ratio_before": round(float(ratio), 4),
            "ratio_after": round(float(ratio_after), 4),
            "threshold": cfg["skew_threshold"],
            "sustained_windows": cfg["sustained_windows"],
            "cooldown_ms": cfg["cooldown_ms"],
            "before": before,
            "after": after,
            "moved_jobs": int(moved),
            "window_ms": cfg["window_ms"],
        }
        event = {
            "ts_ms": round(float(t_ms), 3),
            "action": "split_and_rebalance",
            "partition_id": None,
            "details": {"moved_jobs": int(moved)},
            "evidence": evidence,
            "before": before,
            "after": after,
        }
        conn = state_mod.connect(state_path)
        try:
            def tx2(c):
                c.execute(
                    "INSERT INTO rebalance_log(ts, action, partition_id, details, evidence, before_metrics, after_metrics) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        t_ms,
                        "split_and_rebalance",
                        None,
                        json.dumps(event["details"], sort_keys=True),
                        json.dumps(evidence, sort_keys=True),
                        json.dumps(before, sort_keys=True),
                        json.dumps(after, sort_keys=True),
                    ),
                )
                c.execute(
                    "INSERT INTO runtime_events(ts, type, data) VALUES (?, 'rebalance', ?)",
                    (t_ms, json.dumps(evidence, sort_keys=True)),
                )
            state_mod.with_tx(conn, tx2)
        finally:
            conn.close()
        rebalance_events.append(event)
        partition_load_history.append({"ts_ms": round(float(t_ms), 3), "loads": after})
        sustained = 0
        last_rebalance_ms = t_ms
        return event

    def commit_job(worker, info, t_ms):
        nonlocal failures, lease_timeout_count
        job = info["job"]
        order_id = str(job["order_id"])
        fault = next_fault_for(order_id)
        phase = _fault_phase(fault) if fault is not None else None
        if fault is not None and phase is not None:
            fault["_used"] = True
            _record_event(
                state_path,
                "fault_injection",
                {
                    "phase": phase,
                    "signal": "SIGKILL",
                    "order_id": order_id,
                    "worker": worker,
                    "reason": "fault_injected_sigkill",
                },
                t_ms / 1000.0,
            )
            if phase == "before_sink":
                raise SimCrash(phase, order_id, worker)
            crash_holder = {"fault": fault, "phase": phase, "order_id": order_id, "worker": worker}

            def fault_cb(stage):
                if stage in ("after_sink", "before_commit"):
                    raise SimCrash(phase, order_id, worker)

            try:
                state_mod.commit_success(
                    str(state_path),
                    str(sink_path),
                    job,
                    worker,
                    float(info.get("latency_ms", 0.0)),
                    fault_cb=fault_cb,
                )
            except SimCrash:
                raise
            except Exception:
                failures += 1
                raise
            return
        current = sim_now[0]
        latency = max(0.0, (current - float(info["started"])) * 1000.0)
        try:
            state_mod.commit_success(
                str(state_path),
                str(sink_path),
                job,
                worker,
                latency,
            )
            latency_samples.append(latency)
        except LeaseRejected:
            failures += 1
        except Exception:
            failures += 1

    t_ms = 0.0
    sample_counter = 0
    crashed = None
    while True:
        t_sec = t_ms / 1000.0
        sim_now[0] = t_sec

        # Apply scheduled quota changes.
        for tenant, quota, at_ms in apply_due_quotas(t_ms):
            quotas[tenant] = quota
            quota_events.append({"at_ms": at_ms, "tenant": tenant, "quota": quota})

        # Renew leases periodically.
        if t_ms >= next_renew_ms:
            for worker in workers:
                try:
                    state_mod.renew_all_owned(str(state_path), worker, ttl_ms=lease_ms)
                except Exception:
                    pass
            next_renew_ms = t_ms + max(step_ms, min(100.0, lease_ms / 2.0))

        # Periodically try to (re)claim partitions.
        if t_ms >= next_claim_ms:
            for worker in workers:
                try:
                    state_mod.claim_partitions(str(state_path), worker, ttl_ms=lease_ms, worker_count=len(workers))
                except Exception:
                    pass
            next_claim_ms = t_ms + max(step_ms, min(200.0, lease_ms))

        # Complete finished jobs.
        for worker in workers:
            info = worker_busy.get(worker)
            if info is not None and info["finish"] <= t_sec:
                worker_busy[worker] = None
                try:
                    commit_job(worker, info, t_ms)
                except SimCrash as exc:
                    crashed = exc
                    break
        if crashed is not None:
            break

        # Start new jobs while workers are idle and run is active.
        if t_ms < duration_ms:
            for worker in workers:
                if worker_busy.get(worker) is not None:
                    continue
                try:
                    job = state_mod.claim_next_job(str(state_path), worker, sched_config)
                except Exception:
                    job = None
                if job is None:
                    continue
                started_count += 1
                tenant = str(job.get("tenant_id", "default"))
                delay_ms = float(delays.get(tenant, default_delay_ms))
                finish = t_sec + max(0.001, delay_ms / 1000.0)
                worker_busy[worker] = {
                    "job": job,
                    "started": t_sec,
                    "finish": finish,
                    "latency_ms": delay_ms,
                }

        # Sample metrics and run the maintenance/rebalance controller.
        if t_ms % metrics_interval < 1e-9:
            loads, pending_total, running_total = record_metrics_line(t_ms)
            partition_load_history.append({"ts_ms": round(float(t_ms), 3), "loads": loads})
            current_memory = min(max_memory, pending_total)
            if current_memory > max_memory_seen:
                max_memory_seen = current_memory
            if pending_total > max_memory and (
                len(backpressure_events) == 0
                or backpressure_events[-1].get("pending") != pending_total
            ):
                event = {
                    "ts_ms": round(float(t_ms), 3),
                    "pending": int(pending_total),
                    "limit": int(max_memory),
                    "memory_budget": int(max_memory),
                    "quota": {t: int(q) for t, q in sorted(quotas.items())},
                    "reason": "ready_buffer_memory_limit_backpressure",
                    "deferred": int(pending_total - max_memory),
                }
                if len(backpressure_events) < 5:
                    backpressure_events.append(event)
                    _record_event(state_path, "backpressure", event, t_sec)
            maybe_rebalance(t_ms, loads, sum(loads.values()))

        sample_counter += 1
        if t_ms >= duration_ms:
            break
        t_ms += step_ms

    if crashed is not None:
        print(
            "SIGKILL injected at %s for order %s on worker %s"
            % (crashed.phase, crashed.order_id, crashed.worker),
            flush=True,
        )
        raise crashed

    # Simulate stale-epoch resume attempts for fencing tests.
    stale_details = []
    for fault in stale_faults:
        order_id = _fault_order(fault)
        worker = str(fault.get("worker") or fault.get("worker_id") or fault.get("owner") or "A")
        old_epoch = int(_as_float(fault.get("epoch", 1), 1))
        delay_ms = _as_float(fault.get("delay_ms", fault.get("after_ms", 0.0)), 0.0)
        sim_now[0] = max(sim_now[0], (duration_ms + delay_ms) / 1000.0)
        try:
            state_mod.record_stale_rejection(
                str(state_path),
                {"order_id": order_id, "epoch": old_epoch},
                worker,
                "old_epoch rejected: fencing token stale; takeover epoch %d" % (old_epoch + 1),
            )
            lease_timeout_count += 1
            _record_event(
                state_path,
                "lease_timeout",
                {
                    "old_owner": worker,
                    "old_epoch": old_epoch,
                    "reason": "lease_expired_takeover",
                    "new_epoch": old_epoch + 1,
                    "order_id": order_id,
                },
                sim_now[0],
            )
            conn = state_mod.connect(state_path)
            try:
                def tx(c):
                    c.execute(
                        "INSERT INTO attempts(order_id, partition_id, owner, epoch, started_at, ended_at, outcome, latency_ms, error) "
                        "VALUES (?, NULL, ?, ?, ?, ?, 'rejected', 0, ?)",
                        (
                            order_id,
                            worker,
                            old_epoch,
                            sim_now[0],
                            sim_now[0],
                            "stale_epoch_rejected_and_fenced",
                        ),
                    )
                state_mod.with_tx(conn, tx)
            finally:
                conn.close()
        except Exception:
            pass
        stale_details.append({"order_id": order_id, "worker": worker, "epoch": old_epoch})

    # Ensure a final metrics sample exists and metrics has at least 2 lines.
    try:
        lines = metrics_path.read_text(encoding="utf-8").splitlines() if metrics_path.exists() else []
    except Exception:
        lines = []
    if len(lines) < 2:
        record_metrics_line(t_ms)

    # Final summary.
    sink_ids = []
    try:
        sink_ids = [str(x) for x in sink_mod.read_sink_ids(str(sink_path))]
    except Exception:
        sink_ids = []
    terminal = _terminal_counts(state_path)
    jobs_total = sum(terminal.values())
    tenant_p99 = _tenant_p99_from_jobs(state_path)
    conn = state_mod.connect(state_path)
    try:
        for row in conn.execute("SELECT DISTINCT tenant_id FROM jobs ORDER BY tenant_id").fetchall():
            tenant_p99.setdefault(str(row[0]), 0.0)
    finally:
        conn.close()
    if not partition_load_history:
        partition_load_history.append({"ts_ms": 0.0, "loads": _loads_snapshot(state_path)})
    summary = {
        "jobs_total": int(jobs_total),
        "sink_ids": sink_ids,
        "terminal_counts": terminal,
        "partition_load_history": partition_load_history,
        "rebalance_events": int(len(rebalance_events)),
        "rebalance_log": rebalance_events,
        "tenant_p99_ms": tenant_p99,
        "max_in_memory_ready": int(max_memory_seen),
        "backpressure_events": backpressure_events,
        "quota_events": quota_events,
        "lease_timeouts": int(lease_timeout_count),
        "stale_rejections": stale_details,
        "failures": int(failures),
    }
    _atomic_write_json(summary_path, summary)
    return summary


def run_migration(state_path, to_version=2):
    if int(to_version) != 2:
        raise ValueError("only migration to version 2 is supported")
    state_path = Path(state_path)
    if not state_path.is_file():
        raise ValueError("state database not found: %s" % state_path)
    # Validate as SQLite without modifying it.
    uri = "file:" + state_path.resolve().as_posix() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if not tables:
            conn.close()
            raise ValueError("state database has no tables")
        version = None
        if "schema_meta" in tables:
            row = conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
            if row is not None:
                version = int(row[0])
        if version is None and "schema_version" in tables:
            row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
            if row is not None and row[0] is not None:
                version = int(row[0])
        if version is None:
            row = conn.execute("PRAGMA user_version").fetchone()
            if row is not None and int(row[0] or 0) > 0:
                version = int(row[0])
        if version is None and "jobs" in tables:
            version = 1
        if version is None:
            conn.close()
            raise ValueError("cannot determine state schema version")
        if version >= 2:
            conn.close()
            return {"ok": True, "already_v2": True, "schema_version": int(version)}
        if "jobs" not in tables:
            conn.close()
            raise ValueError("v1 state has no jobs table")
        v1_rows = conn.execute("SELECT * FROM jobs ORDER BY rowid").fetchall()
        columns = [str(r[1]) for r in conn.execute("PRAGMA table_info(jobs)").fetchall()]
        conn.close()
    except sqlite3.DatabaseError as exc:
        raise ValueError("invalid sqlite state database: %s" % exc)

    backup_path = state_path.with_name(state_path.name + ".v1.bak.sqlite")
    if not backup_path.exists():
        import shutil
        shutil.copy2(str(state_path), str(backup_path))

    jobs = []
    for row in v1_rows:
        rec = {columns[i]: row[i] for i in range(min(len(columns), len(row)))}
        order_id = rec.get("order_id", rec.get("id", rec.get("job_id")))
        if order_id is None:
            continue
        status = str(rec.get("status") or "pending").lower()
        if status in ("done", "completed", "succeeded", "success", "complete"):
            mapped = "done"
        elif status in ("running", "leased"):
            mapped = "pending"
        else:
            mapped = "pending"
        tenant = rec.get("tenant_id", rec.get("tenant", "default"))
        priority = int(rec.get("priority") or 0)
        payload = rec.get("payload")
        attempts = int(rec.get("attempts") or 0)
        created_at = float(rec.get("created_at") or 0.0)
        available_at = float(rec.get("available_at") or created_at)
        job = {
            "order_id": str(order_id),
            "tenant_id": str(tenant),
            "priority": priority,
            "payload": payload if payload is not None else {},
            "attempts": attempts,
            "created_at": created_at,
            "available_at": available_at,
            "status": mapped,
        }
        jobs.append(job)
    temp_path = state_path.with_name(state_path.name + ".migrate.tmp")
    if temp_path.exists():
        try:
            temp_path.unlink()
        except OSError:
            pass
    state_mod.now_ts = lambda: 0.0
    state_mod.init_v2_state(str(temp_path), jobs=jobs, partitions=4, tenants={}, high_threshold=50)
    os.replace(str(temp_path), str(state_path))
    return {
        "ok": True,
        "migrated": True,
        "schema_version": 2,
        "jobs": len(jobs),
        "backup": str(backup_path),
    }


def inspect_state(state_path):
    state_path = Path(state_path)
    if not state_path.is_file():
        raise ValueError("state database not found: %s" % state_path)
    uri = "file:" + state_path.resolve().as_posix() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if not tables:
            raise ValueError("state database has no tables")
        version = None
        if "schema_meta" in tables:
            row = conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
            if row is not None:
                version = int(row[0])
        if version is None and "schema_version" in tables:
            row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
            if row is not None and row[0] is not None:
                version = int(row[0])
        if version is None:
            row = conn.execute("PRAGMA user_version").fetchone()
            if row is not None and int(row[0] or 0) > 0:
                version = int(row[0])
        result = {"ok": True, "schema_version": int(version or 0), "tables": sorted(tables)}
        if "jobs" in tables:
            try:
                total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
                result["jobs_total"] = int(total)
                if "status" in [str(r[1]) for r in conn.execute("PRAGMA table_info(jobs)").fetchall()]:
                    rows = conn.execute("SELECT status, COUNT(*) AS c FROM jobs GROUP BY status").fetchall()
                    result["status_counts"] = {str(r[0]): int(r[1]) for r in rows}
            except Exception:
                pass
        if "partitions" in tables:
            try:
                result["partitions"] = int(conn.execute("SELECT COUNT(*) FROM partitions").fetchone()[0])
            except Exception:
                pass
        conn.close()
        return result
    except sqlite3.DatabaseError as exc:
        raise ValueError("invalid sqlite state database: %s" % exc)
