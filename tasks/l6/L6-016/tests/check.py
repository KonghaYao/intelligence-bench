import os
import sys
import re
import json
import time
import shutil
import hashlib
import tempfile
import subprocess
from pathlib import Path
from datetime import datetime, timedelta
from dataclasses import dataclass


V1_KEYS = ["id", "name", "created_at"]
V2_KEYS = {"id", "name", "created_at", "display_name"}
V3_KEYS = ["id", "name", "display_name", "created_date", "created_time"]
V4_KEYS = [
    "id",
    "name",
    "display_name",
    "created_date",
    "created_time",
    "tags",
]
STEP_NAMES = ["v1->v2", "v2->v3", "v3->v4"]

CHECKS = []
FAILURES = []
WORKSPACE = None


@dataclass
class Result:
    returncode: object
    stdout: str
    stderr: str
    timed_out: bool = False


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def run_case(name, fn):
    try:
        fn()
    except BaseException as exc:
        msg = f"{type(exc).__name__}: {exc}"
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {msg}")
    else:
        CHECKS.append({"name": name, "pass": True})


def normalize_display_name(name):
    value = re.sub(r"\s+", " ", name.strip())
    return value if value else "anonymous"


def tags_from_display_name(display_name):
    tags = set()
    for token in display_name.split():
        token = re.sub(r"[^a-z0-9]+", "", token.lower())
        if token:
            tags.add(token)
    return sorted(tags)


def to_v2_record(rec):
    return {
        "id": rec["id"],
        "name": rec["name"],
        "created_at": rec["created_at"],
        "display_name": normalize_display_name(rec["name"]),
    }


def to_v3_record(rec):
    display_name = normalize_display_name(rec["name"])
    return {
        "id": rec["id"],
        "name": rec["name"],
        "display_name": display_name,
        "created_date": rec["created_at"][:10],
        "created_time": rec["created_at"][-8:],
    }


def to_v4_record(rec):
    v3 = to_v3_record(rec)
    return {
        "id": v3["id"],
        "name": v3["name"],
        "display_name": v3["display_name"],
        "created_date": v3["created_date"],
        "created_time": v3["created_time"],
        "tags": tags_from_display_name(v3["display_name"]),
    }


def build_v1_records():
    special_names = {
        1: "   \t  ",
        2: "  Alice   Wonderland  ",
        3: "  Foo_Bar!! Baz-QuX 42 ",
        4: "Alpha alpha! ALPHA?",
        5: "!!!  A_B  ---",
        6: "  MiXeD_中文 99  ",
    }
    records = []
    start = datetime(2023, 1, 1, 0, 0, 0)
    for i in range(1, 301):
        name = special_names.get(i, f"  Multi   Space User {i:03d}  ")
        created_at = (start + timedelta(seconds=i * 73)).strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
        records.append(
            {
                "id": i,
                "name": name,
                "created_at": created_at,
            }
        )
    return records


def write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(
        json.dumps(record, ensure_ascii=False) + "\n" for record in records
    )
    path.write_text(text, encoding="utf-8")


def load_jsonl(path):
    raw = path.read_text(encoding="utf-8")
    if raw == "":
        return []
    records = []
    for index, line in enumerate(raw.splitlines(), start=1):
        if line.strip() == "":
            raise AssertionError(f"{path}: blank JSONL line {index}")
        try:
            obj = json.loads(line)
        except Exception as exc:
            raise AssertionError(
                f"{path}: malformed JSON on line {index}: {exc}"
            ) from exc
        if not isinstance(obj, dict):
            raise AssertionError(
                f"{path}: line {index} is not a JSON object"
            )
        records.append(obj)
    return records


def prepare_v1_root(root, records):
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (root / "schema.json").write_text(
        json.dumps({"version": "v1"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    write_jsonl(data_dir / "records.jsonl", records)


def read_schema_version(root):
    obj = json.loads((root / "schema.json").read_text(encoding="utf-8"))
    require(isinstance(obj, dict), "schema.json is not a JSON object")
    require("version" in obj, "schema.json missing version")
    return obj["version"]


def make_env(extra=None):
    env = os.environ.copy()
    for key in list(env.keys()):
        if key.startswith("MIGRATOR_"):
            env.pop(key, None)
    env["PYTHONPATH"] = str(WORKSPACE)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env


def command_args(subcommand, root, *rest):
    return [
        sys.executable,
        "-m",
        "migrator",
        subcommand,
        "--root",
        str(root),
        *[str(x) for x in rest],
    ]


def as_text(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def run_cli(subcommand, root, *rest, env_extra=None, timeout=20):
    cmd = command_args(subcommand, root, *rest)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(WORKSPACE),
            env=make_env(env_extra),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return Result(proc.returncode, proc.stdout, proc.stderr, False)
    except subprocess.TimeoutExpired as exc:
        return Result(
            None,
            as_text(exc.stdout),
            as_text(exc.stderr),
            True,
        )


def require_rc(result, expected, label):
    if result.timed_out:
        raise AssertionError(
            f"{label}: timed out; stdout={result.stdout[:300]!r}; "
            f"stderr={result.stderr[:300]!r}"
        )
    if result.returncode != expected:
        raise AssertionError(
            f"{label}: expected exit {expected}, got {result.returncode}; "
            f"stdout={result.stdout[:500]!r}; stderr={result.stderr[:500]!r}"
        )


def parse_stdout_json(result, label):
    text = result.stdout.strip()
    require(text != "", f"{label}: empty JSON stdout")
    try:
        return json.loads(text)
    except Exception as exc:
        raise AssertionError(
            f"{label}: invalid JSON stdout {text[:500]!r}: {exc}"
        ) from exc


def expect_plan(root, expected_steps):
    result = run_cli("plan", root)
    require_rc(result, 0, "plan")
    obj = parse_stdout_json(result, "plan")
    require(isinstance(obj, list), f"plan output is not an array: {obj!r}")
    require(
        obj == expected_steps,
        f"plan expected {expected_steps!r}, got {obj!r}",
    )


def expect_status(root, version, applied, pending, last_step):
    result = run_cli("status", root, "--json")
    require_rc(result, 0, "status")
    obj = parse_stdout_json(result, "status")
    require(isinstance(obj, dict), "status output is not an object")
    for key in (
        "schema_version",
        "applied_steps",
        "last_step",
        "pending_steps",
        "dirty",
    ):
        require(key in obj, f"status missing key {key}: {obj!r}")
    require(
        obj["schema_version"] == version,
        f"status schema_version expected {version!r}, got {obj['schema_version']!r}",
    )
    require(
        obj["applied_steps"] == applied,
        f"status applied_steps expected {applied!r}, got {obj['applied_steps']!r}",
    )
    require(
        obj["pending_steps"] == pending,
        f"status pending_steps expected {pending!r}, got {obj['pending_steps']!r}",
    )
    require(
        obj["last_step"] == last_step,
        f"status last_step expected {last_step!r}, got {obj['last_step']!r}",
    )
    require(
        isinstance(obj["dirty"], bool) and obj["dirty"] is False,
        f"status dirty expected boolean false, got {obj['dirty']!r}",
    )


def expect_verify(root, version, expected_records=300, timeout=20):
    result = run_cli("verify", root, timeout=timeout)
    require_rc(result, 0, "verify")
    obj = parse_stdout_json(result, "verify")
    require(isinstance(obj, dict), "verify output is not an object")
    require(obj.get("valid") is True, f"verify valid expected true: {obj!r}")
    require(
        obj.get("version") == version,
        f"verify version expected {version!r}, got {obj.get('version')!r}",
    )
    require(
        obj.get("records") == expected_records,
        f"verify records expected {expected_records}, got {obj.get('records')!r}",
    )


def load_audit(root):
    path = root / "audit.jsonl"
    if not path.exists():
        return []
    return load_jsonl(path)


def audit_bytes(root):
    path = root / "audit.jsonl"
    return path.read_bytes() if path.exists() else b""


def backup_has_sha(root, records_path):
    backups = root / "backups"
    if not backups.exists():
        return False
    digest = hashlib.sha256(records_path.read_bytes()).hexdigest()
    digest_bytes = bytes.fromhex(digest)

    candidates = []
    if records_path.parent.exists():
        candidates.extend(records_path.parent.glob("*"))
    candidates.extend(backups.rglob("*"))

    seen = set()
    for candidate in candidates:
        if not candidate.is_file() or candidate == records_path:
            continue
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if digest in candidate.name.lower():
            return True
        try:
            raw = candidate.read_bytes()
        except Exception:
            continue
        if raw == digest_bytes:
            return True
        try:
            if digest in raw.decode("utf-8", errors="ignore").lower():
                return True
        except Exception:
            pass
    return False


def find_backup_matching(root, expected_records=None, expected_bytes=None):
    backups = root / "backups"
    if not backups.exists():
        return False
    for path in backups.rglob("records.jsonl"):
        try:
            raw = path.read_bytes()
        except Exception:
            continue
        if expected_bytes is not None:
            if raw != expected_bytes:
                continue
        else:
            try:
                parsed = load_jsonl(path)
            except Exception:
                continue
            if parsed != expected_records:
                continue
        if backup_has_sha(root, path):
            return True
    return False


def validate_apply_audit_record(record, step):
    source, target = step.split("->", 1)
    require(
        record.get("action") == "step_apply",
        f"audit action expected step_apply for {step}: {record!r}",
    )
    require(
        record.get("step") == step,
        f"audit step expected {step!r}: {record!r}",
    )
    require(
        record.get("from_version") == source,
        f"audit from_version expected {source!r}: {record!r}",
    )
    require(
        record.get("to_version") == target,
        f"audit to_version expected {target!r}: {record!r}",
    )


def count_audit(root, action, step):
    total = 0
    for record in load_audit(root):
        if record.get("action") == action and record.get("step") == step:
            total += 1
    return total


def check_v4_records(records, expected_v4):
    require(
        len(records) == 300,
        f"v4 record count expected 300, got {len(records)}",
    )
    require(
        records == expected_v4,
        "v4 records do not exactly match expected transformation",
    )
    for index, record in enumerate(records):
        require(
            list(record.keys()) == V4_KEYS,
            f"v4 record {index} key order expected {V4_KEYS}, "
            f"got {list(record.keys())}",
        )


def check_v3_records(records, expected_v3):
    require(
        len(records) == 300,
        f"v3 record count expected 300, got {len(records)}",
    )
    require(
        records == expected_v3,
        "v3 records do not exactly match expected transformation",
    )
    for index, record in enumerate(records):
        require(
            list(record.keys()) == V3_KEYS,
            f"v3 record {index} key order expected {V3_KEYS}, "
            f"got {list(record.keys())}",
        )


def check_v2_records(records, expected_v2):
    require(
        len(records) == 300,
        f"v2 record count expected 300, got {len(records)}",
    )
    require(
        records == expected_v2,
        "v2 records do not exactly match expected transformation",
    )
    for index, record in enumerate(records):
        require(
            set(record.keys()) == V2_KEYS,
            f"v2 record {index} keys expected {sorted(V2_KEYS)}, "
            f"got {list(record.keys())}",
        )


def execute():
    global WORKSPACE

    if len(sys.argv) != 2:
        raise AssertionError("usage: python3 check.py <workspace_dir>")

    WORKSPACE = Path(sys.argv[1]).resolve()
    if not WORKSPACE.is_dir():
        raise AssertionError(f"workspace_dir does not exist: {WORKSPACE}")

    records_v1 = build_v1_records()
    expected_v2 = [to_v2_record(record) for record in records_v1]
    expected_v3 = [to_v3_record(record) for record in records_v1]
    expected_v4 = [to_v4_record(record) for record in records_v1]

    ctx = {}

    with tempfile.TemporaryDirectory(prefix="migrator_accept_") as temp_dir:
        base = Path(temp_dir)

        root1 = base / "stage1_root"
        prepare_v1_root(root1, records_v1)
        initial_v1_bytes = (root1 / "data" / "records.jsonl").read_bytes()

        def case_stage1_plan_and_failed_commands():
            expect_plan(root1, STEP_NAMES)

            before_records = (root1 / "data" / "records.jsonl").read_bytes()
            before_schema = (root1 / "schema.json").read_bytes()

            result = run_cli("apply", root1, "--to", "v5")
            require_rc(result, 2, "apply --to v5")
            require(
                (root1 / "data" / "records.jsonl").read_bytes()
                == before_records,
                "failed apply --to v5 modified records",
            )
            require(
                (root1 / "schema.json").read_bytes() == before_schema,
                "failed apply --to v5 modified schema",
            )

            result = run_cli("apply", root1, "--to", "banana")
            require_rc(result, 2, "apply --to banana")
            require(
                (root1 / "data" / "records.jsonl").read_bytes()
                == before_records,
                "failed apply --to banana modified records",
            )
            require(
                (root1 / "schema.json").read_bytes() == before_schema,
                "failed apply --to banana modified schema",
            )

            result = run_cli("rollback", root1)
            require_rc(result, 2, "rollback without applied steps")
            require(
                (root1 / "data" / "records.jsonl").read_bytes()
                == before_records,
                "failed rollback modified records",
            )
            require(
                (root1 / "schema.json").read_bytes() == before_schema,
                "failed rollback modified schema",
            )
            require(
                all(
                    record.get("action") != "step_rollback"
                    for record in load_audit(root1)
                ),
                "failed rollback wrote a rollback audit record",
            )

        run_case("stage1_plan_and_failed_command_atomicity", case_stage1_plan_and_failed_commands)

        def case_stage1_apply_v4():
            result = run_cli("apply", root1, "--to", "v4")
            require_rc(result, 0, "stage1 apply --to v4")
            require(
                read_schema_version(root1) == "v4",
                "stage1 schema version is not v4",
            )
            expect_verify(root1, "v4", 300)

        run_case("stage1_apply_v4_and_verify", case_stage1_apply_v4)

        def case_stage1_semantics_backups_and_audit():
            records = load_jsonl(root1 / "data" / "records.jsonl")
            check_v4_records(records, expected_v4)
            ctx["stage1_v4_records"] = records

            require(
                find_backup_matching(root1, expected_bytes=initial_v1_bytes),
                "missing v1 backup with sha256 file for v1->v2",
            )
            require(
                find_backup_matching(root1, expected_records=expected_v2),
                "missing v2 backup with sha256 file for v2->v3",
            )
            require(
                find_backup_matching(root1, expected_records=expected_v3),
                "missing v3 backup with sha256 file for v3->v4",
            )

            ledger_path = root1 / "ledger.json"
            require(ledger_path.exists(), "ledger.json was not created")
            try:
                ledger_obj = json.loads(ledger_path.read_text(encoding="utf-8"))
            except Exception as exc:
                raise AssertionError(f"ledger.json is not valid JSON: {exc}") from exc
            require(
                isinstance(ledger_obj, dict),
                "ledger.json is not a JSON object",
            )

            audits = load_audit(root1)
            require(
                len(audits) == 3,
                f"stage1 audit expected 3 records, got {len(audits)}: {audits!r}",
            )
            for record, step in zip(audits, STEP_NAMES):
                validate_apply_audit_record(record, step)

        run_case(
            "stage1_v4_semantics_backups_sha_ledger_audit",
            case_stage1_semantics_backups_and_audit,
        )

        def case_stage1_idempotent():
            records_path = root1 / "data" / "records.jsonl"
            schema_path = root1 / "schema.json"
            before_records = records_path.read_bytes()
            before_schema = schema_path.read_bytes()
            before_audit = audit_bytes(root1)

            result = run_cli("apply", root1, "--to", "v4")
            require_rc(result, 0, "repeat apply --to v4")
            require(
                records_path.read_bytes() == before_records,
                "repeat apply --to v4 changed records.jsonl bytes",
            )
            require(
                schema_path.read_bytes() == before_schema,
                "repeat apply --to v4 changed schema.json bytes",
            )
            require(
                audit_bytes(root1) == before_audit,
                "repeat no-op apply appended audit records",
            )
            expect_verify(root1, "v4", 300)
            expect_status(
                root1,
                "v4",
                ["v1->v2", "v2->v3", "v3->v4"],
                [],
                "v3->v4",
            )
            expect_plan(root1, [])

        run_case("stage1_repeat_apply_byte_stability", case_stage1_idempotent)

        root2 = base / "stage2_root"
        prepare_v1_root(root2, records_v1)

        def case_stage2_v2():
            result = run_cli("apply", root2, "--to", "v2")
            require_rc(result, 0, "stage2 apply --to v2")
            require(read_schema_version(root2) == "v2", "schema not v2")
            expect_status(
                root2,
                "v2",
                ["v1->v2"],
                ["v2->v3", "v3->v4"],
                "v1->v2",
            )
            expect_verify(root2, "v2", 300)
            records = load_jsonl(root2 / "data" / "records.jsonl")
            check_v2_records(records, expected_v2)
            expect_plan(root2, ["v2->v3", "v3->v4"])
            ctx["stage2_v2_bytes"] = (
                root2 / "data" / "records.jsonl"
            ).read_bytes()
            audits = load_audit(root2)
            require(
                len(audits) == 1,
                f"v2 audit expected 1 record, got {len(audits)}",
            )
            validate_apply_audit_record(audits[0], "v1->v2")

        run_case("stage2_apply_v2_status_verify", case_stage2_v2)

        def case_stage2_v3():
            before_audit = audit_bytes(root2)
            result = run_cli("apply", root2, "--to", "v3")
            require_rc(result, 0, "stage2 apply --to v3")
            require(read_schema_version(root2) == "v3", "schema not v3")
            expect_status(
                root2,
                "v3",
                ["v1->v2", "v2->v3"],
                ["v3->v4"],
                "v2->v3",
            )
            expect_verify(root2, "v3", 300)
            records = load_jsonl(root2 / "data" / "records.jsonl")
            check_v3_records(records, expected_v3)
            require(
                audit_bytes(root2).startswith(before_audit),
                "audit.jsonl was not append-only across v2->v3",
            )
            require(
                find_backup_matching(
                    root2, expected_bytes=ctx["stage2_v2_bytes"]
                ),
                "missing exact v2 backup with sha256 file for v2->v3",
            )
            expect_plan(root2, ["v3->v4"])
            ctx["stage2_v3_records"] = records
            ctx["stage2_v3_bytes"] = (
                root2 / "data" / "records.jsonl"
            ).read_bytes()

        run_case("stage2_apply_v3_status_verify_append", case_stage2_v3)

        def case_stage2_v4_and_lower_target():
            before_audit = audit_bytes(root2)
            result = run_cli("apply", root2, "--to", "v4")
            require_rc(result, 0, "stage2 apply --to v4")
            require(read_schema_version(root2) == "v4", "schema not v4")
            expect_status(
                root2,
                "v4",
                ["v1->v2", "v2->v3", "v3->v4"],
                [],
                "v3->v4",
            )
            expect_verify(root2, "v4", 300)
            records = load_jsonl(root2 / "data" / "records.jsonl")
            check_v4_records(records, expected_v4)
            require(
                audit_bytes(root2).startswith(before_audit),
                "audit.jsonl was not append-only across v3->v4",
            )
            require(
                find_backup_matching(
                    root2, expected_bytes=ctx["stage2_v3_bytes"]
                ),
                "missing exact v3 backup with sha256 file for v3->v4",
            )
            expect_plan(root2, [])

            data_path = root2 / "data" / "records.jsonl"
            schema_path = root2 / "schema.json"
            before_records = data_path.read_bytes()
            before_schema = schema_path.read_bytes()
            before_audit = audit_bytes(root2)

            result = run_cli("apply", root2, "--to", "v3")
            require_rc(result, 2, "stage2 apply --to v3 at v4")
            require(
                data_path.read_bytes() == before_records,
                "failed downward apply changed records.jsonl",
            )
            require(
                schema_path.read_bytes() == before_schema,
                "failed downward apply changed schema.json",
            )
            require(
                audit_bytes(root2) == before_audit,
                "failed downward apply appended audit",
            )

            ctx["stage2_root"] = root2
            ctx["stage2_v4_records"] = records

        run_case(
            "stage2_apply_v4_status_verify_and_reject_downgrade",
            case_stage2_v4_and_lower_target,
        )

        def make_crash_case(point):
            def case():
                crash_root = base / f"crash_{point}"
                prepare_v1_root(crash_root, records_v1)
                v1_bytes = (
                    crash_root / "data" / "records.jsonl"
                ).read_bytes()

                result = run_cli(
                    "apply",
                    crash_root,
                    "--to",
                    "v2",
                    env_extra={"MIGRATOR_CRASH_POINT": point},
                )
                require_rc(result, 17, f"crash point {point}")

                formal_records = load_jsonl(
                    crash_root / "data" / "records.jsonl"
                )
                require(
                    len(formal_records) == 300,
                    f"{point}: formal records count expected 300, "
                    f"got {len(formal_records)}",
                )

                schema_version = read_schema_version(crash_root)
                if point == "after_backup":
                    require(
                        schema_version == "v1",
                        "after_backup schema must remain v1",
                    )
                    require(
                        formal_records == records_v1,
                        "after_backup formal records changed",
                    )
                elif point == "after_replace":
                    require(
                        schema_version == "v1",
                        "after_replace schema must remain v1",
                    )
                    require(
                        formal_records == expected_v2,
                        "after_replace formal records are not complete v2 records",
                    )
                elif point == "after_schema":
                    require(
                        schema_version == "v2",
                        "after_schema schema must be v2",
                    )
                    require(
                        formal_records == expected_v2,
                        "after_schema formal records are not complete v2 records",
                    )
                else:
                    raise AssertionError(f"unknown crash point {point}")

                require(
                    count_audit(crash_root, "step_apply", "v1->v2") == 0,
                    f"{point}: crashed uncommitted step was audited as success",
                )
                require(
                    find_backup_matching(
                        crash_root, expected_bytes=v1_bytes
                    ),
                    f"{point}: backup for v1->v2 missing or sha256 invalid",
                )

                result = run_cli("apply", crash_root, "--to", "v2")
                require_rc(result, 0, f"{point} recovery apply --to v2")
                require(
                    read_schema_version(crash_root) == "v2",
                    f"{point}: recovery schema not v2",
                )
                expect_verify(crash_root, "v2", 300)
                recovered = load_jsonl(
                    crash_root / "data" / "records.jsonl"
                )
                check_v2_records(recovered, expected_v2)
                require(
                    count_audit(crash_root, "step_apply", "v1->v2") == 1,
                    f"{point}: v1->v2 success audit count is not 1 after recovery",
                )

                result = run_cli("apply", crash_root, "--to", "v4")
                require_rc(result, 0, f"{point} final apply --to v4")
                expect_verify(crash_root, "v4", 300)
                final_records = load_jsonl(
                    crash_root / "data" / "records.jsonl"
                )
                target = ctx.get("stage1_v4_records", expected_v4)
                require(
                    final_records == target,
                    f"{point}: final v4 records differ from stage1 result",
                )
                require(
                    count_audit(crash_root, "step_apply", "v1->v2") == 1,
                    f"{point}: v1->v2 success audit duplicated after final apply",
                )

            return case

        for crash_point in ("after_backup", "after_replace", "after_schema"):
            run_case(
                f"stage3_crash_{crash_point}_recovery_and_audit",
                make_crash_case(crash_point),
            )

        def case_stale_tmp_file():
            stale_root = base / "stale_tmp_root"
            prepare_v1_root(stale_root, records_v1)
            (stale_root / "data" / "records.jsonl.tmp").write_bytes(
                b'{"id": 999, "name": "half'
            )
            result = run_cli("apply", stale_root, "--to", "v2")
            require_rc(result, 0, "apply with stale records.jsonl.tmp")
            require(
                read_schema_version(stale_root) == "v2",
                "stale tmp run did not reach v2",
            )
            records = load_jsonl(
                stale_root / "data" / "records.jsonl"
            )
            check_v2_records(records, expected_v2)
            expect_verify(stale_root, "v2", 300)

        run_case("stale_records_tmp_is_cleaned_or_ignored", case_stale_tmp_file)

        stage2_root = ctx.get("stage2_root", root2)

        def case_stage4_rollback():
            before_audit = audit_bytes(stage2_root)
            result = run_cli("rollback", stage2_root)
            require_rc(result, 0, "stage4 rollback from v4")
            require(
                read_schema_version(stage2_root) == "v3",
                "rollback did not restore schema v3",
            )
            records = load_jsonl(
                stage2_root / "data" / "records.jsonl"
            )
            target_v3 = ctx.get("stage2_v3_records", expected_v3)
            require(
                records == target_v3,
                "rollback records differ from stage2 v3 records",
            )
            check_v3_records(records, expected_v3)
            expect_verify(stage2_root, "v3", 300)
            expect_status(
                stage2_root,
                "v3",
                ["v1->v2", "v2->v3"],
                ["v3->v4"],
                "v2->v3",
            )
            require(
                audit_bytes(stage2_root).startswith(before_audit),
                "rollback did not append to audit.jsonl",
            )
            audits = load_audit(stage2_root)
            rollback_records = [
                record
                for record in audits
                if record.get("action") == "step_rollback"
                and record.get("step") == "v3->v4"
            ]
            require(
                len(rollback_records) == 1,
                f"expected one v3->v4 rollback audit, got {rollback_records!r}",
            )
            rb = rollback_records[0]
            for key in ("action", "step", "from_version", "to_version"):
                require(key in rb, f"rollback audit missing {key}: {rb!r}")
            require(
                rb.get("from_version") and rb.get("to_version"),
                f"rollback audit from/to versions empty: {rb!r}",
            )
            ctx["after_rollback_audit_bytes"] = audit_bytes(stage2_root)

        run_case("stage4_rollback_v4_to_v3", case_stage4_rollback)

        def case_stage4_reapply_v4():
            before_audit = audit_bytes(stage2_root)
            result = run_cli("apply", stage2_root, "--to", "v4")
            require_rc(result, 0, "stage4 reapply --to v4")
            require(
                read_schema_version(stage2_root) == "v4",
                "reapply did not restore schema v4",
            )
            records = load_jsonl(
                stage2_root / "data" / "records.jsonl"
            )
            check_v4_records(records, expected_v4)
            expect_verify(stage2_root, "v4", 300)
            expect_status(
                stage2_root,
                "v4",
                ["v1->v2", "v2->v3", "v3->v4"],
                [],
                "v3->v4",
            )
            expected_prefix = ctx.get(
                "after_rollback_audit_bytes", before_audit
            )
            require(
                audit_bytes(stage2_root).startswith(expected_prefix),
                "reapply did not append to audit.jsonl",
            )
            require(
                count_audit(stage2_root, "step_apply", "v1->v2") == 1,
                "v1->v2 apply audit count changed after rollback/reapply",
            )
            require(
                count_audit(stage2_root, "step_apply", "v2->v3") == 1,
                "v2->v3 apply audit count changed after rollback/reapply",
            )
            require(
                count_audit(stage2_root, "step_apply", "v3->v4") == 2,
                "v3->v4 apply audit should occur twice after reapply",
            )
            require(
                count_audit(stage2_root, "step_rollback", "v3->v4") == 1,
                "v3->v4 rollback audit should occur exactly once",
            )

        run_case("stage4_reapply_v4_and_audit_history", case_stage4_reapply_v4)

        def case_stage4_compat_read():
            out3 = base / "view_v3.jsonl"
            result = run_cli(
                "read",
                stage2_root,
                "--version",
                "v3",
                "--out",
                out3,
            )
            require_rc(result, 0, "read --version v3")
            require(out3.exists(), "read v3 did not create output file")
            view3 = load_jsonl(out3)
            check_v3_records(view3, expected_v3)

            out2 = base / "view_v2.jsonl"
            result = run_cli(
                "read",
                stage2_root,
                "--version",
                "v2",
                "--out",
                out2,
            )
            require_rc(result, 0, "read --version v2")
            require(out2.exists(), "read v2 did not create output file")
            view2 = load_jsonl(out2)
            require(len(view2) == 300, f"read v2 count {len(view2)} != 300")
            require(
                view2 == expected_v2,
                "read v2 records do not match inverse v3->v2 transform",
            )
            for index, record in enumerate(view2):
                require(
                    set(record.keys()) == V2_KEYS,
                    f"read v2 record {index} keys expected {sorted(V2_KEYS)}, "
                    f"got {list(record.keys())}",
                )

            out1 = base / "view_v1.jsonl"
            result = run_cli(
                "read",
                stage2_root,
                "--version",
                "v1",
                "--out",
                out1,
            )
            require_rc(result, 0, "read --version v1")
            require(out1.exists(), "read v1 did not create output file")
            view1 = load_jsonl(out1)
            require(
                len(view1) == 300,
                f"read v1 count {len(view1)} != 300",
            )
            require(
                view1 == records_v1,
                "read v1 records do not match original v1 records",
            )
            for index, record in enumerate(view1):
                require(
                    list(record.keys()) == V1_KEYS,
                    f"read v1 record {index} key order expected {V1_KEYS}, "
                    f"got {list(record.keys())}",
                )
                require(
                    record["created_at"] == records_v1[index]["created_at"],
                    f"read v1 record {index} created_at mismatch",
                )

            out5 = base / "view_v5.jsonl"
            if out5.exists():
                out5.unlink()
            result = run_cli(
                "read",
                stage2_root,
                "--version",
                "v5",
                "--out",
                out5,
            )
            require_rc(result, 2, "read --version v5")
            require(
                not out5.exists(),
                "failed read --version v5 created output file",
            )

        run_case(
            "stage4_compat_read_v3_v2_v1_and_reject_v5",
            case_stage4_compat_read,
        )

        def case_verify_negative():
            corrupt_root = base / "corrupt_verify_root"
            shutil.copytree(stage2_root, corrupt_root)
            records_path = corrupt_root / "data" / "records.jsonl"
            records = load_jsonl(records_path)
            records[0]["name"] = "Tampered Name"
            write_jsonl(records_path, records)

            result = run_cli("verify", corrupt_root)
            require_rc(result, 1, "verify with checksum mismatch")
            obj = parse_stdout_json(result, "verify failure")
            require(
                obj.get("valid") is False,
                f"verify failure valid expected false: {obj!r}",
            )
            require(
                obj.get("reason"),
                f"verify failure missing non-empty reason: {obj!r}",
            )

            records = load_jsonl(records_path)
            records[0].pop("display_name", None)
            write_jsonl(records_path, records)

            result = run_cli("verify", corrupt_root)
            require_rc(result, 1, "verify with schema-invalid record")
            obj = parse_stdout_json(result, "verify schema failure")
            require(
                obj.get("valid") is False,
                f"verify schema failure valid expected false: {obj!r}",
            )
            require(
                obj.get("reason"),
                f"verify schema failure missing reason: {obj!r}",
            )

        run_case("verify_negative_cases", case_verify_negative)

        def case_stage5_lock():
            lock_root = base / "stage5_lock_root"
            prepare_v1_root(lock_root, records_v1)
            result = run_cli("apply", lock_root, "--to", "v2")
            require_rc(result, 0, "stage5 setup apply --to v2")
            expect_verify(lock_root, "v2", 300)

            cmd = command_args("apply", lock_root, "--to", "v4")
            proc = subprocess.Popen(
                cmd,
                cwd=str(WORKSPACE),
                env=make_env({"MIGRATOR_LOCK_HOLD_MS": "3000"}),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            start_time = time.monotonic()
            try:
                time.sleep(0.15)

                second_apply = run_cli(
                    "apply", lock_root, "--to", "v4", timeout=6
                )
                require_rc(second_apply, 3, "concurrent second apply")
                require(
                    second_apply.stderr.startswith("LOCKED:"),
                    "concurrent apply stderr does not start with LOCKED:: "
                    f"{second_apply.stderr!r}",
                )

                second_rollback = run_cli(
                    "rollback", lock_root, timeout=6
                )
                require_rc(
                    second_rollback, 3, "concurrent rollback during apply"
                )
                require(
                    second_rollback.stderr.startswith("LOCKED:"),
                    "concurrent rollback stderr does not start with LOCKED:: "
                    f"{second_rollback.stderr!r}",
                )

                expect_verify(lock_root, "v2", 300, timeout=1.0)

                try:
                    stdout, stderr = proc.communicate(timeout=12)
                except subprocess.TimeoutExpired as exc:
                    proc.kill()
                    stdout, stderr = proc.communicate()
                    raise AssertionError(
                        f"lock holder process timed out: {exc}"
                    ) from exc

                elapsed = time.monotonic() - start_time
                require(
                    proc.returncode == 0,
                    f"lock holder exited {proc.returncode}; "
                    f"stdout={stdout[:300]!r}; stderr={stderr[:300]!r}",
                )
                require(
                    elapsed >= 2.5,
                    f"MIGRATOR_LOCK_HOLD_MS was not honored; elapsed={elapsed:.3f}s",
                )
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()

            expect_verify(lock_root, "v4", 300)
            expect_status(
                lock_root,
                "v4",
                ["v1->v2", "v2->v3", "v3->v4"],
                [],
                "v3->v4",
            )

            after_release = run_cli("apply", lock_root, "--to", "v4")
            require_rc(
                after_release, 0, "apply after lock holder exit"
            )
            require(
                count_audit(lock_root, "step_apply", "v1->v2") == 1,
                "concurrent lock attempts duplicated v1->v2 audit",
            )

        run_case("stage5_concurrent_lock_and_release", case_stage5_lock)


def main():
    try:
        execute()
    except BaseException as exc:
        CHECKS.append({"name": "harness", "pass": False})
        FAILURES.append(f"harness: {type(exc).__name__}: {exc}")

    passed = (
        len(CHECKS) > 0
        and len(FAILURES) == 0
        and all(check["pass"] is True for check in CHECKS)
    )
    output = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(output, ensure_ascii=False, separators=(",", ":")))
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
