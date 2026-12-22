import sys
import os
import json
import time
import shutil
import tempfile
import subprocess
import traceback
from pathlib import Path

FIELDS = {"_source", "_offset", "id", "ts", "payload"}
CHECKS = []
FAILURES = []


def ck(name, condition, detail=""):
    passed = bool(condition)
    CHECKS.append({"name": name, "pass": passed})
    if not passed:
        msg = name
        if detail:
            msg += ": " + str(detail)
        FAILURES.append(msg[:1000])


def decode_text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value if isinstance(value, str) else ""


def make_env(workspace, extra=None):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(workspace)
    env.pop("SPOOLER_CRASH_AFTER", None)
    env.pop("SPOOLER_LOCK_HOLD_MS", None)
    if extra:
        for key, value in extra.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = str(value)
    return env


def run_cli(workspace, args, extra_env=None, timeout=20):
    cmd = [sys.executable, "-m", "spooler"] + list(args)
    try:
        cp = subprocess.run(
            cmd,
            cwd=str(workspace),
            env=make_env(workspace, extra_env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=timeout,
        )
        return {"rc": cp.returncode, "stdout": cp.stdout, "stderr": cp.stderr}
    except subprocess.TimeoutExpired as exc:
        return {
            "rc": None,
            "stdout": decode_text(exc.stdout),
            "stderr": "TIMEOUT: " + decode_text(exc.stderr),
        }
    except Exception as exc:
        return {"rc": None, "stdout": "", "stderr": repr(exc)}


def write_config(path, source_dir, sink_file, state_dir, batch_size=None, lock_file=None):
    config = {
        "source_dir": str(source_dir),
        "sink_file": str(sink_file),
        "state_dir": str(state_dir),
    }
    if batch_size is not None:
        config["batch_size"] = batch_size
    if lock_file is not None:
        config["lock_file"] = str(lock_file)
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def make_events(prefix, count, ts_base=1700000000):
    events = []
    for i in range(count):
        events.append(
            {
                "id": f"{prefix}-{i:04d}",
                "ts": ts_base + i,
                "payload": {
                    "seq": i,
                    "label": prefix,
                    "text": "边界数据",
                },
            }
        )
    return events


def encode_event(event):
    return (
        json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        + b"\n"
    )


def write_new_events(path, events, expected, source_name):
    path.parent.mkdir(parents=True, exist_ok=True)
    offset = 0
    chunks = []
    for event in events:
        line = encode_event(event)
        expected[event["id"]] = (source_name, offset, event)
        chunks.append(line)
        offset += len(line)
    path.write_bytes(b"".join(chunks))
    return offset


def append_events(path, events, expected, source_name):
    path.parent.mkdir(parents=True, exist_ok=True)
    offset = path.stat().st_size if path.exists() else 0
    chunks = []
    for event in events:
        line = encode_event(event)
        expected[event["id"]] = (source_name, offset, event)
        chunks.append(line)
        offset += len(line)
    with path.open("ab") as fh:
        for chunk in chunks:
            fh.write(chunk)
    return offset


def parse_sink(path):
    result = {
        "exists": False,
        "records": [],
        "parse_errors": [],
        "line_count": 0,
        "raw": b"",
    }
    path = Path(path)
    if not path.exists():
        return result
    result["exists"] = True
    try:
        data = path.read_bytes()
    except Exception as exc:
        result["parse_errors"].append(repr(exc))
        return result
    result["raw"] = data
    if not data:
        return result
    parts = data.split(b"\n")
    if parts and parts[-1] == b"":
        parts = parts[:-1]
    result["line_count"] = len(parts)
    for idx, part in enumerate(parts):
        if not part.strip():
            result["parse_errors"].append(f"line {idx + 1}: empty line")
            continue
        try:
            text = part.decode("utf-8")
            obj = json.loads(text)
        except Exception as exc:
            result["parse_errors"].append(f"line {idx + 1}: {exc}")
            continue
        if not isinstance(obj, dict):
            result["parse_errors"].append(f"line {idx + 1}: not a JSON object")
            continue
        result["records"].append(obj)
    return result


def validate_records(records, expected):
    errors = []
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            errors.append(f"record {idx}: not object")
            continue
        if set(rec.keys()) != FIELDS:
            errors.append(f"record {idx}: fields={sorted(rec.keys())}")
            continue
        event_id = rec.get("id")
        if not isinstance(event_id, str) or event_id not in expected:
            errors.append(f"record {idx}: unknown id {event_id!r}")
            continue
        source_name, offset, event = expected[event_id]
        if rec.get("_source") != source_name:
            errors.append(
                f"record {idx} id={event_id}: _source={rec.get('_source')!r}, expected {source_name!r}"
            )
        if type(rec.get("_offset")) is not int or rec.get("_offset") != offset:
            errors.append(
                f"record {idx} id={event_id}: _offset={rec.get('_offset')!r}, expected {offset}"
            )
        if type(rec.get("ts")) is not int or rec.get("ts") != event["ts"]:
            errors.append(
                f"record {idx} id={event_id}: ts={rec.get('ts')!r}, expected {event['ts']}"
            )
        if rec.get("payload") != event["payload"]:
            errors.append(f"record {idx} id={event_id}: payload mismatch")
    return errors


def record_ids(records):
    return [rec.get("id") for rec in records if isinstance(rec, dict)]


def is_sorted_source_offset(records):
    keys = []
    for rec in records:
        if not isinstance(rec, dict):
            return False
        source = rec.get("_source")
        offset = rec.get("_offset")
        if not isinstance(source, str) or type(offset) is not int:
            return False
        keys.append((source, offset))
    return keys == sorted(keys)


def status_object(workspace, state_dir):
    res = run_cli(
        workspace,
        ["status", "--state", str(state_dir), "--json"],
        timeout=15,
    )
    if res["rc"] != 0:
        return None, res
    try:
        obj = json.loads(res["stdout"].strip())
    except Exception as exc:
        return None, {"rc": res["rc"], "stdout": res["stdout"], "stderr": f"JSON error: {exc}"}
    if not isinstance(obj, dict):
        return None, {"rc": res["rc"], "stdout": res["stdout"], "stderr": "status is not object"}
    return obj, res


def verify_object(workspace, state_dir, out_path):
    out_path = Path(out_path)
    if out_path.exists():
        try:
            out_path.unlink()
        except Exception:
            pass
    res = run_cli(
        workspace,
        ["verify", "--state", str(state_dir), "--out", str(out_path)],
        timeout=20,
    )
    obj = None
    if out_path.exists():
        try:
            obj = json.loads(out_path.read_text(encoding="utf-8"))
        except Exception:
            obj = None
    return obj, res


def check_verify_positive(prefix, obj, total):
    ck(f"{prefix}_report_present", isinstance(obj, dict), repr(obj))
    ck(
        f"{prefix}_valid_true",
        isinstance(obj, dict) and obj.get("valid") is True,
        repr(obj),
    )
    ck(
        f"{prefix}_total_events",
        isinstance(obj, dict) and obj.get("total_events") == total,
        repr(obj),
    )
    ck(
        f"{prefix}_unique_ids",
        isinstance(obj, dict) and obj.get("unique_ids") == total,
        repr(obj),
    )
    ck(
        f"{prefix}_duplicates_zero",
        isinstance(obj, dict) and obj.get("duplicates") == 0,
        repr(obj),
    )
    ck(
        f"{prefix}_corrupted_zero",
        isinstance(obj, dict) and obj.get("corrupted_lines") == 0,
        repr(obj),
    )
    ck(
        f"{prefix}_state_consistent",
        isinstance(obj, dict) and obj.get("state_consistent") is True,
        repr(obj),
    )


def source_entries(status_obj, name):
    if not isinstance(status_obj, dict):
        return []
    sources = status_obj.get("sources")
    if not isinstance(sources, list):
        return []
    return [
        item
        for item in sources
        if isinstance(item, dict) and item.get("name") == name
    ]


def run_all(workspace, temp_root):
    src = temp_root / "source"
    src.mkdir(parents=True, exist_ok=True)
    sink = temp_root / "events.jsonl"
    state = temp_root / "state"
    cfg = temp_root / "config.json"

    expected = {}

    a_old = make_events("a-old", 120, 1700000000)
    b_old = make_events("b-old", 80, 1701000000)
    c_old = make_events("c-old", 50, 1702000000)

    a_path = src / "a.log"
    b_path = src / "b.log"
    c_path = src / "c.log"

    write_new_events(a_path, a_old, expected, "a.log")
    write_new_events(b_path, b_old, expected, "b.log")
    write_new_events(c_path, c_old, expected, "c.log")

    write_config(cfg, src, sink, state, batch_size=100)

    # ---------------- Phase 1 ----------------
    try:
        r1 = run_cli(
            workspace,
            ["run", "--config", str(cfg), "--once"],
            timeout=30,
        )
        ck("phase1_first_run_exit0", r1["rc"] == 0, f"rc={r1['rc']} stderr={r1['stderr']!r}")

        parsed = parse_sink(sink)
        ck(
            "phase1_sink_250_valid_lines",
            parsed["exists"]
            and parsed["line_count"] == 250
            and len(parsed["records"]) == 250
            and not parsed["parse_errors"],
            f"lines={parsed['line_count']} records={len(parsed['records'])} errors={parsed['parse_errors'][:3]}",
        )

        ids1 = record_ids(parsed["records"])
        ck(
            "phase1_ids_match_and_no_duplicates",
            len(ids1) == 250
            and len(set(ids1)) == 250
            and set(ids1) == set(expected.keys()),
            f"count={len(ids1)} unique={len(set(ids1))} expected={len(expected)}",
        )

        validation_errors = validate_records(parsed["records"], expected)
        ck(
            "phase1_record_fields_source_offset_payload",
            not validation_errors,
            "; ".join(validation_errors[:5]),
        )

        st_obj, st_res = status_object(workspace, state)
        ck(
            "phase1_status_valid_json",
            isinstance(st_obj, dict) and st_res.get("rc") == 0,
            f"rc={st_res.get('rc')} stderr={st_res.get('stderr')!r} obj={st_obj!r}",
        )
        ck(
            "phase1_status_sink_ids_250",
            isinstance(st_obj, dict) and st_obj.get("sink_ids") == 250,
            repr(st_obj),
        )
        for path, name in [(a_path, "a.log"), (b_path, "b.log"), (c_path, "c.log")]:
            actual_stat = path.stat()
            entries = source_entries(st_obj, name)
            ok = any(
                entry.get("inode") == actual_stat.st_ino
                and type(entry.get("offset")) is int
                and entry.get("offset") == actual_stat.st_size
                for entry in entries
            )
            ck(
                f"phase1_status_{name}_inode_offset",
                ok,
                f"entries={entries!r} inode={actual_stat.st_ino} size={actual_stat.st_size}",
            )

        before_second = sink.read_bytes() if sink.exists() else None
        r2 = run_cli(
            workspace,
            ["run", "--config", str(cfg), "--once"],
            timeout=30,
        )
        after_second = sink.read_bytes() if sink.exists() else None
        ck("phase1_second_run_exit0", r2["rc"] == 0, f"rc={r2['rc']} stderr={r2['stderr']!r}")
        ck(
            "phase1_second_run_byte_idempotent",
            before_second is not None and before_second == after_second,
            "sink bytes changed on repeated run",
        )
    except Exception:
        ck("phase1_exception", False, traceback.format_exc())

    # ---------------- Phase 2 ----------------
    try:
        shutil.rmtree(state, ignore_errors=True)
        if sink.exists():
            sink.unlink()

        rcrash = run_cli(
            workspace,
            ["run", "--config", str(cfg), "--once"],
            extra_env={"SPOOLER_CRASH_AFTER": "sink_write"},
            timeout=30,
        )
        ck(
            "phase2_crash_exit_nonzero",
            rcrash["rc"] is not None and rcrash["rc"] != 0,
            f"rc={rcrash['rc']} stderr={rcrash['stderr']!r}",
        )
        ck(
            "phase2_crash_exit_17_hook",
            rcrash["rc"] == 17,
            f"rc={rcrash['rc']}",
        )

        crash_sink = parse_sink(sink)
        ck(
            "phase2_crash_wrote_partial_valid_batch",
            crash_sink["exists"]
            and 0 < len(crash_sink["records"]) < 250
            and not crash_sink["parse_errors"],
            f"lines={crash_sink['line_count']} errors={crash_sink['parse_errors'][:3]}",
        )

        crash_status, _ = status_object(workspace, state)
        if isinstance(crash_status, dict):
            full_sizes = {
                "a.log": a_path.stat().st_size,
                "b.log": b_path.stat().st_size,
                "c.log": c_path.stat().st_size,
            }
            all_complete = True
            for name, size in full_sizes.items():
                entries = source_entries(crash_status, name)
                if not any(entry.get("offset") == size for entry in entries):
                    all_complete = False
                    break
            checkpoint_not_full = not all_complete
        else:
            checkpoint_not_full = True
        ck(
            "phase2_checkpoint_not_at_file_end_or_absent",
            checkpoint_not_full,
            f"status={crash_status!r}",
        )

        rresume = run_cli(
            workspace,
            ["run", "--config", str(cfg), "--once"],
            timeout=30,
        )
        ck(
            "phase2_resume_exit0",
            rresume["rc"] == 0,
            f"rc={rresume['rc']} stderr={rresume['stderr']!r}",
        )

        resume_sink = parse_sink(sink)
        resume_ids = record_ids(resume_sink["records"])
        ck(
            "phase2_resume_sink_250_unique_valid",
            len(resume_sink["records"]) == 250
            and len(set(resume_ids)) == 250
            and set(resume_ids) == set(expected.keys())
            and not resume_sink["parse_errors"],
            f"records={len(resume_sink['records'])} unique={len(set(resume_ids))} errors={resume_sink['parse_errors'][:3]}",
        )

        report_resume, vresume = verify_object(
            workspace, state, temp_root / "verify_resume.json"
        )
        ck(
            "phase2_verify_exit0_resume",
            vresume["rc"] == 0,
            f"rc={vresume['rc']} stderr={vresume['stderr']!r}",
        )
        check_verify_positive("phase2_resume_verify", report_resume, 250)

        # Delete state, corrupt sink with 180 complete lines plus an unterminated bad line.
        shutil.rmtree(state, ignore_errors=True)
        if not sink.exists():
            raise RuntimeError("sink missing before corruption recovery test")
        sink_data = sink.read_bytes()
        sink_lines = sink_data.splitlines(keepends=True)
        truncated = b"".join(sink_lines[:180]) + b"{broken"
        sink.write_bytes(truncated)

        rrecover = run_cli(
            workspace,
            ["run", "--config", str(cfg), "--once"],
            timeout=30,
        )
        ck(
            "phase2_corrupt_sink_recovery_exit0",
            rrecover["rc"] == 0,
            f"rc={rrecover['rc']} stderr={rrecover['stderr']!r}",
        )

        recovered_sink = parse_sink(sink)
        recovered_ids = record_ids(recovered_sink["records"])
        ck(
            "phase2_recover_sink_valid_250_unique",
            recovered_sink["exists"]
            and len(recovered_sink["records"]) == 250
            and len(set(recovered_ids)) == 250
            and set(recovered_ids) == set(expected.keys())
            and not recovered_sink["parse_errors"],
            f"records={len(recovered_sink['records'])} unique={len(set(recovered_ids))} errors={recovered_sink['parse_errors'][:3]}",
        )
        ck(
            "phase2_recover_sorted_source_offset",
            not recovered_sink["parse_errors"]
            and is_sorted_source_offset(recovered_sink["records"]),
            "recovered sink is not sorted by (_source, _offset)",
        )

        report_recover, vrecover = verify_object(
            workspace, state, temp_root / "verify_recover.json"
        )
        ck(
            "phase2_verify_exit0_recover",
            vrecover["rc"] == 0,
            f"rc={vrecover['rc']} stderr={vrecover['stderr']!r}",
        )
        check_verify_positive("phase2_recover_verify", report_recover, 250)
    except Exception:
        ck("phase2_exception", False, traceback.format_exc())

    # ---------------- Phase 3 ----------------
    try:
        a_new = make_events("a-new", 10, 1703000000)
        append_events(a_path, a_new, expected, "a.log")
        r3a = run_cli(
            workspace,
            ["run", "--config", str(cfg), "--once"],
            timeout=30,
        )
        ck("phase3_after_a_append_exit0", r3a["rc"] == 0, f"rc={r3a['rc']} stderr={r3a['stderr']!r}")

        rotated_b = src / "b.log.1"
        if rotated_b.exists():
            rotated_b.unlink()
        if b_path.exists():
            os.replace(b_path, rotated_b)
        b_new = make_events("b-new", 20, 1704000000)
        write_new_events(b_path, b_new, expected, "b.log")
        r3b = run_cli(
            workspace,
            ["run", "--config", str(cfg), "--once"],
            timeout=30,
        )
        ck("phase3_after_b_rotate_exit0", r3b["rc"] == 0, f"rc={r3b['rc']} stderr={r3b['stderr']!r}")

        c_new = make_events("c-new", 5, 1705000000)
        write_new_events(c_path, c_new, expected, "c.log")
        r3c = run_cli(
            workspace,
            ["run", "--config", str(cfg), "--once"],
            timeout=30,
        )
        ck("phase3_after_c_truncate_exit0", r3c["rc"] == 0, f"rc={r3c['rc']} stderr={r3c['stderr']!r}")

        final_sink = parse_sink(sink)
        final_ids = record_ids(final_sink["records"])
        final_validation = validate_records(final_sink["records"], expected)
        old_ids = {ev["id"] for ev in a_old + b_old + c_old}
        ck(
            "phase3_final_sink_285_unique_and_all_old",
            len(final_sink["records"]) == 285
            and len(set(final_ids)) == 285
            and set(final_ids) == set(expected.keys())
            and old_ids.issubset(set(final_ids))
            and not final_sink["parse_errors"],
            f"records={len(final_sink['records'])} unique={len(set(final_ids))} expected={len(expected)} errors={final_sink['parse_errors'][:3]}",
        )
        ck(
            "phase3_final_record_values_correct",
            not final_validation,
            "; ".join(final_validation[:5]),
        )

        report_final, vfinal = verify_object(
            workspace, state, temp_root / "verify_final.json"
        )
        ck(
            "phase3_verify_exit0_final",
            vfinal["rc"] == 0,
            f"rc={vfinal['rc']} stderr={vfinal['stderr']!r}",
        )
        check_verify_positive("phase3_final_verify", report_final, 285)

        st_final, st_final_res = status_object(workspace, state)
        c_stat = c_path.stat()
        c_entries = source_entries(st_final, "c.log")
        c_offset_ok = any(
            entry.get("inode") == c_stat.st_ino
            and type(entry.get("offset")) is int
            and entry.get("offset") <= c_stat.st_size
            for entry in c_entries
        )
        ck(
            "phase3_status_c_offset_not_greater_than_new_size",
            isinstance(st_final, dict) and c_offset_ok,
            f"entries={c_entries!r} size={c_stat.st_size} status_rc={st_final_res.get('rc')}",
        )
        ck(
            "phase3_status_sink_ids_285",
            isinstance(st_final, dict) and st_final.get("sink_ids") == 285,
            repr(st_final),
        )
    except Exception:
        ck("phase3_exception", False, traceback.format_exc())

    # ---------------- Phase 4 ----------------
    first_proc = None
    try:
        cmd = [sys.executable, "-m", "spooler", "run", "--config", str(cfg), "--once"]
        first_proc = subprocess.Popen(
            cmd,
            cwd=str(workspace),
            env=make_env(workspace, {"SPOOLER_LOCK_HOLD_MS": "3000"}),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
        )
        time.sleep(0.2)

        second_start = time.monotonic()
        second = run_cli(
            workspace,
            ["run", "--config", str(cfg), "--once"],
            timeout=8,
        )
        second_elapsed = time.monotonic() - second_start

        ck(
            "phase4_second_exit3",
            second["rc"] == 3,
            f"rc={second['rc']} stderr={second['stderr']!r}",
        )
        stderr_lines = (second["stderr"] or "").splitlines()
        ck(
            "phase4_second_stderr_locked_prefix",
            bool(stderr_lines) and stderr_lines[0].startswith("LOCKED:"),
            f"stderr={second['stderr']!r}",
        )
        ck(
            "phase4_second_immediate_nonblocking",
            second["rc"] == 3 and second_elapsed < 2.0,
            f"elapsed={second_elapsed:.3f}s rc={second['rc']}",
        )

        try:
            first_out, first_err = first_proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            first_proc.kill()
            first_out, first_err = first_proc.communicate(timeout=3)
            ck("phase4_first_exit0", False, "first process timed out")
        else:
            ck(
                "phase4_first_exit0",
                first_proc.returncode == 0,
                f"rc={first_proc.returncode} stderr={first_err!r}",
            )

        third = run_cli(
            workspace,
            ["run", "--config", str(cfg), "--once"],
            timeout=20,
        )
        ck("phase4_third_exit0", third["rc"] == 0, f"rc={third['rc']} stderr={third['stderr']!r}")
    except Exception:
        if first_proc is not None and first_proc.poll() is None:
            try:
                first_proc.kill()
                first_proc.communicate(timeout=3)
            except Exception:
                pass
        ck("phase4_exception", False, traceback.format_exc())

    # ---------------- Extra: default batch_size and only *.log ----------------
    try:
        base = temp_root / "extra_default"
        esrc = base / "source"
        esrc.mkdir(parents=True, exist_ok=True)
        esink = base / "sink.jsonl"
        estate = base / "state"
        ecfg = base / "config.json"
        eexpected = {}

        good_events = make_events("default", 3, 1710000000)
        ignored_events = make_events("ignored", 1, 1711000000)
        write_new_events(esrc / "good.log", good_events, eexpected, "good.log")
        write_new_events(esrc / "ignore.log.1", ignored_events, {}, "ignore.log.1")
        write_config(ecfg, esrc, esink, estate, batch_size=None)

        eres = run_cli(workspace, ["run", "--config", str(ecfg), "--once"], timeout=20)
        ck("extra_default_batch_run_exit0", eres["rc"] == 0, f"rc={eres['rc']} stderr={eres['stderr']!r}")
        ep = parse_sink(esink)
        eids = record_ids(ep["records"])
        ck(
            "extra_default_batch_and_only_dot_log",
            len(ep["records"]) == 3
            and len(set(eids)) == 3
            and set(eids) == set(eexpected.keys())
            and "ignored-0000" not in set(eids)
            and not ep["parse_errors"],
            f"records={ep['records']!r} errors={ep['parse_errors'][:3]}",
        )
    except Exception:
        ck("extra_default_exception", False, traceback.format_exc())

    # ---------------- Extra: invalid batch_size values ----------------
    for invalid_batch in (0, 501):
        try:
            base = temp_root / f"extra_invalid_{invalid_batch}"
            esrc = base / "source"
            esrc.mkdir(parents=True, exist_ok=True)
            esink = base / "sink.jsonl"
            estate = base / "state"
            ecfg = base / "config.json"
            eexpected = {}
            write_new_events(
                esrc / "x.log",
                make_events(f"invalid-{invalid_batch}", 1, 1720000000),
                eexpected,
                "x.log",
            )
            write_config(
                ecfg, esrc, esink, estate, batch_size=invalid_batch
            )
            eres = run_cli(workspace, ["run", "--config", str(ecfg), "--once"], timeout=20)
            no_output = (not esink.exists()) or esink.stat().st_size == 0
            ck(
                f"extra_invalid_batch_{invalid_batch}_rejected_without_output",
                eres["rc"] is not None and eres["rc"] != 0 and no_output,
                f"rc={eres['rc']} stderr={eres['stderr']!r} sink_exists={esink.exists()} sink_size={esink.stat().st_size if esink.exists() else None}",
            )
        except Exception:
            ck(f"extra_invalid_batch_{invalid_batch}_exception", False, traceback.format_exc())

    # ---------------- Extra: verify negative and duplicate+bad-tail recovery ----------------
    try:
        base = temp_root / "extra_verify_negative"
        vsrc = base / "source"
        vsrc.mkdir(parents=True, exist_ok=True)
        vsink = base / "sink.jsonl"
        vstate = base / "state"
        vcfg = base / "config.json"
        vexpected = {}

        z_events = make_events("verify-z", 3, 1730000000)
        a_events = make_events("verify-a", 3, 1731000000)
        write_new_events(vsrc / "z.log", z_events, vexpected, "z.log")
        write_new_events(vsrc / "a.log", a_events, vexpected, "a.log")
        write_config(vcfg, vsrc, vsink, vstate, batch_size=2)

        vrun = run_cli(workspace, ["run", "--config", str(vcfg), "--once"], timeout=20)
        ck("extra_verify_setup_run_exit0", vrun["rc"] == 0, f"rc={vrun['rc']} stderr={vrun['stderr']!r}")

        if vsink.exists():
            raw = vsink.read_bytes()
            if raw and not raw.endswith(b"\n"):
                raw += b"\n"
            raw_lines = raw.splitlines(keepends=True)
            duplicate_line = raw_lines[0] if raw_lines else b""
            vsink.write_bytes(raw + duplicate_line + b"{broken")

        bad_report, bad_verify_res = verify_object(
            workspace, vstate, base / "bad_report.json"
        )
        ck(
            "extra_verify_negative_report_present",
            isinstance(bad_report, dict),
            f"rc={bad_verify_res['rc']} stderr={bad_verify_res['stderr']!r} report={bad_report!r}",
        )
        ck(
            "extra_verify_negative_valid_false",
            isinstance(bad_report, dict) and bad_report.get("valid") is False,
            repr(bad_report),
        )
        ck(
            "extra_verify_negative_detects_corrupted_line",
            isinstance(bad_report, dict)
            and isinstance(bad_report.get("corrupted_lines"), int)
            and bad_report.get("corrupted_lines") >= 1,
            repr(bad_report),
        )
        ck(
            "extra_verify_negative_detects_duplicate",
            isinstance(bad_report, dict)
            and isinstance(bad_report.get("duplicates"), int)
            and bad_report.get("duplicates") >= 1,
            repr(bad_report),
        )

        shutil.rmtree(vstate, ignore_errors=True)
        vrecover = run_cli(
            workspace,
            ["run", "--config", str(vcfg), "--once"],
            timeout=20,
        )
        ck(
            "extra_duplicate_bad_tail_recovery_exit0",
            vrecover["rc"] == 0,
            f"rc={vrecover['rc']} stderr={vrecover['stderr']!r}",
        )
        vp = parse_sink(vsink)
        vids = record_ids(vp["records"])
        ck(
            "extra_duplicate_bad_tail_recovery_cleaned_6_unique",
            len(vp["records"]) == 6
            and len(set(vids)) == 6
            and set(vids) == set(vexpected.keys())
            and not vp["parse_errors"],
            f"records={len(vp['records'])} unique={len(set(vids))} errors={vp['parse_errors'][:3]}",
        )
        ck(
            "extra_duplicate_bad_tail_recovery_sorted",
            not vp["parse_errors"] and is_sorted_source_offset(vp["records"]),
            "recovered sink not sorted by (_source, _offset)",
        )
    except Exception:
        ck("extra_verify_negative_exception", False, traceback.format_exc())

    # ---------------- Extra: custom lock_file is honored ----------------
    custom_proc = None
    try:
        base = temp_root / "extra_custom_lock"
        lsrc = base / "source"
        lsrc.mkdir(parents=True, exist_ok=True)
        lsink = base / "sink.jsonl"
        lstate = base / "state"
        lock_path = base / "custom.lock"
        lcfg = base / "config.json"
        write_config(
            lcfg, lsrc, lsink, lstate, batch_size=10, lock_file=lock_path
        )

        cmd = [sys.executable, "-m", "spooler", "run", "--config", str(lcfg), "--once"]
        custom_proc = subprocess.Popen(
            cmd,
            cwd=str(workspace),
            env=make_env(workspace, {"SPOOLER_LOCK_HOLD_MS": "1000"}),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
        )

        lock_seen = False
        deadline = time.monotonic() + 0.8
        while time.monotonic() < deadline:
            if lock_path.exists():
                lock_seen = True
                break
            time.sleep(0.02)
        time.sleep(0.05)

        second_custom = run_cli(
            workspace,
            ["run", "--config", str(lcfg), "--once"],
            timeout=5,
        )
        ck(
            "extra_custom_lock_path_created",
            lock_seen,
            f"custom lock path did not appear: {lock_path}",
        )
        ck(
            "extra_custom_lock_second_exit3",
            second_custom["rc"] == 3,
            f"rc={second_custom['rc']} stderr={second_custom['stderr']!r}",
        )
        try:
            _, custom_err = custom_proc.communicate(timeout=6)
        except subprocess.TimeoutExpired:
            custom_proc.kill()
            _, custom_err = custom_proc.communicate(timeout=3)
            ck("extra_custom_lock_first_exit0", False, "first process timed out")
        else:
            ck(
                "extra_custom_lock_first_exit0",
                custom_proc.returncode == 0,
                f"rc={custom_proc.returncode} stderr={custom_err!r}",
            )
    except Exception:
        if custom_proc is not None and custom_proc.poll() is None:
            try:
                custom_proc.kill()
                custom_proc.communicate(timeout=3)
            except Exception:
                pass
        ck("extra_custom_lock_exception", False, traceback.format_exc())


def emit_result():
    result = {
        "pass": len(FAILURES) == 0 and all(item["pass"] for item in CHECKS),
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["pass"] else 1


def main():
    if len(sys.argv) != 2:
        ck("argument_workspace_dir", False, "usage: python3 check.py <workspace_dir>")
        return emit_result()

    workspace = Path(sys.argv[1]).resolve()
    if not workspace.is_dir():
        ck("workspace_directory_exists", False, f"not a directory: {workspace}")
        return emit_result()

    try:
        with tempfile.TemporaryDirectory(prefix="spooler_accept_") as temp_dir:
            run_all(workspace, Path(temp_dir))
    except Exception:
        ck("unhandled_exception", False, traceback.format_exc())

    return emit_result()


if __name__ == "__main__":
    sys.exit(main())
