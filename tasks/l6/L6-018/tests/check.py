import sys
import os
import json
import time
import hashlib
import tempfile
import subprocess
from pathlib import Path


class AbortStage(Exception):
    pass


def main():
    if len(sys.argv) != 2:
        print(json.dumps({
            "pass": False,
            "checks": [],
            "failures": ["usage: python3 check.py <workspace_dir>"]
        }, ensure_ascii=False))
        return 1

    workspace = Path(sys.argv[1]).resolve()
    checks = []
    failures = []

    def check(name, condition, message=""):
        ok = bool(condition)
        checks.append({"name": name, "pass": ok})
        if not ok:
            failures.append(f"{name}: {message or 'condition failed'}")
        return ok

    def need(name, condition, message=""):
        if not check(name, condition, message):
            raise AbortStage(name)

    def clean_env(extra=None):
        env = os.environ.copy()
        for key in (
            "PATROL_CRASH_POINT",
            "PATROL_FAIL_SERVICES",
            "PATROL_LOCK_HOLD_MS",
        ):
            env.pop(key, None)

        old_pythonpath = env.get("PYTHONPATH")
        py_path = str(workspace)
        if old_pythonpath:
            py_path = py_path + os.pathsep + old_pythonpath
        env["PYTHONPATH"] = py_path
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        if extra:
            env.update({str(k): str(v) for k, v in extra.items()})
        return env

    def command_args(root, args):
        return [sys.executable, "-m", "patrol"] + list(args[:-2]) + [
            "--root", str(root)
        ] + list(args[-2:]) if False else None

    def run_cli(root, args, extra_env=None, timeout=20):
        full = [sys.executable, "-m", "patrol"] + list(args)
        return subprocess.run(
            full,
            cwd=str(workspace),
            env=clean_env(extra_env),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def tick(root, now, label, extra_env=None, expected_rc=0):
        proc = run_cli(
            root,
            ["tick", "--root", str(root), "--now", str(now)],
            extra_env=extra_env,
            timeout=20,
        )
        need(
            f"{label}.exit_{expected_rc}",
            proc.returncode == expected_rc,
            f"rc={proc.returncode}, expected={expected_rc}, "
            f"stdout={proc.stdout[:300]!r}, stderr={proc.stderr[:300]!r}",
        )
        return proc

    def get_status(root, label):
        proc = run_cli(
            root,
            ["status", "--root", str(root), "--json"],
            timeout=20,
        )
        need(
            f"{label}.status_exit0",
            proc.returncode == 0,
            f"rc={proc.returncode}, stderr={proc.stderr[:300]!r}",
        )
        try:
            data = json.loads(proc.stdout)
        except Exception as exc:
            need(
                f"{label}.status_json",
                False,
                f"invalid JSON: {exc}; stdout={proc.stdout[:300]!r}",
            )
            raise AbortStage()
        need(
            f"{label}.status_shape",
            isinstance(data, dict)
            and isinstance(data.get("services"), list)
            and isinstance(data.get("incidents"), dict),
            f"unexpected status object: {data!r}",
        )
        inc = data.get("incidents", {})
        need(
            f"{label}.status_incident_counts",
            all(k in inc for k in ("open", "escalated", "closed")),
            f"missing incident count keys: {inc!r}",
        )
        return data

    def get_service(status_data, service_name, label):
        services = status_data.get("services", [])
        matches = [
            item for item in services
            if isinstance(item, dict) and item.get("service") == service_name
        ]
        need(
            f"{label}.service_{service_name}_present",
            len(matches) == 1,
            f"found {len(matches)} entries for {service_name}",
        )
        entry = matches[0]
        required = (
            "service",
            "status",
            "consecutive_failures",
            "active_incident_id",
            "cooldown_until",
            "repair_attempts",
            "acked",
        )
        need(
            f"{label}.service_{service_name}_schema",
            all(k in entry for k in required),
            f"missing keys in service entry: {entry!r}",
        )
        return entry

    def get_events(root, label):
        proc = run_cli(
            root,
            ["events", "--root", str(root), "--json"],
            timeout=20,
        )
        need(
            f"{label}.events_exit0",
            proc.returncode == 0,
            f"rc={proc.returncode}, stderr={proc.stderr[:300]!r}",
        )
        try:
            events = json.loads(proc.stdout)
        except Exception as exc:
            need(
                f"{label}.events_json",
                False,
                f"invalid JSON: {exc}; stdout={proc.stdout[:300]!r}",
            )
            raise AbortStage()
        need(
            f"{label}.events_is_list",
            isinstance(events, list),
            f"events output is not a list: {type(events).__name__}",
        )
        required = ("seq", "type", "service", "incident_id", "at", "detail")
        schema_ok = all(
            isinstance(e, dict) and all(k in e for k in required)
            for e in events
        )
        need(
            f"{label}.events_schema",
            schema_ok,
            f"invalid event object(s): {events!r}",
        )
        return events

    def event_seq_continuous(events, label):
        seqs = [e.get("seq") for e in events]
        expected = list(range(1, len(events) + 1))
        return check(
            f"{label}.seq_continuous",
            seqs == expected,
            f"seqs={seqs!r}, expected={expected!r}",
        )

    def physical_events_log_check(root, label, expected_len):
        path = Path(root) / "state" / "events.jsonl"
        need(
            f"{label}.events_jsonl_exists",
            path.is_file(),
            f"missing {path}",
        )
        try:
            raw_lines = [
                line for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            parsed = [json.loads(line) for line in raw_lines]
        except Exception as exc:
            need(
                f"{label}.events_jsonl_parse",
                False,
                f"cannot parse events.jsonl: {exc}",
            )
            raise AbortStage()
        need(
            f"{label}.events_jsonl_count",
            len(parsed) == expected_len,
            f"file has {len(parsed)} lines, expected {expected_len}",
        )
        seqs = [e.get("seq") if isinstance(e, dict) else None for e in parsed]
        check(
            f"{label}.events_jsonl_seq",
            seqs == list(range(1, expected_len + 1)),
            f"seqs={seqs!r}",
        )

    def get_actions(root, service_name, label):
        path = Path(root) / "services" / service_name / "actions.log"
        if not path.exists():
            return []
        try:
            lines = [
                line for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            actions = [json.loads(line) for line in lines]
        except Exception as exc:
            need(
                f"{label}.actions_log_parse",
                False,
                f"invalid actions.log: {exc}",
            )
            raise AbortStage()
        need(
            f"{label}.actions_log_schema",
            all(
                isinstance(a, dict)
                and "incident_id" in a
                and "attempt" in a
                and "at" in a
                for a in actions
            ),
            f"invalid action entries: {actions!r}",
        )
        return actions

    def load_incident(root, incident_id, label):
        path = Path(root) / "state" / "incidents" / f"{incident_id}.json"
        need(
            f"{label}.incident_file_{incident_id}",
            path.is_file(),
            f"missing {path}",
        )
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            need(
                f"{label}.incident_json_{incident_id}",
                False,
                f"invalid incident JSON: {exc}",
            )
            raise AbortStage()
        need(
            f"{label}.incident_object_{incident_id}",
            isinstance(data, dict),
            f"incident file is not an object: {data!r}",
        )
        return data

    def empty_value(value):
        return value is None or value == "" or value == 0

    def fingerprint(service, error_code):
        return hashlib.sha256(
            f"{service}:{error_code}".encode("utf-8")
        ).hexdigest()[:16]

    def write_config(root, threshold=None, cooldown=None, max_attempts=None):
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        cfg = {}
        if threshold is not None:
            cfg["threshold"] = threshold
        if cooldown is not None:
            cfg["cooldown_seconds"] = cooldown
        if max_attempts is not None:
            cfg["max_repair_attempts"] = max_attempts
        (root / "config.json").write_text(
            json.dumps(cfg), encoding="utf-8"
        )

    def write_health(root, service, status_value, error_code=""):
        directory = Path(root) / "services" / service
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "health.json").write_text(
            json.dumps({"status": status_value, "error_code": error_code}),
            encoding="utf-8",
        )

    def write_invalid_health(root, service, raw_text):
        directory = Path(root) / "services" / service
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "health.json").write_text(raw_text, encoding="utf-8")

    def reproduce_stage1(root):
        write_config(root, 3, 60, 2)
        write_health(root, "svc-a", "error", "E1")

        for now, expected_failures in ((100, 1), (110, 2)):
            tick(root, now, f"s1.tick{now}")
            events = get_events(root, f"s1.after{now}")
            check(
                f"s1.after{now}.no_events",
                len(events) == 0,
                f"unexpected events: {events!r}",
            )
            status_data = get_status(root, f"s1.after{now}")
            svc = get_service(status_data, "svc-a", f"s1.after{now}")
            check(
                f"s1.after{now}.consecutive_{expected_failures}",
                svc.get("consecutive_failures") == expected_failures,
                f"consecutive_failures={svc.get('consecutive_failures')!r}",
            )
            check(
                f"s1.after{now}.active_empty",
                empty_value(svc.get("active_incident_id")),
                f"active_incident_id={svc.get('active_incident_id')!r}",
            )

        tick(root, 120, "s1.tick120")
        events = get_events(root, "s1.after120")
        check("s1.tick120.one_event", len(events) == 1, f"events={events!r}")
        if events:
            e = events[0]
            check("s1.tick120.opened_type", e.get("type") == "incident_opened")
            check("s1.tick120.opened_seq1", e.get("seq") == 1)
            check("s1.tick120.opened_at120", e.get("at") == 120)
            check("s1.tick120.opened_service", e.get("service") == "svc-a")
        status_data = get_status(root, "s1.after120")
        svc = get_service(status_data, "svc-a", "s1.after120")
        id1 = svc.get("active_incident_id")
        check("s1.tick120.active_nonempty", bool(id1), f"id={id1!r}")
        check("s1.tick120.repair_attempts0", svc.get("repair_attempts") == 0)
        check(
            "s1.tick120.open_count1",
            status_data["incidents"].get("open") == 1,
            f"incidents={status_data['incidents']!r}",
        )
        actions = get_actions(root, "svc-a", "s1.after120")
        check("s1.tick120.no_actions", len(actions) == 0, f"actions={actions!r}")

        if id1:
            inc1 = load_incident(root, id1, "s1.after120")
            check(
                "s1.incident1.error_code",
                inc1.get("error_code") == "E1",
                f"error_code={inc1.get('error_code')!r}",
            )
            check(
                "s1.incident1.fingerprint",
                inc1.get("fingerprint") == fingerprint("svc-a", "E1"),
                f"fingerprint={inc1.get('fingerprint')!r}",
            )
            check(
                "s1.incident1.created_at120",
                inc1.get("created_at") == 120,
                f"created_at={inc1.get('created_at')!r}",
            )
            check(
                "s1.incident1.acked_false",
                inc1.get("acked") is False,
                f"acked={inc1.get('acked')!r}",
            )

        event_seq_continuous(events, "s1.after120")

        tick(root, 130, "s1.tick130")
        events = get_events(root, "s1.after130")
        check("s1.tick130.two_events", len(events) == 2, f"events={events!r}")
        if len(events) >= 2:
            e = events[1]
            check("s1.tick130.repair_type", e.get("type") == "repair_attempt")
            check("s1.tick130.repair_seq2", e.get("seq") == 2)
            check("s1.tick130.repair_at130", e.get("at") == 130)
            detail = e.get("detail")
            check(
                "s1.tick130.repair_detail",
                isinstance(detail, dict)
                and detail.get("attempt") == 1
                and detail.get("success") is True,
                f"detail={detail!r}",
            )
        status_data = get_status(root, "s1.after130")
        svc = get_service(status_data, "svc-a", "s1.after130")
        check("s1.tick130.repair_attempts1", svc.get("repair_attempts") == 1)
        check(
            "s1.tick130.cooldown190",
            svc.get("cooldown_until") == 190,
            f"cooldown_until={svc.get('cooldown_until')!r}",
        )
        actions = get_actions(root, "svc-a", "s1.after130")
        check("s1.tick130.one_action", len(actions) == 1)
        if actions:
            a = actions[0]
            check("s1.tick130.action_attempt1", a.get("attempt") == 1)
            check("s1.tick130.action_at130", a.get("at") == 130)
            check("s1.tick130.action_incident", a.get("incident_id") == id1)

        tick(root, 150, "s1.tick150")
        events_150 = get_events(root, "s1.after150")
        actions_150 = get_actions(root, "svc-a", "s1.after150")
        check("s1.tick150.events_unchanged", len(events_150) == 2)
        check("s1.tick150.actions_unchanged", len(actions_150) == 1)

        tick(root, 190, "s1.tick190")
        events = get_events(root, "s1.after190")
        check("s1.tick190.three_events", len(events) == 3, f"events={events!r}")
        if len(events) >= 3:
            e = events[2]
            check("s1.tick190.repair_type", e.get("type") == "repair_attempt")
            check("s1.tick190.repair_seq3", e.get("seq") == 3)
            check("s1.tick190.repair_at190", e.get("at") == 190)
            detail = e.get("detail")
            check(
                "s1.tick190.repair_detail",
                isinstance(detail, dict)
                and detail.get("attempt") == 2
                and detail.get("success") is True,
                f"detail={detail!r}",
            )
        status_data = get_status(root, "s1.after190")
        svc = get_service(status_data, "svc-a", "s1.after190")
        check("s1.tick190.repair_attempts2", svc.get("repair_attempts") == 2)
        check(
            "s1.tick190.cooldown250",
            svc.get("cooldown_until") == 250,
            f"cooldown_until={svc.get('cooldown_until')!r}",
        )
        actions = get_actions(root, "svc-a", "s1.after190")
        check("s1.tick190.two_actions", len(actions) == 2)
        check(
            "s1.tick190.action_attempts",
            [a.get("attempt") for a in actions] == [1, 2],
            f"actions={actions!r}",
        )
        check(
            "s1.tick190.action_times",
            [a.get("at") for a in actions] == [130, 190],
            f"actions={actions!r}",
        )

        tick(root, 250, "s1.tick250")
        events = get_events(root, "s1.after250")
        check("s1.tick250.four_events", len(events) == 4, f"events={events!r}")
        if len(events) >= 4:
            e = events[3]
            check("s1.tick250.escalated_type", e.get("type") == "incident_escalated")
            check("s1.tick250.escalated_seq4", e.get("seq") == 4)
            check("s1.tick250.escalated_at250", e.get("at") == 250)
        status_data = get_status(root, "s1.after250")
        check(
            "s1.tick250.escalated_count1",
            status_data["incidents"].get("escalated") == 1,
            f"incidents={status_data['incidents']!r}",
        )
        if id1:
            inc1 = load_incident(root, id1, "s1.after250")
            check(
                "s1.tick250.incident_status_escalated",
                inc1.get("status") == "escalated",
                f"status={inc1.get('status')!r}",
            )

        tick(root, 260, "s1.tick260")
        events = get_events(root, "s1.after260")
        actions = get_actions(root, "svc-a", "s1.after260")
        check("s1.tick260.no_new_events", len(events) == 4)
        check("s1.tick260.no_new_actions", len(actions) == 2)
        status_data = get_status(root, "s1.after260")
        check(
            "s1.tick260.still_escalated",
            status_data["incidents"].get("escalated") == 1,
            f"incidents={status_data['incidents']!r}",
        )
        event_seq_continuous(events, "s1.after260")
        check(
            "s1.after260.types",
            [e.get("type") for e in events] == [
                "incident_opened",
                "repair_attempt",
                "repair_attempt",
                "incident_escalated",
            ],
            f"types={[e.get('type') for e in events]!r}",
        )
        physical_events_log_check(root, "s1", 4)

        return id1

    def reproduce_stage2(root, id1):
        write_health(root, "svc-a", "ok", "")
        tick(root, 270, "s2.tick270")
        events = get_events(root, "s2.after270")
        check("s2.tick270.five_events", len(events) == 5)
        if len(events) >= 5:
            e = events[4]
            check("s2.tick270.closed_type", e.get("type") == "incident_closed")
            check("s2.tick270.closed_seq5", e.get("seq") == 5)
            check("s2.tick270.closed_at270", e.get("at") == 270)
            check("s2.tick270.closed_id1", e.get("incident_id") == id1)
        status_data = get_status(root, "s2.after270")
        svc = get_service(status_data, "svc-a", "s2.after270")
        check(
            "s2.tick270.active_empty",
            empty_value(svc.get("active_incident_id")),
            f"active={svc.get('active_incident_id')!r}",
        )
        check(
            "s2.tick270.consecutive0",
            svc.get("consecutive_failures") == 0,
        )
        check(
            "s2.tick270.repair_attempts_cleared",
            svc.get("repair_attempts") == 0,
        )
        check(
            "s2.tick270.cooldown_cleared",
            empty_value(svc.get("cooldown_until")),
            f"cooldown_until={svc.get('cooldown_until')!r}",
        )
        check(
            "s2.tick270.closed_count1",
            status_data["incidents"].get("closed") == 1
            and status_data["incidents"].get("open") == 0
            and status_data["incidents"].get("escalated") == 0,
            f"incidents={status_data['incidents']!r}",
        )
        if id1:
            inc1 = load_incident(root, id1, "s2.after270")
            check(
                "s2.incident1.closed_at270",
                inc1.get("closed_at") == 270,
                f"closed_at={inc1.get('closed_at')!r}",
            )

        write_health(root, "svc-a", "error", "E2")
        for now, expected_failures in ((300, 1), (310, 2)):
            tick(root, now, f"s2.tick{now}")
            events_now = get_events(root, f"s2.after{now}")
            check(f"s2.tick{now}.no_new_event", len(events_now) == 5)
            status_now = get_status(root, f"s2.after{now}")
            svc_now = get_service(status_now, "svc-a", f"s2.after{now}")
            check(
                f"s2.tick{now}.consecutive_{expected_failures}",
                svc_now.get("consecutive_failures") == expected_failures,
                f"consecutive={svc_now.get('consecutive_failures')!r}",
            )

        tick(root, 320, "s2.tick320")
        events = get_events(root, "s2.after320")
        check("s2.tick320.six_events", len(events) == 6)
        id2 = None
        if len(events) >= 6:
            e = events[5]
            check("s2.tick320.opened_type", e.get("type") == "incident_opened")
            check("s2.tick320.opened_seq6", e.get("seq") == 6)
            check("s2.tick320.opened_at320", e.get("at") == 320)
            id2 = e.get("incident_id")
        check("s2.tick320.new_id_nonempty", bool(id2))
        check("s2.tick320.id_differs", id2 != id1, f"id1={id1!r}, id2={id2!r}")

        status_data = get_status(root, "s2.after320")
        svc = get_service(status_data, "svc-a", "s2.after320")
        check("s2.tick320.active_id2", svc.get("active_incident_id") == id2)
        check("s2.tick320.repair0", svc.get("repair_attempts") == 0)
        check(
            "s2.tick320.open1_closed1",
            status_data["incidents"].get("open") == 1
            and status_data["incidents"].get("closed") == 1,
            f"incidents={status_data['incidents']!r}",
        )
        actions = get_actions(root, "svc-a", "s2.after320")
        check("s2.tick320.actions_still2", len(actions) == 2)

        if id2:
            inc2 = load_incident(root, id2, "s2.after320")
            check(
                "s2.incident2.error_code_E2",
                inc2.get("error_code") == "E2",
                f"error_code={inc2.get('error_code')!r}",
            )
            check(
                "s2.incident2.fingerprint",
                inc2.get("fingerprint") == fingerprint("svc-a", "E2"),
                f"fingerprint={inc2.get('fingerprint')!r}",
            )
            check(
                "s2.incident2.created_at320",
                inc2.get("created_at") == 320,
            )
            check(
                "s2.incident2.acked_false",
                inc2.get("acked") is False,
            )

        need("s2.id2_available", bool(id2), "second incident id missing")

        ack_proc = run_cli(
            root,
            [
                "ack",
                "--root", str(root),
                "--incident", str(id2),
                "--now", "330",
            ],
            timeout=20,
        )
        need(
            "s2.ack.valid_exit0",
            ack_proc.returncode == 0,
            f"rc={ack_proc.returncode}, stderr={ack_proc.stderr[:300]!r}",
        )
        events = get_events(root, "s2.after_ack")
        check("s2.ack.seven_events", len(events) == 7, f"events={events!r}")
        if len(events) >= 7:
            e = events[6]
            check("s2.ack.event_type", e.get("type") == "incident_acked")
            check("s2.ack.event_seq7", e.get("seq") == 7)
            check("s2.ack.event_at330", e.get("at") == 330)
            check("s2.ack.event_incident", e.get("incident_id") == id2)
        status_data = get_status(root, "s2.after_ack")
        svc = get_service(status_data, "svc-a", "s2.after_ack")
        check("s2.ack.status_acked_true", svc.get("acked") is True)
        inc2 = load_incident(root, id2, "s2.after_ack")
        check("s2.ack.incident_acked_true", inc2.get("acked") is True)

        for now in (340, 400):
            tick(root, now, f"s2.tick{now}")
            events_now = get_events(root, f"s2.after{now}")
            actions_now = get_actions(root, "svc-a", f"s2.after{now}")
            check(f"s2.tick{now}.no_events", len(events_now) == 7)
            check(f"s2.tick{now}.no_actions", len(actions_now) == 2)
            check(
                f"s2.tick{now}.no_repair_or_escalate",
                not any(
                    e.get("type") in ("repair_attempt", "incident_escalated")
                    and e.get("seq", 0) > 7
                    for e in events_now
                ),
            )
            status_now = get_status(root, f"s2.after{now}")
            svc_now = get_service(status_now, "svc-a", f"s2.after{now}")
            check(f"s2.tick{now}.still_acked", svc_now.get("acked") is True)

        write_health(root, "svc-a", "ok", "")
        tick(root, 410, "s2.tick410")
        events = get_events(root, "s2.after410")
        check("s2.tick410.eight_events", len(events) == 8)
        if len(events) >= 8:
            e = events[7]
            check("s2.tick410.closed_type", e.get("type") == "incident_closed")
            check("s2.tick410.closed_seq8", e.get("seq") == 8)
            check("s2.tick410.closed_at410", e.get("at") == 410)
            check("s2.tick410.closed_id2", e.get("incident_id") == id2)
        status_data = get_status(root, "s2.after410")
        svc = get_service(status_data, "svc-a", "s2.after410")
        check(
            "s2.tick410.active_empty",
            empty_value(svc.get("active_incident_id")),
        )
        check(
            "s2.tick410.consecutive0",
            svc.get("consecutive_failures") == 0,
        )
        check(
            "s2.tick410.closed_count2",
            status_data["incidents"].get("closed") == 2
            and status_data["incidents"].get("open") == 0
            and status_data["incidents"].get("escalated") == 0,
            f"incidents={status_data['incidents']!r}",
        )
        actions = get_actions(root, "svc-a", "s2.after410")
        check("s2.tick410.actions_still2", len(actions) == 2)
        event_seq_continuous(events, "s2.after410")

        ack_closed = run_cli(
            root,
            [
                "ack",
                "--root", str(root),
                "--incident", str(id2),
                "--now", "420",
            ],
            timeout=20,
        )
        check(
            "s2.ack_closed.exit2",
            ack_closed.returncode == 2,
            f"rc={ack_closed.returncode}",
        )
        ack_missing = run_cli(
            root,
            [
                "ack",
                "--root", str(root),
                "--incident", "definitely-no-such-incident",
                "--now", "421",
            ],
            timeout=20,
        )
        check(
            "s2.ack_missing.exit2",
            ack_missing.returncode == 2,
            f"rc={ack_missing.returncode}",
        )
        events_after_bad_ack = get_events(root, "s2.after_bad_ack")
        check("s2.bad_ack.no_events", len(events_after_bad_ack) == 8)

    def reproduce_stage3(root):
        write_config(root, 1, 60, 2)
        write_health(root, "svc-b", "error", "E9")

        tick(root, 1000, "s3.tick1000")
        events = get_events(root, "s3.after1000")
        check("s3.tick1000.one_event", len(events) == 1)
        if events:
            check("s3.tick1000.opened", events[0].get("type") == "incident_opened")
            check("s3.tick1000.seq1", events[0].get("seq") == 1)
        status_data = get_status(root, "s3.after1000")
        svc = get_service(status_data, "svc-b", "s3.after1000")
        incident_id = svc.get("active_incident_id")
        check("s3.tick1000.active_nonempty", bool(incident_id))
        check("s3.tick1000.repair0", svc.get("repair_attempts") == 0)
        actions = get_actions(root, "svc-b", "s3.after1000")
        check("s3.tick1000.no_actions", len(actions) == 0)

        tick(
            root,
            1010,
            "s3.crash_after_action",
            extra_env={"PATROL_CRASH_POINT": "after_action"},
            expected_rc=17,
        )
        actions = get_actions(root, "svc-b", "s3.after_action_crash")
        check(
            "s3.after_action_crash.actions1",
            len(actions) == 1,
            f"actions={actions!r}",
        )
        if actions:
            check(
                "s3.after_action_crash.action_attempt1",
                actions[0].get("attempt") == 1,
            )

        tick(root, 1011, "s3.recover_after_action")
        actions = get_actions(root, "svc-b", "s3.recovered_action")
        check(
            "s3.recovered_action.actions_still1",
            len(actions) == 1,
            f"actions={actions!r}",
        )
        events = get_events(root, "s3.recovered_action")
        check("s3.recovered_action.two_events", len(events) == 2)
        repair_events = [
            e for e in events
            if e.get("type") == "repair_attempt"
            and e.get("incident_id") == incident_id
        ]
        check(
            "s3.recovered_action.repair_event_count1",
            len(repair_events) == 1,
            f"repair_events={repair_events!r}",
        )
        if repair_events:
            detail = repair_events[0].get("detail")
            check(
                "s3.recovered_action.repair_detail",
                isinstance(detail, dict)
                and detail.get("attempt") == 1
                and detail.get("success") is True,
                f"detail={detail!r}",
            )
        event_seq_continuous(events, "s3.recovered_action")
        status_data = get_status(root, "s3.recovered_action")
        svc = get_service(status_data, "svc-b", "s3.recovered_action")
        check(
            "s3.recovered_action.repair_attempts1",
            svc.get("repair_attempts") == 1,
            f"repair_attempts={svc.get('repair_attempts')!r}",
        )
        check(
            "s3.recovered_action.cooldown1071",
            svc.get("cooldown_until") == 1071,
            f"cooldown_until={svc.get('cooldown_until')!r}",
        )

        tick(
            root,
            1200,
            "s3.crash_after_event",
            extra_env={"PATROL_CRASH_POINT": "after_event"},
            expected_rc=17,
        )
        actions = get_actions(root, "svc-b", "s3.after_event_crash")
        check(
            "s3.after_event_crash.actions2",
            len(actions) == 2,
            f"actions={actions!r}",
        )

        tick(root, 1201, "s3.recover_after_event")
        actions = get_actions(root, "svc-b", "s3.recovered_event")
        check(
            "s3.recovered_event.actions2",
            len(actions) == 2,
            f"actions={actions!r}",
        )
        check(
            "s3.recovered_event.unique_attempts",
            [a.get("attempt") for a in actions] == [1, 2],
            f"actions={actions!r}",
        )
        events = get_events(root, "s3.recovered_event")
        repair_events = [
            e for e in events
            if e.get("type") == "repair_attempt"
            and e.get("incident_id") == incident_id
        ]
        check(
            "s3.recovered_event.repair_event_count2",
            len(repair_events) == 2,
            f"repair_events={repair_events!r}",
        )
        event_seq_continuous(events, "s3.recovered_event")
        status_data = get_status(root, "s3.recovered_event")
        svc = get_service(status_data, "svc-b", "s3.recovered_event")
        check(
            "s3.recovered_event.repair_attempts2",
            svc.get("repair_attempts") == 2,
            f"repair_attempts={svc.get('repair_attempts')!r}",
        )

        tick(
            root,
            1300,
            "s3.crash_after_detect",
            extra_env={"PATROL_CRASH_POINT": "after_detect"},
            expected_rc=17,
        )
        tick(root, 1301, "s3.recover_after_detect")

        actions = get_actions(root, "svc-b", "s3.final")
        check(
            "s3.final.actions2",
            len(actions) == 2,
            f"actions={actions!r}",
        )
        check(
            "s3.final.unique_actions",
            sorted(a.get("attempt") for a in actions) == [1, 2],
            f"actions={actions!r}",
        )
        events = get_events(root, "s3.final")
        escalated = [
            e for e in events if e.get("type") == "incident_escalated"
        ]
        check(
            "s3.final.escalated_count1",
            len(escalated) == 1,
            f"escalated={escalated!r}",
        )
        check(
            "s3.final.repair_event_count2",
            len([
                e for e in events
                if e.get("type") == "repair_attempt"
                and e.get("incident_id") == incident_id
            ]) == 2,
        )
        event_seq_continuous(events, "s3.final")
        check(
            "s3.final.seq_1_to_4",
            [e.get("seq") for e in events] == [1, 2, 3, 4],
            f"seqs={[e.get('seq') for e in events]!r}",
        )
        status_data = get_status(root, "s3.final")
        check(
            "s3.final.status_escalated",
            status_data["incidents"].get("escalated") == 1,
            f"incidents={status_data['incidents']!r}",
        )
        svc = get_service(status_data, "svc-b", "s3.final")
        check(
            "s3.final.status_repair_attempts2",
            svc.get("repair_attempts") == 2,
        )
        physical_events_log_check(root, "s3", 4)

    def reproduce_stage4(root):
        write_config(root, 1, 60, 2)
        write_health(root, "svc-c", "error", "EC")

        full_first = [
            sys.executable, "-m", "patrol",
            "tick", "--root", str(root), "--now", "2000",
        ]
        env_first = clean_env({"PATROL_LOCK_HOLD_MS": "3000"})
        first = subprocess.Popen(
            full_first,
            cwd=str(workspace),
            env=env_first,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        second = None
        try:
            start = time.monotonic()
            lock_path = Path(root) / "state" / "LOCK"
            while (not lock_path.exists()) and (time.monotonic() - start < 0.18):
                time.sleep(0.005)

            elapsed = time.monotonic() - start
            extra_wait = min(0.03, max(0.0, 0.19 - elapsed))
            if extra_wait > 0:
                time.sleep(extra_wait)

            full_second = [
                sys.executable, "-m", "patrol",
                "tick", "--root", str(root), "--now", "2001",
            ]
            second = subprocess.Popen(
                full_second,
                cwd=str(workspace),
                env=clean_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                out2, err2 = second.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                second.kill()
                out2, err2 = second.communicate()
                need(
                    "s4.second.no_timeout",
                    False,
                    "second tick did not finish within 10 seconds",
                )
            check(
                "s4.second.exit3",
                second.returncode == 3,
                f"rc={second.returncode}, stdout={out2[:200]!r}, stderr={err2[:200]!r}",
            )
            first_stderr_line = err2.splitlines()[0] if err2.splitlines() else ""
            check(
                "s4.second.stderr_LOCKED",
                first_stderr_line.startswith("LOCKED:"),
                f"stderr first line={first_stderr_line!r}",
            )

            try:
                out1, err1 = first.communicate(timeout=12)
            except subprocess.TimeoutExpired:
                first.kill()
                out1, err1 = first.communicate()
                need(
                    "s4.first.no_timeout",
                    False,
                    "first tick did not finish within 12 seconds",
                )
            check(
                "s4.first.exit0",
                first.returncode == 0,
                f"rc={first.returncode}, stderr={err1[:300]!r}",
            )
        finally:
            if second is not None and second.poll() is None:
                second.kill()
                second.wait(timeout=5)
            if first.poll() is None:
                first.kill()
                first.wait(timeout=5)

        status_data = get_status(root, "s4.after_lock")
        get_service(status_data, "svc-c", "s4.after_lock")

    def extra_invalid_and_failed_action(root):
        write_config(root, 1, 60, 2)
        write_invalid_health(root, "svc-d", "{not valid json")
        tick(root, 100, "extra_invalid.tick100")
        status_data = get_status(root, "extra_invalid.after100")
        svc = get_service(status_data, "svc-d", "extra_invalid.after100")
        incident_id = svc.get("active_incident_id")
        need(
            "extra_invalid.active_nonempty",
            bool(incident_id),
            f"active={incident_id!r}",
        )
        inc = load_incident(root, incident_id, "extra_invalid.after100")
        check(
            "extra_invalid.error_code_HEALTH_INVALID",
            inc.get("error_code") == "HEALTH_INVALID",
            f"error_code={inc.get('error_code')!r}",
        )
        check(
            "extra_invalid.fingerprint_HEALTH_INVALID",
            inc.get("fingerprint") == fingerprint("svc-d", "HEALTH_INVALID"),
            f"fingerprint={inc.get('fingerprint')!r}",
        )

        tick(
            root,
            110,
            "extra_invalid.tick110",
            extra_env={"PATROL_FAIL_SERVICES": "other,svc-d"},
        )
        events = get_events(root, "extra_invalid.after110")
        repair_events = [
            e for e in events if e.get("type") == "repair_attempt"
        ]
        check(
            "extra_invalid.failed_action_event",
            len(repair_events) == 1
            and isinstance(repair_events[0].get("detail"), dict)
            and repair_events[0]["detail"].get("attempt") == 1
            and repair_events[0]["detail"].get("success") is False,
            f"repair_events={repair_events!r}",
        )
        actions = get_actions(root, "svc-d", "extra_invalid.after110")
        check(
            "extra_invalid.failed_action_logged",
            len(actions) == 1
            and actions[0].get("attempt") == 1
            and actions[0].get("at") == 110,
            f"actions={actions!r}",
        )
        status_data = get_status(root, "extra_invalid.after110")
        svc = get_service(status_data, "svc-d", "extra_invalid.after110")
        check(
            "extra_invalid.failed_attempt_counts",
            svc.get("repair_attempts") == 1
            and svc.get("cooldown_until") == 170,
            f"service={svc!r}",
        )

    def extra_missing_health(root):
        write_config(root, 1, 60, 2)
        directory = Path(root) / "services" / "svc-missing"
        directory.mkdir(parents=True, exist_ok=True)
        tick(root, 100, "extra_missing.tick100")
        status_data = get_status(root, "extra_missing.after100")
        svc = get_service(status_data, "svc-missing", "extra_missing.after100")
        incident_id = svc.get("active_incident_id")
        need(
            "extra_missing.active_nonempty",
            bool(incident_id),
            f"active={incident_id!r}",
        )
        inc = load_incident(root, incident_id, "extra_missing.after100")
        check(
            "extra_missing.error_code_HEALTH_INVALID",
            inc.get("error_code") == "HEALTH_INVALID",
            f"error_code={inc.get('error_code')!r}",
        )

    def extra_same_fingerprint_reopen(root):
        write_config(root, 1, 60, 2)
        write_health(root, "svc-e", "error", "E1")
        tick(root, 100, "extra_reopen.tick100")
        status1 = get_status(root, "extra_reopen.after100")
        svc1 = get_service(status1, "svc-e", "extra_reopen.after100")
        id1 = svc1.get("active_incident_id")
        need("extra_reopen.id1", bool(id1), "missing first incident id")

        write_health(root, "svc-e", "ok", "")
        tick(root, 110, "extra_reopen.tick110")
        write_health(root, "svc-e", "error", "E1")
        tick(root, 120, "extra_reopen.tick120")
        status2 = get_status(root, "extra_reopen.after120")
        svc2 = get_service(status2, "svc-e", "extra_reopen.after120")
        id2 = svc2.get("active_incident_id")
        check(
            "extra_reopen.new_incident_after_close",
            bool(id2) and id2 != id1,
            f"id1={id1!r}, id2={id2!r}",
        )
        check(
            "extra_reopen.previous_closed",
            status2["incidents"].get("closed") == 1
            and status2["incidents"].get("open") == 1,
            f"incidents={status2['incidents']!r}",
        )

    def extra_superseded(root):
        write_config(root, 3, 60, 2)
        write_health(root, "svc-f", "error", "E1")
        tick(root, 100, "extra_superseded.tick100")
        tick(root, 110, "extra_superseded.tick110")
        tick(root, 120, "extra_superseded.tick120")
        events_before = get_events(root, "extra_superseded.before_change")
        id1 = events_before[0].get("incident_id") if events_before else None
        need("extra_superseded.id1", bool(id1), f"events={events_before!r}")

        write_health(root, "svc-f", "error", "E2")
        tick(root, 130, "extra_superseded.tick130")
        events = get_events(root, "extra_superseded.after130")
        latest = events[-1] if events else {}
        detail = latest.get("detail")
        detail_text = json.dumps(detail, ensure_ascii=False)
        check(
            "extra_superseded.closed_event",
            latest.get("type") == "incident_closed"
            and latest.get("incident_id") == id1
            and "superseded" in detail_text,
            f"latest={latest!r}",
        )
        status_data = get_status(root, "extra_superseded.after130")
        svc = get_service(status_data, "svc-f", "extra_superseded.after130")
        check(
            "extra_superseded.active_empty",
            empty_value(svc.get("active_incident_id")),
            f"active={svc.get('active_incident_id')!r}",
        )
        check(
            "extra_superseded.consecutive1",
            svc.get("consecutive_failures") == 1,
            f"consecutive={svc.get('consecutive_failures')!r}",
        )

    def extra_default_config(root):
        write_config(root)
        write_health(root, "svc-g", "error", "EG")
        tick(root, 100, "extra_default.tick100")
        tick(root, 110, "extra_default.tick110")
        check(
            "extra_default.no_event_before_3",
            len(get_events(root, "extra_default.after110")) == 0,
        )
        tick(root, 120, "extra_default.tick120")
        status_data = get_status(root, "extra_default.after120")
        svc = get_service(status_data, "svc-g", "extra_default.after120")
        check(
            "extra_default.threshold3_created",
            bool(svc.get("active_incident_id")),
            f"active={svc.get('active_incident_id')!r}",
        )
        tick(root, 130, "extra_default.tick130")
        status_data = get_status(root, "extra_default.after130")
        svc = get_service(status_data, "svc-g", "extra_default.after130")
        check(
            "extra_default.cooldown60",
            svc.get("repair_attempts") == 1
            and svc.get("cooldown_until") == 190,
            f"service={svc!r}",
        )
        tick(root, 190, "extra_default.tick190")
        status_data = get_status(root, "extra_default.after190")
        svc = get_service(status_data, "svc-g", "extra_default.after190")
        check(
            "extra_default.max_attempts2",
            svc.get("repair_attempts") == 2
            and svc.get("cooldown_until") == 250,
            f"service={svc!r}",
        )
        tick(root, 250, "extra_default.tick250")
        status_data = get_status(root, "extra_default.after250")
        check(
            "extra_default.escalated_after_max",
            status_data["incidents"].get("escalated") == 1,
            f"incidents={status_data['incidents']!r}",
        )

    def execute_stage(stage_name, func, *args):
        before = len(failures)
        try:
            func(*args)
        except AbortStage:
            pass
        except subprocess.TimeoutExpired as exc:
            check(f"{stage_name}.timeout", False, str(exc))
        except Exception as exc:
            check(f"{stage_name}.exception", False, repr(exc))
        return len(failures) == before

    with tempfile.TemporaryDirectory(prefix="patrol_accept_") as tmp:
        base = Path(tmp)
        root1 = base / "phase1_2"
        id1 = None

        before_len = len(checks)
        stage1_aborted = False
        try:
            id1 = reproduce_stage1(root1)
        except AbortStage:
            stage1_aborted = True
        except subprocess.TimeoutExpired as exc:
            check("phase1.timeout", False, str(exc))
            stage1_aborted = True
        except Exception as exc:
            check("phase1.exception", False, repr(exc))
            stage1_aborted = True

        stage1_ok = (
            not stage1_aborted
            and all(c["pass"] for c in checks[before_len:])
        )
        if stage1_ok:
            execute_stage("phase2", reproduce_stage2, root1, id1)
        else:
            check(
                "phase2.skipped_due_to_phase1_failure",
                False,
                "phase 1 did not fully pass",
            )

        execute_stage("phase3", reproduce_stage3, base / "phase3")
        execute_stage("phase4", reproduce_stage4, base / "phase4")

        execute_stage(
            "extra_invalid_failed_action",
            extra_invalid_and_failed_action,
            base / "extra_invalid",
        )
        execute_stage(
            "extra_missing_health",
            extra_missing_health,
            base / "extra_missing",
        )
        execute_stage(
            "extra_same_fingerprint_reopen",
            extra_same_fingerprint_reopen,
            base / "extra_reopen",
        )
        execute_stage(
            "extra_superseded",
            extra_superseded,
            base / "extra_superseded",
        )
        execute_stage(
            "extra_default_config",
            extra_default_config,
            base / "extra_default",
        )

    all_pass = bool(checks) and all(c["pass"] for c in checks) and not failures
    result = {
        "pass": all_pass,
        "checks": checks,
        "failures": failures,
    }
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    return 0 if all_pass else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as top_exc:
        sys.stdout.write(json.dumps({
            "pass": False,
            "checks": [],
            "failures": [f"unhandled_top_level_exception: {top_exc!r}"]
        }, ensure_ascii=False) + "\n")
        sys.exit(1)
