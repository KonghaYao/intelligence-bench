import sys
import os
import json
import hashlib
import subprocess
import tempfile
import time
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace


class CheckLog:
    def __init__(self):
        self.checks = []
        self.failures = []

    def check(self, name, condition, detail=""):
        ok = bool(condition)
        self.checks.append({"name": name, "pass": ok})
        if not ok:
            self.failures.append(name if not detail else f"{name}: {detail}")
        return ok

    def exception(self, name, exc):
        self.check(name, False, f"{type(exc).__name__}: {exc}")


def make_env(workspace, extra=None):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(workspace)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("ROLLUPD_CRASH_POINT", None)
    env.pop("ROLLUPD_LOCK_HOLD_MS", None)
    if extra:
        for key, value in extra.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = str(value)
    return env


def run_cli(workspace, args, extra_env=None, timeout=15):
    cmd = [sys.executable, "-m", "rollupd"] + list(args)
    env = make_env(workspace, extra_env)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(workspace),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=timeout,
        )
        return SimpleNamespace(rc=proc.returncode, out=proc.stdout, err=proc.stderr, timeout=False)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        err = exc.stderr if isinstance(exc.stderr, str) else ""
        return SimpleNamespace(
            rc=None,
            out=out or "",
            err=(err or "") + "\nTIMEOUT",
            timeout=True,
        )


def parse_single_json_line(raw):
    if raw is None:
        raise ValueError("stdout is empty")
    lines = raw.splitlines()
    if len(lines) != 1:
        raise ValueError(f"expected exactly one stdout line, got {len(lines)}")
    return json.loads(lines[0])


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_bytes(path):
    return path.read_bytes() if path.exists() and path.is_file() else None


def snapshot_windows(state_dir):
    windows_dir = state_dir / "windows"
    result = {}
    if windows_dir.exists() and windows_dir.is_dir():
        for path in sorted(windows_dir.glob("*.json")):
            result[path.name] = path.read_bytes()
    return result


def snapshot_core(state_dir):
    return {
        "windows": snapshot_windows(state_dir),
        "watermark": read_bytes(state_dir / "watermark.json"),
        "runs": read_bytes(state_dir / "runs.jsonl"),
        "late_events": read_bytes(state_dir / "late" / "events.jsonl"),
        "late_summary": read_bytes(state_dir / "late" / "summary.json"),
    }


def snapshot_tree(root):
    if not root.exists():
        return None
    entries = []
    for path in sorted(root.rglob("*"), key=lambda p: str(p.relative_to(root))):
        rel = str(path.relative_to(root))
        if path.is_dir():
            entries.append(("d", rel, b""))
        elif path.is_file():
            entries.append(("f", rel, path.read_bytes()))
    return entries


def absent_or_empty(path):
    return (not path.exists()) or (path.is_file() and path.stat().st_size == 0)


def nonempty_lines(path):
    if not path.exists() or not path.is_file():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    return [line for line in text.splitlines() if line.strip()]


def write_jsonl(path, events, append=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if append else "w"
    with path.open(mode, encoding="utf-8") as fh:
        for event in events:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def reference_window(events):
    ordered = sorted(events, key=lambda e: (e["ts"], e["event_id"]))
    payload = "".join(
        json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n"
        for event in ordered
    ).encode("utf-8")
    total = 0
    for event in ordered:
        if event["op"] == "add":
            total += event["amount"]
        elif event["op"] == "refund":
            total -= event["amount"]
        else:
            raise ValueError(f"unexpected op: {event['op']}")
    return {
        "window": window_id_for_ts(ordered[0]["ts"]) if ordered else None,
        "count": len(ordered),
        "unique_users": len({event["user"] for event in ordered}),
        "total_amount": total,
        "events_sha256": hashlib.sha256(payload).hexdigest(),
        "event_ids": sorted(event["event_id"] for event in ordered),
    }


def window_id_for_ts(ts):
    dt = datetime.fromtimestamp(int(ts), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H")


def validate_window_file(log, prefix, state_dir, window_id, expected):
    path = state_dir / "windows" / f"{window_id}.json"
    if not log.check(f"{prefix}.{window_id}.exists", path.is_file(), f"missing {path}"):
        return None
    try:
        actual = read_json(path)
    except Exception as exc:
        log.check(f"{prefix}.{window_id}.json", False, str(exc))
        return None

    expected_keys = {
        "window",
        "count",
        "unique_users",
        "total_amount",
        "events_sha256",
        "event_ids",
    }
    log.check(
        f"{prefix}.{window_id}.keys",
        set(actual.keys()) == expected_keys,
        f"keys={sorted(actual.keys())}",
    )
    log.check(
        f"{prefix}.{window_id}.window",
        actual.get("window") == window_id,
        f"got={actual.get('window')!r}",
    )
    log.check(
        f"{prefix}.{window_id}.count",
        actual.get("count") == expected["count"],
        f"got={actual.get('count')!r}, expected={expected['count']!r}",
    )
    log.check(
        f"{prefix}.{window_id}.unique_users",
        actual.get("unique_users") == expected["unique_users"],
        f"got={actual.get('unique_users')!r}, expected={expected['unique_users']!r}",
    )
    log.check(
        f"{prefix}.{window_id}.total_amount",
        actual.get("total_amount") == expected["total_amount"],
        f"got={actual.get('total_amount')!r}, expected={expected['total_amount']!r}",
    )
    log.check(
        f"{prefix}.{window_id}.events_sha256",
        actual.get("events_sha256") == expected["events_sha256"],
        f"got={actual.get('events_sha256')!r}, expected={expected['events_sha256']!r}",
    )
    log.check(
        f"{prefix}.{window_id}.event_ids",
        actual.get("event_ids") == expected["event_ids"],
        f"got={actual.get('event_ids')!r}, expected={expected['event_ids']!r}",
    )
    return actual


def cmd_detail(res):
    out = (res.out or "")[:240]
    err = (res.err or "")[:400]
    return f"rc={res.rc}, stdout={out!r}, stderr={err!r}"


def main():
    log = CheckLog()
    if len(sys.argv) != 2:
        log.check("arguments.workspace_dir", False, "usage: python3 check.py <workspace_dir>")
        print(json.dumps({"pass": False, "checks": log.checks, "failures": log.failures}, ensure_ascii=False))
        return 1

    workspace = Path(sys.argv[1]).resolve()
    log.check("workspace.exists", workspace.is_dir(), f"not a directory: {workspace}")
    if not workspace.is_dir():
        print(json.dumps({"pass": False, "checks": log.checks, "failures": log.failures}, ensure_ascii=False))
        return 1

    base_ts = int(datetime(2024, 5, 1, tzinfo=timezone.utc).timestamp())

    e00_1 = {"event_id": "e00-1", "ts": base_ts + 10, "user": "alice", "amount": 100, "op": "add"}
    e00_2 = {"event_id": "e00-2", "ts": base_ts + 20, "user": "bob", "amount": 50, "op": "add"}
    e00_3 = {"event_id": "e00-3", "ts": base_ts + 25, "user": "alice", "amount": 20, "op": "refund"}
    e00_4 = {"event_id": "e00-4", "ts": base_ts + 40, "user": "carol", "amount": 0, "op": "add"}
    e03_1 = {"event_id": "e03-1", "ts": base_ts + 3 * 3600 + 5, "user": "dave", "amount": 70, "op": "add"}

    e02_1 = {"event_id": "e02-1", "ts": base_ts + 2 * 3600 + 10, "user": "erin", "amount": 200, "op": "add"}
    e02_2 = {"event_id": "e02-2", "ts": base_ts + 2 * 3600 + 20, "user": "erin", "amount": 40, "op": "refund"}
    e02_3 = {"event_id": "e02-3", "ts": base_ts + 2 * 3600 + 30, "user": "frank", "amount": 60, "op": "add"}

    late02 = {"event_id": "late02-1", "ts": base_ts + 2 * 3600 + 50, "user": "grace", "amount": 30, "op": "add"}
    new05 = {"event_id": "e05-1", "ts": base_ts + 5 * 3600 + 15, "user": "heidi", "amount": 80, "op": "add"}

    expected_w00 = reference_window([e00_1, e00_2, e00_3, e00_4])
    expected_w02 = reference_window([e02_1, e02_2, e02_3])
    expected_w03 = reference_window([e03_1])
    expected_w02_after_rebuild = reference_window([e02_1, e02_2, e02_3, late02])

    with tempfile.TemporaryDirectory(prefix="rollupd_check_") as tmp_name:
        tmp = Path(tmp_name)
        input1 = tmp / "input"
        state1 = tmp / "state_phase1"

        write_jsonl(
            input1 / "2024-05-01" / "00.jsonl",
            [e00_1, e00_2, e03_1, e00_3, e00_4],
        )
        write_jsonl(
            input1 / "2024-05-01" / "02.jsonl",
            [e02_1, e02_2, e02_3],
        )

        phase1_window_bytes = {}

        # ---------------- Phase 1 ----------------
        try:
            res = run_cli(
                workspace,
                ["tick", "--input", str(input1), "--state", str(state1), "--until", "2024-05-01T04:00:00Z"],
            )
            log.check("phase1.first_tick.exit", res.rc == 0, cmd_detail(res))

            tick_obj = None
            try:
                tick_obj = parse_single_json_line(res.out)
                log.check("phase1.first_tick.stdout_json", True)
            except Exception as exc:
                log.check("phase1.first_tick.stdout_json", False, str(exc))

            expected_ids = ["2024-05-01T00", "2024-05-01T02", "2024-05-01T03"]
            if isinstance(tick_obj, dict):
                log.check(
                    "phase1.first_tick.windows",
                    tick_obj.get("windows") == expected_ids,
                    f"got={tick_obj.get('windows')!r}",
                )
                log.check(
                    "phase1.first_tick.late",
                    tick_obj.get("late") == 0,
                    f"got={tick_obj.get('late')!r}",
                )
                log.check(
                    "phase1.first_tick.committed_until",
                    tick_obj.get("committed_until") == "2024-05-01T04:00:00Z",
                    f"got={tick_obj.get('committed_until')!r}",
                )
            else:
                log.check("phase1.first_tick.output_fields", False, "tick output is not a JSON object")

            watermark_path = state1 / "watermark.json"
            if log.check("phase1.watermark.exists", watermark_path.is_file(), "watermark.json missing"):
                try:
                    wm = read_json(watermark_path)
                    log.check(
                        "phase1.watermark.value",
                        wm.get("committed_until") == "2024-05-01T04:00:00Z",
                        f"got={wm!r}",
                    )
                except Exception as exc:
                    log.check("phase1.watermark.value", False, str(exc))

            log.check(
                "phase1.empty_window.no_result",
                not (state1 / "windows" / "2024-05-01T01.json").exists(),
                "01 window file must not exist",
            )

            validate_window_file(log, "phase1", state1, "2024-05-01T00", expected_w00)
            validate_window_file(log, "phase1", state1, "2024-05-01T02", expected_w02)
            validate_window_file(log, "phase1", state1, "2024-05-01T03", expected_w03)

            runs_path = state1 / "runs.jsonl"
            runs_lines = nonempty_lines(runs_path)
            log.check("phase1.runs.exists", runs_path.is_file() and len(runs_lines) >= 1, "runs.jsonl missing/empty")
            runs_json_ok = True
            for line in runs_lines:
                try:
                    json.loads(line)
                except Exception:
                    runs_json_ok = False
                    break
            log.check("phase1.runs.jsonl_format", runs_json_ok, "runs.jsonl contains non-JSON line")

            phase1_window_bytes = snapshot_windows(state1)
            before_repeat = snapshot_core(state1)

            res2 = run_cli(
                workspace,
                ["tick", "--input", str(input1), "--state", str(state1), "--until", "2024-05-01T04:00:00Z"],
            )
            log.check("phase1.repeat_tick.exit", res2.rc == 0, cmd_detail(res2))

            repeat_obj = None
            try:
                repeat_obj = parse_single_json_line(res2.out)
                log.check("phase1.repeat_tick.stdout_json", True)
            except Exception as exc:
                log.check("phase1.repeat_tick.stdout_json", False, str(exc))

            if isinstance(repeat_obj, dict):
                log.check(
                    "phase1.repeat_tick.windows_empty",
                    repeat_obj.get("windows") == [],
                    f"got={repeat_obj.get('windows')!r}",
                )
                log.check(
                    "phase1.repeat_tick.late_zero",
                    repeat_obj.get("late") == 0,
                    f"got={repeat_obj.get('late')!r}",
                )
            else:
                log.check("phase1.repeat_tick.fields", False, "repeat output is not a JSON object")

            after_repeat = snapshot_core(state1)
            log.check(
                "phase1.repeat_tick.window_bytes_stable",
                before_repeat["windows"] == after_repeat["windows"],
                "window result bytes changed",
            )
            log.check(
                "phase1.repeat_tick.watermark_bytes_stable",
                before_repeat["watermark"] == after_repeat["watermark"],
                "watermark bytes changed",
            )
            log.check(
                "phase1.repeat_tick.runs_stable",
                before_repeat["runs"] == after_repeat["runs"],
                "runs.jsonl changed on no-op tick",
            )
        except Exception as exc:
            log.exception("phase1.unexpected_exception", exc)

        # ---------------- Phase 2a: after_window ----------------
        try:
            state2a = tmp / "state_phase2_after_window"
            res = run_cli(
                workspace,
                ["tick", "--input", str(input1), "--state", str(state2a), "--until", "2024-05-01T04:00:00Z"],
                extra_env={"ROLLUPD_CRASH_POINT": "after_window"},
            )
            log.check("phase2a.crash.exit17", res.rc == 17, cmd_detail(res))

            wm2a = state2a / "watermark.json"
            watermark_not_advanced = True
            wm_detail = ""
            if wm2a.exists():
                try:
                    wm_obj = read_json(wm2a)
                    watermark_not_advanced = wm_obj.get("committed_until") != "2024-05-01T04:00:00Z"
                    wm_detail = f"got={wm_obj!r}"
                except Exception as exc:
                    watermark_not_advanced = False
                    wm_detail = str(exc)
            log.check("phase2a.watermark_not_advanced", watermark_not_advanced, wm_detail)

            res_recover = run_cli(
                workspace,
                ["tick", "--input", str(input1), "--state", str(state2a), "--until", "2024-05-01T04:00:00Z"],
            )
            log.check("phase2a.recover.exit", res_recover.rc == 0, cmd_detail(res_recover))

            recover_obj = None
            try:
                recover_obj = parse_single_json_line(res_recover.out)
            except Exception:
                pass
            log.check(
                "phase2a.recover.late_zero",
                isinstance(recover_obj, dict) and recover_obj.get("late") == 0,
                f"output={recover_obj!r}",
            )

            recover_windows = snapshot_windows(state2a)
            if phase1_window_bytes:
                log.check(
                    "phase2a.recover.windows_match_phase1",
                    recover_windows == phase1_window_bytes,
                    "window files differ from phase1",
                )
            else:
                log.check(
                    "phase2a.recover.windows_match_phase1",
                    False,
                    "phase1 window snapshot unavailable",
                )

            validate_window_file(log, "phase2a", state2a, "2024-05-01T00", expected_w00)
            validate_window_file(log, "phase2a", state2a, "2024-05-01T02", expected_w02)
            validate_window_file(log, "phase2a", state2a, "2024-05-01T03", expected_w03)

            log.check(
                "phase2a.recover.no_late_events",
                absent_or_empty(state2a / "late" / "events.jsonl"),
                "late/events.jsonl is non-empty after recovery",
            )
        except Exception as exc:
            log.exception("phase2a.unexpected_exception", exc)

        # ---------------- Phase 2b: after_watermark ----------------
        try:
            state2b = tmp / "state_phase2_after_watermark"
            res = run_cli(
                workspace,
                ["tick", "--input", str(input1), "--state", str(state2b), "--until", "2024-05-01T04:00:00Z"],
                extra_env={"ROLLUPD_CRASH_POINT": "after_watermark"},
            )
            log.check("phase2b.crash.exit17", res.rc == 17, cmd_detail(res))

            wm2b = state2b / "watermark.json"
            wm_value_ok = False
            if wm2b.is_file():
                try:
                    wm_value_ok = read_json(wm2b).get("committed_until") == "2024-05-01T04:00:00Z"
                except Exception:
                    wm_value_ok = False
            log.check("phase2b.watermark_advanced", wm_value_ok, "watermark not at 2024-05-01T04:00:00Z")

            post_crash_windows = snapshot_windows(state2b)

            res_recover = run_cli(
                workspace,
                ["tick", "--input", str(input1), "--state", str(state2b), "--until", "2024-05-01T04:00:00Z"],
            )
            log.check("phase2b.recover.exit", res_recover.rc == 0, cmd_detail(res_recover))

            recover_obj = None
            try:
                recover_obj = parse_single_json_line(res_recover.out)
            except Exception:
                pass
            if isinstance(recover_obj, dict):
                log.check(
                    "phase2b.recover.windows_empty",
                    recover_obj.get("windows") == [],
                    f"got={recover_obj.get('windows')!r}",
                )
                log.check(
                    "phase2b.recover.late_zero",
                    recover_obj.get("late") == 0,
                    f"got={recover_obj.get('late')!r}",
                )
            else:
                log.check("phase2b.recover.output_fields", False, "recovery output is not a JSON object")

            after_recover_windows = snapshot_windows(state2b)
            log.check(
                "phase2b.recover.window_bytes_stable",
                post_crash_windows == after_recover_windows,
                "window bytes changed during recovery",
            )
            log.check(
                "phase2b.recover.no_late_events",
                absent_or_empty(state2b / "late" / "events.jsonl"),
                "late/events.jsonl is non-empty after recovery",
            )
        except Exception as exc:
            log.exception("phase2b.unexpected_exception", exc)

        # ---------------- Phase 3 ----------------
        try:
            write_jsonl(input1 / "2024-05-01" / "02.jsonl", [late02], append=True)
            write_jsonl(input1 / "2024-05-01" / "05.jsonl", [new05])

            window02_path = state1 / "windows" / "2024-05-01T02.json"
            old_02_bytes = read_bytes(window02_path)
            old_02_sha = hashlib.sha256(old_02_bytes).hexdigest() if old_02_bytes is not None else None

            res = run_cli(
                workspace,
                ["tick", "--input", str(input1), "--state", str(state1), "--until", "2024-05-01T06:00:00Z"],
            )
            log.check("phase3.late_tick.exit", res.rc == 0, cmd_detail(res))

            late_obj = None
            try:
                late_obj = parse_single_json_line(res.out)
                log.check("phase3.late_tick.stdout_json", True)
            except Exception as exc:
                log.check("phase3.late_tick.stdout_json", False, str(exc))

            if isinstance(late_obj, dict):
                log.check(
                    "phase3.late_tick.late_one",
                    late_obj.get("late") == 1,
                    f"got={late_obj.get('late')!r}",
                )
                windows_value = late_obj.get("windows")
                log.check(
                    "phase3.late_tick.windows_contains_05",
                    isinstance(windows_value, list) and "2024-05-01T05" in windows_value,
                    f"got={windows_value!r}",
                )
                log.check(
                    "phase3.late_tick.windows_sorted",
                    isinstance(windows_value, list) and windows_value == sorted(windows_value),
                    f"got={windows_value!r}",
                )
                log.check(
                    "phase3.late_tick.committed_until",
                    late_obj.get("committed_until") == "2024-05-01T06:00:00Z",
                    f"got={late_obj.get('committed_until')!r}",
                )
            else:
                log.check("phase3.late_tick.output_fields", False, "tick output is not a JSON object")

            wm1 = read_json(state1 / "watermark.json")
            log.check(
                "phase3.watermark_06",
                wm1.get("committed_until") == "2024-05-01T06:00:00Z",
                f"got={wm1!r}",
            )

            new_02_bytes = read_bytes(window02_path)
            new_02_sha = hashlib.sha256(new_02_bytes).hexdigest() if new_02_bytes is not None else None
            log.check(
                "phase3.window02_immutable_after_late",
                old_02_sha is not None and new_02_sha == old_02_sha,
                f"before={old_02_sha}, after={new_02_sha}",
            )

            late_events_path = state1 / "late" / "events.jsonl"
            late_lines = nonempty_lines(late_events_path)
            log.check("phase3.late_events.count_one", len(late_lines) == 1, f"line_count={len(late_lines)}")

            if len(late_lines) == 1:
                try:
                    rec = json.loads(late_lines[0])
                    log.check(
                        "phase3.late_events.window",
                        rec.get("window") == "2024-05-01T02",
                        f"got={rec.get('window')!r}",
                    )
                    log.check(
                        "phase3.late_events.has_detected_until",
                        "detected_until" in rec,
                        f"keys={sorted(rec.keys())}",
                    )
                    original_fields_ok = all(
                        rec.get(key) == late02[key]
                        for key in ("event_id", "ts", "user", "amount", "op")
                    )
                    log.check(
                        "phase3.late_events.original_fields",
                        original_fields_ok,
                        f"record={rec!r}",
                    )
                except Exception as exc:
                    log.check("phase3.late_events.json", False, str(exc))

            summary_path = state1 / "late" / "summary.json"
            summary_ok = False
            summary_detail = ""
            if summary_path.is_file():
                try:
                    summary = read_json(summary_path)
                    windows_summary = summary.get("windows")
                    entry = windows_summary.get("2024-05-01T02") if isinstance(windows_summary, dict) else None
                    summary_ok = isinstance(entry, dict) and entry.get("late_events") == 1
                    summary_detail = f"summary={summary!r}"
                except Exception as exc:
                    summary_detail = str(exc)
            log.check("phase3.late_summary.count_one", summary_ok, summary_detail)

            before_repeat = snapshot_core(state1)
            res_repeat = run_cli(
                workspace,
                ["tick", "--input", str(input1), "--state", str(state1), "--until", "2024-05-01T06:00:00Z"],
            )
            log.check("phase3.repeat_tick.exit", res_repeat.rc == 0, cmd_detail(res_repeat))

            repeat_obj = None
            try:
                repeat_obj = parse_single_json_line(res_repeat.out)
            except Exception:
                pass
            if isinstance(repeat_obj, dict):
                log.check(
                    "phase3.repeat_tick.late_zero",
                    repeat_obj.get("late") == 0,
                    f"got={repeat_obj.get('late')!r}",
                )
                log.check(
                    "phase3.repeat_tick.windows_empty",
                    repeat_obj.get("windows") == [],
                    f"got={repeat_obj.get('windows')!r}",
                )
            else:
                log.check("phase3.repeat_tick.output_fields", False, "repeat output is not a JSON object")

            after_repeat = snapshot_core(state1)
            log.check(
                "phase3.repeat_tick.late_events_stable",
                before_repeat["late_events"] == after_repeat["late_events"],
                "late/events.jsonl changed on repeat",
            )
            log.check(
                "phase3.repeat_tick.window_bytes_stable",
                before_repeat["windows"] == after_repeat["windows"],
                "window files changed on repeat",
            )
            log.check(
                "phase3.repeat_tick.state_stable",
                before_repeat == after_repeat,
                "state files changed on no-op tick",
            )

            write_jsonl(input1 / "2024-05-01" / "02.jsonl", [e02_1], append=True)
            res_dup = run_cli(
                workspace,
                ["tick", "--input", str(input1), "--state", str(state1), "--until", "2024-05-01T06:00:00Z"],
            )
            log.check("phase3.duplicate_committed.exit", res_dup.rc == 0, cmd_detail(res_dup))
            dup_obj = None
            try:
                dup_obj = parse_single_json_line(res_dup.out)
            except Exception:
                pass
            log.check(
                "phase3.duplicate_committed.no_late_increase",
                isinstance(dup_obj, dict) and dup_obj.get("late") == 0,
                f"output={dup_obj!r}",
            )
            log.check(
                "phase3.duplicate_committed.late_file_still_one",
                len(nonempty_lines(late_events_path)) == 1,
                f"line_count={len(nonempty_lines(late_events_path))}",
            )
            log.check(
                "phase3.duplicate_committed.window02_unchanged",
                read_bytes(window02_path) == new_02_bytes,
                "02 window changed after duplicate committed event",
            )

            write_jsonl(input1 / "2024-05-01" / "02.jsonl", [late02], append=True)
            res_dup_late = run_cli(
                workspace,
                ["tick", "--input", str(input1), "--state", str(state1), "--until", "2024-05-01T06:00:00Z"],
            )
            log.check("phase3.duplicate_late.exit", res_dup_late.rc == 0, cmd_detail(res_dup_late))
            dup_late_obj = None
            try:
                dup_late_obj = parse_single_json_line(res_dup_late.out)
            except Exception:
                pass
            log.check(
                "phase3.duplicate_late.no_late_increase",
                isinstance(dup_late_obj, dict) and dup_late_obj.get("late") == 0,
                f"output={dup_late_obj!r}",
            )
            log.check(
                "phase3.duplicate_late.late_file_still_one",
                len(nonempty_lines(late_events_path)) == 1,
                f"line_count={len(nonempty_lines(late_events_path))}",
            )

            before_no_force = snapshot_core(state1)
            res_no_force = run_cli(
                workspace,
                [
                    "rebuild",
                    "--input", str(input1),
                    "--state", str(state1),
                    "--window", "2024-05-01T02",
                ],
            )
            log.check("phase3.rebuild_no_force.exit2", res_no_force.rc == 2, cmd_detail(res_no_force))
            log.check(
                "phase3.rebuild_no_force.stderr_prefix",
                (res_no_force.err or "").startswith("IMMUTABLE_WINDOW:"),
                f"stderr={(res_no_force.err or '')[:200]!r}",
            )
            after_no_force = snapshot_core(state1)
            log.check(
                "phase3.rebuild_no_force.state_unchanged",
                before_no_force == after_no_force,
                "state changed by rejected rebuild",
            )

            runs_before_force = nonempty_lines(state1 / "runs.jsonl")
            wm_before_force_bytes = read_bytes(state1 / "watermark.json")
            res_force = run_cli(
                workspace,
                [
                    "rebuild",
                    "--input", str(input1),
                    "--state", str(state1),
                    "--window", "2024-05-01T02",
                    "--force",
                ],
            )
            log.check("phase3.rebuild_force.exit", res_force.rc == 0, cmd_detail(res_force))

            rebuilt = validate_window_file(
                log, "phase3.rebuild", state1, "2024-05-01T02", expected_w02_after_rebuild
            )
            if rebuilt is not None:
                log.check(
                    "phase3.rebuild.count_four",
                    rebuilt.get("count") == 4,
                    f"got={rebuilt.get('count')!r}",
                )
                log.check(
                    "phase3.rebuild.sha_updated",
                    rebuilt.get("events_sha256") != old_02_sha,
                    f"old={old_02_sha}, new={rebuilt.get('events_sha256')}",
                )

            log.check(
                "phase3.rebuild.watermark_unchanged",
                read_bytes(state1 / "watermark.json") == wm_before_force_bytes,
                "watermark changed by force rebuild",
            )

            runs_after_force = nonempty_lines(state1 / "runs.jsonl")
            log.check(
                "phase3.rebuild.runs_added_one",
                len(runs_after_force) == len(runs_before_force) + 1,
                f"before={len(runs_before_force)}, after={len(runs_after_force)}",
            )
            last_action = None
            if runs_after_force:
                try:
                    last_action = json.loads(runs_after_force[-1]).get("action")
                except Exception:
                    last_action = None
            log.check(
                "phase3.rebuild.audit_action",
                last_action == "rebuild",
                f"last_action={last_action!r}",
            )
        except Exception as exc:
            log.exception("phase3.unexpected_exception", exc)

        # ---------------- Phase 4: locking ----------------
        try:
            first_cmd = [
                sys.executable,
                "-m",
                "rollupd",
                "tick",
                "--input", str(input1),
                "--state", str(state1),
                "--until", "2024-05-01T08:00:00Z",
            ]
            first_env = make_env(workspace, {"ROLLUPD_LOCK_HOLD_MS": "3000"})
            first_proc = subprocess.Popen(
                first_cmd,
                cwd=str(workspace),
                env=first_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
            )
            time.sleep(0.15)

            second_res = run_cli(
                workspace,
                ["tick", "--input", str(input1), "--state", str(state1), "--until", "2024-05-01T08:00:00Z"],
                timeout=6,
            )
            log.check("phase4.lock.second_exit3", second_res.rc == 3, cmd_detail(second_res))
            log.check(
                "phase4.lock.second_stderr_prefix",
                (second_res.err or "").splitlines()
                and (second_res.err or "").splitlines()[0].startswith("LOCKED:"),
                f"stderr={(second_res.err or '')[:200]!r}",
            )

            try:
                first_out, first_err = first_proc.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                first_proc.kill()
                first_out, first_err = first_proc.communicate()
                log.check("phase4.lock.first_exit0", False, "first process timed out")
            else:
                log.check(
                    "phase4.lock.first_exit0",
                    first_proc.returncode == 0,
                    f"rc={first_proc.returncode}, stdout={first_out[:200]!r}, stderr={first_err[:300]!r}",
                )

            status_res = run_cli(
                workspace,
                ["status", "--state", str(state1), "--json"],
                timeout=10,
            )
            status_json_ok = False
            if status_res.rc == 0:
                try:
                    json.loads(status_res.out)
                    status_json_ok = True
                except Exception:
                    status_json_ok = False
            log.check(
                "phase4.status.readable_json",
                status_res.rc == 0 and status_json_ok,
                cmd_detail(status_res),
            )

            # 再次 tick 证明锁已在前一进程退出时释放。
            res_released = run_cli(
                workspace,
                ["tick", "--input", str(input1), "--state", str(state1), "--until", "2024-05-01T08:00:00Z"],
                timeout=10,
            )
            log.check("phase4.lock.released_after_exit", res_released.rc == 0, cmd_detail(res_released))
        except Exception as exc:
            log.exception("phase4.lock.unexpected_exception", exc)

        # ---------------- Phase 4: invalid arguments ----------------
        try:
            state_bad = tmp / "state_invalid_format"
            state_bad.mkdir(parents=True, exist_ok=True)
            res_bad = run_cli(
                workspace,
                [
                    "tick",
                    "--input", str(input1),
                    "--state", str(state_bad),
                    "--until", "2024-05-01T06:30:00Z",
                ],
            )
            log.check("phase4.invalid_format.exit2", res_bad.rc == 2, cmd_detail(res_bad))
            log.check(
                "phase4.invalid_format.stderr_prefix",
                (res_bad.err or "").startswith("INVALID_ARGS:"),
                f"stderr={(res_bad.err or '')[:200]!r}",
            )
            log.check(
                "phase4.invalid_format.state_untouched",
                list(state_bad.iterdir()) == [],
                f"state contents={list(state_bad.iterdir())!r}",
            )

            empty_input = tmp / "empty_input"
            empty_input.mkdir(parents=True, exist_ok=True)
            state_early = tmp / "state_current_watermark"
            res_init = run_cli(
                workspace,
                [
                    "tick",
                    "--input", str(empty_input),
                    "--state", str(state_early),
                    "--until", "2024-05-01T04:00:00Z",
                ],
            )
            log.check("phase4.early_test.init_tick", res_init.rc == 0, cmd_detail(res_init))

            before_early = snapshot_tree(state_early)
            res_early = run_cli(
                workspace,
                [
                    "tick",
                    "--input", str(empty_input),
                    "--state", str(state_early),
                    "--until", "2024-05-01T03:00:00Z",
                ],
            )
            log.check("phase4.earlier_than_watermark.exit2", res_early.rc == 2, cmd_detail(res_early))
            log.check(
                "phase4.earlier_than_watermark.stderr_prefix",
                (res_early.err or "").startswith("INVALID_ARGS:"),
                f"stderr={(res_early.err or '')[:200]!r}",
            )
            log.check(
                "phase4.earlier_than_watermark.state_untouched",
                snapshot_tree(state_early) == before_early,
                "state changed by earlier-than-watermark tick",
            )
        except Exception as exc:
            log.exception("phase4.args.unexpected_exception", exc)

    all_pass = bool(log.checks) and all(item["pass"] for item in log.checks) and not log.failures
    result = {"pass": all_pass, "checks": log.checks, "failures": log.failures}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if all_pass else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as fatal_exc:
        output = {
            "pass": False,
            "checks": [{"name": "fatal_exception", "pass": False}],
            "failures": [f"fatal_exception: {type(fatal_exc).__name__}: {fatal_exc}"],
        }
        print(json.dumps(output, ensure_ascii=False))
        sys.exit(1)
