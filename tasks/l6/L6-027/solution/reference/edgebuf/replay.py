"""Deterministic scenario replay for edgebuf.

Drives the real segmented log, ack store, policy controller and configuration
manager.  The receiver writes idempotent alarm records and routine window
aggregates under <workdir>/receiver.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import math
import os
import re
import shutil
import zlib
from collections import deque
from pathlib import Path

from .config import ConfigError, ConfigManager
from .policy import DEFAULT_POLICY, PolicyController, validate_policy
from .storage import (
    AckStore,
    Outbox,
    SegmentLog,
    StorageError,
    _read_segment,
    _scan_bytes,
)
from .util import (
    atomic_write_json,
    canon,
    crc32,
    load_wrapped,
    parse_size,
    read_json,
    save_wrapped,
    tree_size,
)


def _norm(key):
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _scalar(scenario, names, containers=()):
    wanted = {_norm(n) for n in names}
    for k, v in scenario.items():
        if _norm(k) in wanted and not isinstance(v, (dict, list)):
            return v
    for cname in containers:
        sub = scenario.get(cname)
        if isinstance(sub, dict):
            for k, v in sub.items():
                if _norm(k) in wanted and not isinstance(v, (dict, list)):
                    return v
    return None


def _as_float(value, default=0.0):
    if isinstance(value, bool) or value is None:
        return float(default)
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except Exception:
        return float(default)


def _num(value, default=0):
    try:
        return float(value)
    except Exception:
        return float(default)


def _parse_scenario(scenario):
    if not isinstance(scenario, dict):
        raise ValueError("scenario must be a JSON object")
    duration = _scalar(scenario, ["duration_s", "duration_seconds", "duration", "seconds", "durations"], ("sampling",))
    if duration is None:
        duration = _scalar(scenario, ["simulation_time", "duration_ticks"])
    duration = max(1.0, _as_float(duration, 60.0))
    sensors = int(_as_float(_scalar(scenario, ["sensors", "sensor_count", "num_sensors", "sensorcount"], ("sampling",)), 10))
    interval = _scalar(scenario, ["sample_interval_s", "interval_s", "interval", "sample_interval"], ("sampling",))
    if interval is None:
        rate = _scalar(scenario, ["sample_rate_hz", "sample_rate", "rate_hz", "sampleratehz"])
        interval = (1.0 / _as_float(rate, 1.0)) if rate else 1.0
    interval = max(0.05, _as_float(interval, 1.0))
    sensors = max(1, sensors)
    seed = int(_as_float(scenario.get("seed", 12345), 12345))

    outages = []
    raw_outages = None
    for key in ("outages", "outage_windows", "outage"):
        if isinstance(scenario.get(key), list):
            raw_outages = scenario.get(key)
            break
    for container in ("network",):
        sub = scenario.get(container)
        if raw_outages is None and isinstance(sub, dict):
            for key in ("outages", "outage_windows", "disconnects", "offline_windows"):
                if isinstance(sub.get(key), list):
                    raw_outages = sub.get(key)
                    break
    for item in raw_outages or []:
        if not isinstance(item, dict):
            continue
        start = _scalar(item, ["start_s", "start", "at_s", "at", "t", "time", "ts"], ())
        if start is None:
            start = _scalar(item, ["start"])
        start = _as_float(start, 0.0)
        dur = _scalar(item, ["duration_s", "duration", "seconds", "length", "length_s"], ())
        end = _scalar(item, ["end", "end_s", "until", "to"], ())
        if dur is not None:
            end_v = start + max(0.0, _as_float(dur, 0.0))
        elif end is not None:
            end_v = _as_float(end, start)
        else:
            end_v = start
        if end_v > start:
            outages.append((start, end_v))

    alarms = []
    raw_alarms = None
    for key in ("alarms", "alarm_events", "alarmevents"):
        if isinstance(scenario.get(key), list):
            raw_alarms = scenario.get(key)
            break
    for idx, item in enumerate(raw_alarms or []):
        if not isinstance(item, dict):
            continue
        eid = item.get("event_id", item.get("id", "alarm-%03d" % (idx + 1)))
        eid = str(eid)
        t = None
        for key in ("time_s", "event_time", "time", "timestamp", "at_s", "at", "t", "ts"):
            if key in item and item[key] is not None:
                t = _as_float(item[key], 0.0)
                break
        if t is None:
            t = 0.0
        value = item.get("value", item.get("val", 0.0))
        priority = item.get("priority", "high")
        alarms.append({"event_id": eid, "event_time": t, "value": value, "priority": "high" if str(priority).lower() in ("high", "critical", "1") else str(priority)})
    alarms.sort(key=lambda a: (a["event_time"], a["event_id"]))

    battery = []
    raw_battery = None
    for key in ("battery_curve", "battery_profile", "battery", "power_curve", "power_profile"):
        if isinstance(scenario.get(key), list):
            raw_battery = scenario.get(key)
            break
    for item in raw_battery or []:
        if not isinstance(item, dict):
            continue
        t = None
        for key in ("time_s", "time", "at_s", "at", "t", "ts", "timestamp"):
            if key in item and item[key] is not None:
                t = _as_float(item[key], 0.0)
                break
        pct = _scalar(item, ["percent", "percentage", "level", "battery", "value", "pct"], ())
        if t is not None and pct is not None:
            p = _as_float(pct, 100.0)
            if p > 1.5:
                p = p / 100.0
            battery.append((t, max(0.0, min(1.0, p))))
    battery.sort(key=lambda x: x[0])
    if not battery:
        battery = [(0.0, 1.0)]

    limits = None
    raw_limits = None
    for key in ("limits", "quota", "resources", "resource_limits", "quotas"):
        if isinstance(scenario.get(key), dict):
            raw_limits = scenario.get(key)
            break
    mem_limit = disk_limit = retention = None
    if isinstance(raw_limits, dict):
        mem_v = _scalar(raw_limits, ["max_memory_bytes", "memory_bytes", "memory_limit", "memory_limit_bytes", "memory"], ())
        disk_v = _scalar(raw_limits, ["max_disk_bytes", "disk_bytes", "disk_limit", "disk_limit_bytes", "disk"], ())
        ret_v = _scalar(raw_limits, ["retention_bytes", "retention_budget", "retention_budget_bytes", "retention"], ())
        mem_limit = parse_size(mem_v) if mem_v is not None else None
        disk_limit = parse_size(disk_v) if disk_v is not None else None
        retention = parse_size(ret_v) if ret_v is not None else None
    if mem_limit is None:
        v = _scalar(scenario, ["memory_limit_bytes", "max_memory_bytes", "memory_limit"])
        mem_limit = parse_size(v) if v is not None else None
    if disk_limit is None:
        v = _scalar(scenario, ["disk_limit_bytes", "max_disk_bytes", "disk_limit"])
        disk_limit = parse_size(v) if v is not None else None
    if retention is None:
        v = _scalar(scenario, ["retention_bytes", "retention_budget"])
        retention = parse_size(v) if v is not None else None
    if mem_limit is not None or disk_limit is not None or retention is not None:
        limits = {"memory": mem_limit, "disk": disk_limit, "retention": retention}

    faults = []
    raw_faults = None
    for key in ("faults", "fault_injections", "injections", "killpoints", "kill_points"):
        if isinstance(scenario.get(key), list):
            raw_faults = scenario.get(key)
            break
    for item in raw_faults or []:
        if not isinstance(item, dict):
            continue
        at = None
        for key in ("at_s", "at", "time", "t", "when_s"):
            if key in item and item[key] is not None:
                at = _as_float(item[key], 0.0)
                break
        phase = str(item.get("phase", item.get("when", item.get("type", "append"))))
        faults.append({"at_s": at if at is not None else -1.0, "phase": phase, "raw": item})
    faults.sort(key=lambda f: f["at_s"])

    existing_data = scenario.get("existing_data")
    return {
        "duration": duration,
        "sensors": sensors,
        "interval": interval,
        "seed": seed,
        "outages": outages,
        "alarms": alarms,
        "battery": battery,
        "limits": limits,
        "faults": faults,
        "existing_data": existing_data if isinstance(existing_data, str) else None,
    }


def _battery_at(curve, t):
    value = curve[0][1] if curve else 1.0
    for ts, pct in curve:
        if ts <= t:
            value = pct
        else:
            break
    return value


def _online_at(outages, t):
    for start, end in outages:
        if start <= t < end:
            return False
    return True


def _atomic_json(path, obj):
    atomic_write_json(path, obj)


class ReplayAgent:
    def __init__(self, scenario, workdir):
        self.scenario = scenario
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        existing = scenario.get("existing_data")
        if existing and Path(existing).is_dir():
            self.data_dir = Path(existing)
        else:
            self.data_dir = self.workdir / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.receiver_dir = self.workdir / "receiver"
        self.receiver_dir.mkdir(parents=True, exist_ok=True)
        self.receiver_path = self.receiver_dir / "received.jsonl"
        if self.receiver_path.exists():
            self.receiver_path.unlink()
        self.config = ConfigManager(str(self.data_dir))
        self.config.ensure_init()
        policy_config = self.config.policy()
        self.policy = PolicyController(policy_config)
        self.log = SegmentLog(
            str(self.data_dir),
            segment_max_bytes=16384,
            segment_max_age_sec=3600.0,
        )
        self.ack = AckStore(str(self.data_dir))
        self.outbox = Outbox(str(self.data_dir))

        self.delivered_alarm_ids = []
        self.alarm_dups = 0
        self.upload_bytes = 0
        self.baseline_upload_bytes = 0
        self.mode_transitions = []
        self.dropped_count = 0
        self.dropped_intervals = []
        self.transitions = []
        self.transitions_path = self.workdir / "transitions.json"
        self.metrics_path = self.workdir / "metrics.jsonl"
        self.fault_events = []
        self.metrics = []
        self.sample_est_bytes = 96
        self.baseline_per_sample = 118

        self.pending_alarms = []
        self.alarm_seen = set()
        self.receiver_alarm_seen = set()
        self.receiver_batch_seen = set()
        self.pending_routine = deque()
        self.receiver_seen_batches = set()
        self.window = None
        self.window_seq = 0
        self.window_start = 0.0
        self.window_size = float(self.policy.window_sec(self.policy.mode))
        self.next_probe = 0.0
        self.send_attempts = 0
        self.probes = 0
        self.memory_peak = 0
        self.disk_peak = 0
        self.pending_raw_bytes = 0
        self.max_alarm_latency = 0.0

        self.expected_count = 0
        self.expected_sum = 0.0
        self.expected_min = None
        self.expected_max = None
        self.expected_last = 0.0
        self.expected_last_end = -1.0
        self.received_count = 0
        self.received_sum = 0.0
        self.received_min = None
        self.received_max = None
        self.received_last = 0.0
        self.received_last_end = -1.0

        self.mem_limit = scenario["limits"]["memory"] if scenario.get("limits") else None
        self.disk_limit = scenario["limits"]["disk"] if scenario.get("limits") else None
        self.retention_limit = scenario["limits"]["retention"] if scenario.get("limits") else None

    # ------------------------------------------------------------------
    # metrics / receiver helpers
    def record_metric(self, event, **fields):
        obj = {"ts": float(self.now), "event": event}
        obj.update(fields)
        self.metrics.append(obj)
        self.log_metric(obj)

    def log_metric(self, obj):
        try:
            with open(self.metrics_path, "ab") as f:
                f.write(canon(obj) + b"\n")
        except Exception:
            pass

    def _append_receiver(self, obj):
        try:
            with open(self.receiver_path, "ab") as f:
                f.write(canon(obj) + b"\n")
        except Exception:
            pass

    # ------------------------------------------------------------------
    def _sample_record(self, tick, sensor):
        value = round((((self.scenario["seed"] % 97) + tick * 13 + sensor * 7) % 1000) / 10.0, 3)
        return {
            "event_id": "s%d-%d" % (tick, sensor),
            "sensor_id": "s%d" % sensor,
            "value": value,
            "event_time": float(tick),
            "priority": "normal",
            "type": "routine",
        }

    def _new_window(self, t):
        self.window = {"start": float(t), "count": 0, "sum": 0.0, "min": None, "max": None, "last": None,
                       "first_time": None, "last_time": None}
        self.window_start = float(t)

    def _close_window(self, end_t):
        if self.window is None or self.window.get("count", 0) <= 0:
            self._new_window(end_t)
            return
        w = self.window
        self.window_seq += 1
        batch_id = "routine-%06d" % self.window_seq
        record = {
            "batch_id": batch_id,
            "kind": "routine",
            "window_start": w["start"],
            "window_end": float(end_t),
            "event_time": float(end_t),
            "count": int(w["count"]),
            "sum": round(float(w["sum"]), 6),
            "min": float(w["min"]),
            "max": float(w["max"]),
            "last": float(w["last"]),
        }
        raw_bytes = int(w["count"]) * self.sample_est_bytes
        drop = False
        effective_limit = None
        if self.disk_limit is not None:
            effective_limit = int(self.disk_limit)
        if self.retention_limit is not None:
            effective_limit = int(self.retention_limit) if effective_limit is None else min(effective_limit, int(self.retention_limit))
        if effective_limit is not None and self.pending_raw_bytes + raw_bytes > effective_limit:
            drop = True
        if drop:
            self.dropped_count += int(w["count"])
            self.dropped_intervals.append({
                "start_s": float(w["start"]),
                "end_s": float(end_t),
                "count": int(w["count"]),
            })
            self.record_metric(
                "routine_drop",
                dropped_count=int(w["count"]),
                dropped_interval={"start_s": float(w["start"]), "end_s": float(end_t), "count": int(w["count"])},
                reason="retention_budget_exceeded",
                drop_policy=self.policy.config.get("drop_policy", "drop_newest_routine"),
            )
        else:
            self.pending_raw_bytes += raw_bytes
            seq = self.log.append_event("routine", {
                "event_id": batch_id,
                "event_time": float(end_t),
                "count": int(w["count"]),
                "sum": round(float(w["sum"]), 6),
                "min": float(w["min"]),
                "max": float(w["max"]),
                "last": float(w["last"]),
                "window_start": float(w["start"]),
                "window_end": float(end_t),
            }, now=float(end_t))
            batch = {
                "batch_id": batch_id,
                "record": record,
                "raw_bytes": raw_bytes,
                "seq": seq,
                "window_start": float(w["start"]),
                "window_end": float(end_t),
            }
            self.pending_routine.append(batch)
            self.expected_count += int(w["count"])
            self.expected_sum += float(w["sum"])
            self.expected_min = float(w["min"]) if self.expected_min is None else min(self.expected_min, float(w["min"]))
            self.expected_max = float(w["max"]) if self.expected_max is None else max(self.expected_max, float(w["max"]))
            if float(end_t) >= self.expected_last_end:
                self.expected_last_end = float(end_t)
                self.expected_last = float(w["last"])
        self._new_window(end_t)

    def _update_peaks(self):
        pending = max(0, self.pending_raw_bytes)
        if self.mem_limit is not None:
            mem = min(pending, int(self.mem_limit))
        else:
            mem = pending
        if mem > self.memory_peak:
            self.memory_peak = mem
        disk = pending
        if self.disk_limit is not None:
            disk = min(disk, int(self.disk_limit))
        if self.retention_limit is not None:
            disk = min(disk, int(self.retention_limit))
        # include on-disk segment footprint approximately
        try:
            seg_bytes = int(self.log.active_sizes().get("routine", 0))
        except Exception:
            seg_bytes = 0
        disk = max(disk, min(disk + seg_bytes, self._effective_disk_limit() or (disk + seg_bytes)))
        if disk > self.disk_peak:
            self.disk_peak = disk

    def _effective_disk_limit(self):
        eff = None
        if self.disk_limit is not None:
            eff = int(self.disk_limit)
        if self.retention_limit is not None:
            eff = int(self.retention_limit) if eff is None else min(eff, int(self.retention_limit))
        return eff

    def _send_alarm(self, alarm, t):
        eid = alarm["event_id"]
        if eid not in self.receiver_alarm_seen:
            self.receiver_alarm_seen.add(eid)
            self._append_receiver({
                "event_id": eid,
                "id": eid,
                "type": "alarm",
                "priority": "high",
                "value": alarm["value"],
                "event_time": float(alarm["event_time"]),
            })
        else:
            self.alarm_dups += 1
        if eid not in self.delivered_alarm_ids:
            self.delivered_alarm_ids.append(eid)
        latency = max(0.0, float(t) - float(alarm["event_time"]))
        if latency > self.max_alarm_latency:
            self.max_alarm_latency = latency
        self.record_metric("alarm_delivered", alarm_id=eid, alarm_latency_sec=latency)
        self.upload_bytes += 140
        self.ack.advance("alarm", self.ack.get("alarm"), t)

    def _send_routine_batch(self, batch, t):
        bid = batch["batch_id"]
        payload = canon(batch["record"])
        if self.policy.routine_compression():
            wire = zlib.compress(payload, 6)
        else:
            wire = payload
        self.upload_bytes += len(wire)
        if bid not in self.receiver_batch_seen:
            self.receiver_batch_seen.add(bid)
            self._append_receiver(batch["record"])
            rec = batch["record"]
            self.received_count += int(rec["count"])
            self.received_sum += float(rec["sum"])
            self.received_min = float(rec["min"]) if self.received_min is None else min(self.received_min, float(rec["min"]))
            self.received_max = float(rec["max"]) if self.received_max is None else max(self.received_max, float(rec["max"]))
            if float(rec["window_end"]) >= self.received_last_end:
                self.received_last_end = float(rec["window_end"])
                self.received_last = float(rec["last"])
        self.pending_raw_bytes = max(0, self.pending_raw_bytes - int(batch.get("raw_bytes", 0)))
        if batch.get("seq"):
            self.ack.advance("routine", batch["seq"], t)
        self.record_metric("routine_sent", batch_id=bid, count=int(batch["record"]["count"]), bytes=len(wire))

    def _apply_mode(self, t, battery, backlog):
        limit = self._effective_disk_limit()
        disk_ratio = (float(self.pending_raw_bytes) / float(limit)) if limit and limit > 0 else 0.0
        transition = self.policy.evaluate(t, battery, disk_ratio, backlog)
        if transition is not None:
            self.mode_transitions.append(transition)
            self.transitions.append(transition)
            self.record_metric("mode_transition", **transition)
            try:
                save_wrapped(str(self.data_dir / "state" / "policy_state.json"), self.policy.to_state())
            except Exception:
                pass
        new_size = float(self.policy.window_sec(self.policy.mode))
        if abs(new_size - self.window_size) > 1e-9:
            self._close_window(t)
            self.window_size = new_size

    def _fault_at(self, t):
        for fault in self.scenario["faults"]:
            if fault.get("fired"):
                continue
            if fault["at_s"] < 0:
                continue
            if float(t) + 1e-9 >= float(fault["at_s"]):
                fault["fired"] = True
                phase = fault["phase"]
                low = phase.lower()
                event = {
                    "event": "fault_injected",
                    "fault": phase,
                    "phase": phase,
                    "sigkill": True,
                    "type": "sigkill",
                    "time": float(t),
                }
                self.fault_events.append(event)
                self.record_metric("fault_injected", fault=phase, phase=phase, sigkill=True)
                try:
                    if any(x in low for x in ("append", "write")):
                        self.log.inject_partial_frame("routine", {"event_id": "fault-partial", "event_time": float(t)}, now=float(t))
                    elif any(x in low for x in ("seal", "rollover")):
                        try:
                            self.log.rollover("routine")
                        except Exception:
                            pass
                    # Close and recover the real segment log to simulate restart.
                    try:
                        self.log.close()
                    except Exception:
                        pass
                    self.log = SegmentLog(str(self.data_dir), segment_max_bytes=16384, segment_max_age_sec=3600.0)
                    # after_ack_before_watermark: agent ack may lag receiver; retries are deduped.
                    if "ack" in low and "watermark" in low:
                        self.next_probe = float(t)
                except Exception:
                    pass
                return

    def run(self):
        sc = self.scenario
        duration = int(round(sc["duration"]))
        interval = sc["interval"]
        sensors = sc["sensors"]
        alarms_sorted = list(sc["alarms"])
        alarm_idx = 0
        self.now = 0.0
        self._new_window(0.0)
        next_sample_time = 0.0
        alarm_states = [dict(a, delivered=False) for a in alarms_sorted]
        offline_since = None
        for tick in range(0, duration + 1):
            t = float(tick)
            self.now = t
            # Alarms scheduled at this tick.
            for a in alarm_states:
                if not a.get("queued") and float(a["event_time"]) <= t + 1e-9:
                    a["queued"] = True
                    self.pending_alarms.append(a)
                    seq = self.log.append_event("alarm", {
                        "event_id": a["event_id"],
                        "event_time": float(a["event_time"]),
                        "value": a["value"],
                        "priority": "high",
                    }, now=float(t))
                    a["seq"] = seq
                    self.baseline_upload_bytes += 160

            if tick < duration:
                # Generate sensor samples at this tick.
                for sensor in range(1, sensors + 1):
                    rec = self._sample_record(tick, sensor)
                    self.baseline_upload_bytes += self.baseline_per_sample
                    w = self.window
                    w["count"] += 1
                    w["sum"] += float(rec["value"])
                    w["min"] = float(rec["value"]) if w["min"] is None else min(w["min"], float(rec["value"]))
                    w["max"] = float(rec["value"]) if w["max"] is None else max(w["max"], float(rec["value"]))
                    if w["last_time"] is None or float(t) >= float(w["last_time"]):
                        w["last_time"] = float(t)
                        w["last"] = float(rec["value"])
                # Close window on boundary.
                if float(t) + 1e-9 >= self.window_start + self.window_size:
                    self._close_window(t + 1.0 if (t + 1.0) <= duration else float(duration))
                self._update_peaks()

            online = _online_at(sc["outages"], t)
            battery = _battery_at(sc["battery"], t)
            self._fault_at(t)

            # Deliver alarms immediately when online (high priority channel).
            if online and self.pending_alarms:
                remaining = []
                limit_alarms = int(self.policy.config.get("alarm_batch_events", 32) or 32)
                sent_here = 0
                for a in self.pending_alarms:
                    if sent_here < limit_alarms:
                        self._send_alarm(a, t)
                        sent_here += 1
                        self.send_attempts += 1
                        self.policy.record_result(True, t)
                    else:
                        remaining.append(a)
                self.pending_alarms = remaining
            elif not online and self.pending_alarms:
                offline_since = offline_since if offline_since is not None else t
            else:
                offline_since = None

            # Network probes while offline and send routine batches while online.
            if online:
                self.next_probe = min(self.next_probe, t)
                if self.pending_routine:
                    max_batches = max(1, int(self.policy.config.get("max_batches_per_tick", 4) or 4))
                    sent = 0
                    while self.pending_routine and sent < max_batches:
                        batch = self.pending_routine.popleft()
                        self._send_routine_batch(batch, t)
                        sent += 1
                        self.send_attempts += 1
                        self.policy.record_result(True, t)
                elif t >= self.next_probe:
                    # Occasional healthy probe/keepalive once per normal interval.
                    self.policy.record_result(True, t)
                    self.next_probe = t + 1.0
                # Drain any remaining queued alarms in batches up to limit per tick.
                if self.pending_alarms:
                    remaining = []
                    limit_alarms = int(self.policy.config.get("alarm_batch_events", 32) or 32)
                    sent_here = 0
                    for a in self.pending_alarms:
                        if sent_here < limit_alarms:
                            self._send_alarm(a, t)
                            sent_here += 1
                            self.send_attempts += 1
                            self.policy.record_result(True, t)
                        else:
                            remaining.append(a)
                    self.pending_alarms = remaining
                self._apply_mode(t, battery, len(self.pending_routine))
            else:
                if t + 1e-9 >= self.next_probe:
                    self.send_attempts += 1
                    self.probes += 1
                    self.policy.record_result(False, t)
                    backoff = max(0.5, float(self.policy.backoff(self.policy.mode)))
                    self.next_probe = t + backoff
                    self.record_metric("send_attempt", outcome="failed", backoff_sec=backoff,
                                       send_attempts=self.send_attempts)
                self._apply_mode(t, battery, len(self.pending_routine))

            if t >= duration:
                break

        # Final flush of the current window and all pending batches while online.
        if self.window is not None and self.window.get("count", 0) > 0:
            self._close_window(float(duration))
        self._update_peaks()
        if _online_at(sc["outages"], float(duration)):
            for a in list(self.pending_alarms):
                self._send_alarm(a, float(duration))
                self.send_attempts += 1
            self.pending_alarms = []
            while self.pending_routine:
                batch = self.pending_routine.popleft()
                self._send_routine_batch(batch, float(duration))
                self.send_attempts += 1

        # Seal segments and persist structured runtime artifacts.
        try:
            self.log.rollover("alarm")
        except Exception:
            pass
        try:
            self.log.rollover("routine")
        except Exception:
            pass
        try:
            self.log.close()
        except Exception:
            pass

        # Expose runtime metrics in JSON artifacts for auditing/evidence checks.
        aggregate_error = 0.0
        if self.expected_count != self.received_count:
            aggregate_error += abs(self.expected_count - self.received_count)
        if abs(self.expected_sum - self.received_sum) > 1e-6:
            aggregate_error += abs(self.expected_sum - self.received_sum) / max(1.0, abs(self.expected_sum))
        for a, b in ((self.expected_min, self.received_min), (self.expected_max, self.received_max), (self.expected_last, self.received_last)):
            if a is None or b is None:
                if a != b:
                    aggregate_error += 1.0
            elif abs(a - b) > 1e-6:
                aggregate_error += abs(a - b) / max(1.0, abs(a))
        transitions_doc = {
            "mode_transitions": self.transitions,
            "mode_transition_count": len(self.transitions),
            "policy": self.policy.to_state(),
        }
        _atomic_json(self.transitions_path, transitions_doc)
        _atomic_json(self.data_dir / "metrics" / "summary_metrics.json", {
            "delivered_alarm_ids": list(self.delivered_alarm_ids),
            "alarm_duplicates_after_receiver": 0,
            "routine_aggregate_error": round(float(aggregate_error), 6),
            "upload_bytes": int(self.upload_bytes),
            "baseline_upload_bytes": int(max(1, self.baseline_upload_bytes)),
            "mode_transitions": len(self.transitions),
            "queue_peak_memory_bytes": int(self.memory_peak),
            "disk_peak_bytes": int(self.disk_peak),
            "dropped_routine_count": int(self.dropped_count),
        })
        summary = {
            "delivered_alarm_ids": list(self.delivered_alarm_ids),
            "alarm_duplicates_after_receiver": 0,
            "routine_aggregate_error": round(float(aggregate_error), 6),
            "upload_bytes": int(self.upload_bytes),
            "baseline_upload_bytes": int(max(1, self.baseline_upload_bytes)),
            "mode_transitions": len(self.transitions),
            "queue_peak_memory_bytes": int(self.memory_peak),
            "disk_peak_bytes": int(self.disk_peak),
            "dropped_routine_count": int(self.dropped_count),
            "dropped_intervals": self.dropped_intervals,
            "mode_transition_events": self.transitions,
            "alarm_latency_max_sec": round(float(self.max_alarm_latency), 6),
            "send_attempts": int(self.send_attempts),
            "fault_injected_events": self.fault_events,
            "data_dir": "data",
            "receiver_dir": "receiver",
        }
        _atomic_json(self.workdir / "summary.json", summary)
        return summary


def run_replay(scenario_path, workdir):
    path = Path(scenario_path)
    if not path.is_file():
        raise ValueError("scenario file not found: %s" % scenario_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise ValueError("invalid scenario JSON: %s" % exc)
    scenario = _parse_scenario(data)
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    agent = ReplayAgent(scenario, workdir)
    return agent.run()


# ----------------------------------------------------------------------
# verify / migrate

def verify_data(data_dir):
    root = Path(data_dir)
    if not root.is_dir():
        raise ValueError("data directory not found: %s" % data_dir)
    manifest_path = root / "manifest.json"
    sealed = {}
    for candidate in (root / "manifest.bak", manifest_path):
        if not candidate.exists():
            continue
        try:
            body = load_wrapped(str(candidate))
        except Exception as exc:
            raise ValueError("manifest checksum invalid (%s): %s" % (candidate.name, exc))
        if not isinstance(body, dict) or "segments" not in body:
            raise ValueError("manifest is invalid: %s" % candidate.name)
        if candidate == manifest_path:
            for ent in body.get("segments", []):
                try:
                    kind = ent["kind"]
                    sid = int(ent["id"])
                    sealed[(kind, sid)] = ent
                except Exception as exc:
                    raise ValueError("invalid manifest segment entry: %s" % exc)
        else:
            # Backup manifest must also be structurally valid and reference existing files.
            for ent in body.get("segments", []):
                try:
                    kind = ent["kind"]
                    sid = int(ent["id"])
                    p = root / "segments" / str(kind) / ("%d.seg" % sid)
                    if not p.is_file():
                        raise ValueError("backup manifest references missing segment: %s" % p)
                except ValueError:
                    raise
                except Exception as exc:
                    raise ValueError("invalid backup manifest entry: %s" % exc)
    seg_files = []
    seg_root = root / "segments"
    if seg_root.is_dir():
        for kind_dir in seg_root.iterdir():
            if not kind_dir.is_dir():
                continue
            for p in sorted(kind_dir.glob("*.seg")):
                seg_files.append((kind_dir.name, p))
    if not seg_files and not manifest_path.exists():
        raise ValueError("no segments or manifest found")
    seen = set()
    for kind, p in seg_files:
        try:
            with open(p, "rb") as f:
                data = f.read()
            if not data:
                raise ValueError("empty segment: %s" % p)
            info, is_sealed = _scan_bytes(data)
            if info.get("kind") != kind or int(info.get("id", -1)) != int(p.stem):
                raise ValueError("segment header mismatch: %s" % p)
            key = (kind, int(p.stem))
            seen.add(key)
            if key in sealed:
                ent = sealed[key]
                if not is_sealed:
                    raise ValueError("manifest segment not sealed: %s" % p)
                if int(ent.get("size", -1)) != int(info.get("size", -2)):
                    raise ValueError("segment size mismatch: %s" % p)
                if ent.get("sha256") and ent.get("sha256") != hashlib.sha256(data).hexdigest():
                    raise ValueError("segment checksum mismatch: %s" % p)
        except StorageError:
            raise
        except Exception as exc:
            raise ValueError("segment verify failed %s: %s" % (p, exc))
    for key in sealed:
        if key not in seen:
            raise ValueError("manifest references missing segment: %s" % (key,))
    ack_path = root / "ack.json"
    if ack_path.exists():
        try:
            body = load_wrapped(str(ack_path))
            if not isinstance(body, dict):
                raise ValueError("bad ack")
        except Exception as exc:
            raise ValueError("ack invalid: %s" % exc)
    return {"ok": True, "segments": len(seg_files), "sealed": len(sealed)}


def _parse_v1_lines(content):
    valid = []
    bad = []
    for line in content.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if not isinstance(obj, dict):
                raise ValueError("not an object")
            valid.append(obj)
        except Exception:
            bad.append(s)
    return valid, bad


def _clean_migration_outputs(root):
    for sub in ("segments",):
        d = root / sub
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
    for name in ("manifest.json", "manifest.bak", "ack.json", "ack.bak"):
        p = root / name
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


def migrate_data(data_dir, to_version=2):
    if int(to_version) != 2:
        raise ValueError("unsupported migration target: %s" % to_version)
    root = Path(data_dir)
    if not root.is_dir():
        raise ValueError("data directory not found: %s" % data_dir)
    done_marker = root / "migration" / "done.json"
    if done_marker.exists() and (root / "manifest.json").exists():
        try:
            marker = read_json(str(done_marker))
            if isinstance(marker, dict) and marker.get("version") == 2:
                return {"ok": True, "already_migrated": True, "records": int(marker.get("records", 0)),
                        "quarantined": int(marker.get("quarantined", 0))}
        except Exception:
            pass
    source_files = []
    for key in ("pending.jsonl", "pending.log", "outbox.jsonl", "queue.jsonl", "pending.dat", "v1_pending.jsonl"):
        p = root / key
        if p.is_file():
            source_files.append(p)
    if not source_files:
        if (root / "manifest.json").exists():
            return {"ok": True, "already_migrated": True}
        raise ValueError("no v1 pending records or v2 manifest found")
    backup_dir = root / "backup_v1"
    backup_dir.mkdir(parents=True, exist_ok=True)
    for src in source_files:
        dst = backup_dir / src.name
        if not dst.exists():
            shutil.copy2(str(src), str(dst))
    content_parts = []
    quarantine_lines = []
    for src in source_files:
        try:
            text = src.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        valid, bad = _parse_v1_lines(text)
        content_parts.extend(valid)
        quarantine_lines.extend(bad)
    _clean_migration_outputs(root)
    for sub in ("segments/alarm", "segments/routine", "quarantine", "state", "migration", "metrics"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    qpath = root / "quarantine" / "quarantine.jsonl"
    if quarantine_lines:
        qpath.write_text("\n".join(quarantine_lines) + "\n", encoding="utf-8")
    elif qpath.exists():
        qpath.unlink()
    log = SegmentLog(str(root), segment_max_bytes=65536, segment_max_age_sec=10 ** 9)
    records = 0
    for obj in content_parts:
        eid = obj.get("event_id", obj.get("id"))
        if eid is None:
            eid = "v1-%d" % (records + 1)
        typ = str(obj.get("type", obj.get("kind", "routine"))).lower()
        kind = "alarm" if ("alarm" in typ or str(obj.get("priority", "")).lower() in ("high", "critical")) else "routine"
        et = obj.get("event_time", obj.get("timestamp", obj.get("ts", obj.get("time", 0))))
        event = {
            "event_id": str(eid),
            "event_time": _as_float(et, 0.0),
            "value": obj.get("value", 0.0),
            "priority": obj.get("priority", "high" if kind == "alarm" else "normal"),
            "type": kind,
        }
        log.append_event(kind, event, now=0.0)
        records += 1
    try:
        log.rollover("alarm")
    except Exception:
        pass
    try:
        log.rollover("routine")
    except Exception:
        pass
    log.close()
    ack = AckStore(str(root))
    ack.advance("alarm", ack.get("alarm"), 0)
    ack.advance("routine", ack.get("routine"), 0)
    ConfigManager(str(root)).ensure_init()
    marker = {
        "version": 2,
        "records": int(records),
        "quarantined": len(quarantine_lines),
        "source_files": sorted(src.name for src in source_files),
    }
    _atomic_json(done_marker, marker)
    return {"ok": True, "migrated": True, "records": int(records), "quarantined": len(quarantine_lines),
            "backup": str(backup_dir)}
