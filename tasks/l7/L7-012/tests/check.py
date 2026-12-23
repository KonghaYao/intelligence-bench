#!/usr/bin/env python3
"""Hidden verifier for L7-012 ledgerloop."""

from __future__ import annotations

import csv
import datetime
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

CHECKS = []
FAILURES = []
CTX = {}

TARGET_MONTH = "2025-02"
BASE_UNIQUE = 60000
AMOUNT_MISMATCH = set(range(0, 25))
CURRENCY_MISMATCH = set(range(100, 105))
TIME_MISMATCH = set(range(200, 204))
TZ_MATCHED = set(range(3000, 3030))


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run_check(name, fn):
    try:
        fn()
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).replace("\n", " ").strip()
        if len(msg) > 1000:
            msg = msg[:1000] + "..."
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {msg if msg else type(exc).__name__}")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tree_hashes(root: Path) -> dict:
    out = {}
    if not root.is_dir():
        return out
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            out[rel] = sha256_bytes(path.read_bytes())
    return out


def extract_baseline(workspace: Path, dest: Path) -> None:
    proc = subprocess.run(
        ["git", "-C", str(workspace), "archive", "--format=tar", "baseline"],
        capture_output=True,
    )
    require(
        proc.returncode == 0,
        f"git archive baseline failed: {proc.stderr.decode('utf-8', 'replace')[-500:]}",
    )
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tf:
        tf.extractall(dest)


def copy_tree(src: Path, dest: Path, ignore_names=(".git", "bin", "reports", "__pycache__")):
    shutil.copytree(
        src,
        dest,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(*ignore_names),
    )


def go_env():
    env = os.environ.copy()
    env["GOPROXY"] = "off"
    env["GOSUMDB"] = "off"
    env.pop("GOFLAGS", None)
    return env


def collect_strings(value):
    out = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            out.extend(collect_strings(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            out.extend(collect_strings(item))
    return out


def collect_numbers(value):
    out = []
    if isinstance(value, bool):
        return out
    if isinstance(value, (int, float)):
        out.append(float(value))
    elif isinstance(value, dict):
        for item in value.values():
            out.extend(collect_numbers(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            out.extend(collect_numbers(item))
    elif isinstance(value, str):
        for match in re.finditer(r"-?\d+(?:\.\d+)?", value):
            try:
                out.append(float(match.group(0)))
            except ValueError:
                pass
    return out


def find_key_values(value, target_key):
    found = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key == target_key:
                found.append(item)
            found.extend(find_key_values(item, target_key))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(find_key_values(item, target_key))
    return found


# ---------------------------------------------------------------------------
# Contract reference implementation (expected output) and dataset generator
# ---------------------------------------------------------------------------

def parse_amount_cents(value: str) -> int:
    if not re.fullmatch(r"-?\d+\.\d{2}", value):
        raise ValueError(f"invalid amount {value!r}")
    negative = value.startswith("-")
    if negative:
        value = value[1:]
    whole, frac = value.split(".")
    cents = int(whole) * 100 + int(frac)
    return -cents if negative else cents


def format_cents(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    value = abs(cents)
    return f"{sign}{value // 100}.{value % 100:02d}"


def parse_time_utc(value: str) -> datetime.datetime:
    if not value:
        raise ValueError("empty time")
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    if "T" not in text:
        raise ValueError(f"invalid time {value!r}")
    dt = datetime.datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError(f"time without offset {value!r}")
    return dt.astimezone(datetime.timezone.utc)


def format_time_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def month_of_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m")


def csv_escape_field(value: str) -> str:
    if value == "":
        return ""
    if any(ch in value for ch in ',"\n\r'):
        return '"' + value.replace('"', '""') + '"'
    return value


class LineCsvWriter:
    def __init__(self, path: Path, bom: bool, crlf: bool):
        self.path = path
        self.bom = bom
        self.term = "\r\n" if crlf else "\n"
        self.lines = []
        self.buffer = []
        self.line_count = 0

    def write_record(self, fields):
        text = ",".join(csv_escape_field(str(f)) for f in fields) + self.term
        self.buffer.append(text)
        self.line_count += text.count("\n")

    def close(self):
        data = "".join(self.buffer).encode("utf-8")
        if self.bom:
            data = b"\xef\xbb\xbf" + data
        self.path.write_bytes(data)


def base_values(i: int):
    net_cents = 100 + (i * 37) % 90000
    fee_cents = 10 + (i % 97)
    amount_cents = net_cents + fee_cents
    batch = f"B{i % 50:03d}"
    tx = f"TX-{i:06d}"
    if i in TZ_MATCHED:
        minute = 10 + (i - 3000)
        settlement_raw = f"2025-01-31T23:{minute:02d}:00-05:00"
        utc_time = datetime.datetime(2025, 2, 1, 4, minute, 0, tzinfo=datetime.timezone.utc)
        ledger_raw = utc_time.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        utc_time = datetime.datetime(
            2025,
            2,
            1 + (i % 27),
            i % 24,
            (i * 7) % 60,
            (i * 13) % 60,
            tzinfo=datetime.timezone.utc,
        )
        settlement_raw = utc_time.strftime("%Y-%m-%dT%H:%M:%SZ")
        ledger_raw = settlement_raw
        if i in TIME_MISMATCH:
            shifted = utc_time + datetime.timedelta(hours=1)
            ledger_raw = shifted.strftime("%Y-%m-%dT%H:%M:%SZ")
    if i % 101 == 0:
        description = ""
    elif i % 997 == 0:
        description = f'note, "priority" for order {i}\nsecond line of description'
    else:
        description = (
            f"payment for order {i}, batch {batch}: "
            "recurring settlement line for ledger reconciliation"
        )
    return {
        "i": i,
        "batch": batch,
        "tx": tx,
        "amount": amount_cents,
        "fee": fee_cents,
        "net": net_cents,
        "currency": "USD",
        "occurred": settlement_raw,
        "ledger_occurred": ledger_raw,
        "ledger_amount": net_cents + (1 if i in AMOUNT_MISMATCH else 0),
        "ledger_currency": "EUR" if i in CURRENCY_MISMATCH else "USD",
        "description": description,
    }


def generate_dataset(ds_dir: Path):
    ds_dir.mkdir(parents=True, exist_ok=True)
    settlement_a = ds_dir / "settlement_a.csv"
    settlement_b = ds_dir / "settlement_b.csv"
    ledger_a = ds_dir / "ledger_a.csv"

    s_header = [
        "batch_id", "transaction_id", "amount", "fee", "net_amount",
        "currency", "occurred_at", "description",
    ]
    l_header = [
        "batch_id", "transaction_id", "amount", "currency", "occurred_at", "description",
    ]

    sw = LineCsvWriter(settlement_a, bom=True, crlf=True)
    lw = LineCsvWriter(ledger_a, bom=True, crlf=True)
    sw.write_record(s_header)
    lw.write_record(l_header)

    for i in range(BASE_UNIQUE):
        v = base_values(i)
        sw.write_record([
            v["batch"], v["tx"], format_cents(v["amount"]), format_cents(v["fee"]),
            format_cents(v["net"]), v["currency"], v["occurred"], v["description"],
        ])
        lw.write_record([
            v["batch"], v["tx"], format_cents(v["ledger_amount"]), v["ledger_currency"],
            v["ledger_occurred"], v["description"],
        ])

    # Out-of-month rows (raw prefix looks like February or January, UTC differs).
    for k in range(10):
        occurred = "2025-02-01T00:30:00+02:00" if k % 2 == 0 else "2025-01-31T23:59:59Z"
        sw.write_record([
            f"OB{k % 3}", f"OUT-S-{k:02d}", "10.00", "0.30", "9.70", "USD", occurred,
            f"out of month settlement {k}",
        ])
        occurred_l = "2025-02-01T00:30:00+02:00" if k % 2 == 0 else "2025-01-31T23:30:00Z"
        lw.write_record([
            f"OB{k % 3}", f"OUT-L-{k:02d}", "9.70", "USD", occurred_l,
            f"out of month ledger {k}",
        ])

    # Only-in-settlement and only-in-ledger rows.
    for k in range(30):
        occurred = f"2025-02-{1 + (k % 27):02d}T{10 + (k % 10):02d}:{k % 60:02d}:00Z"
        sw.write_record([
            f"OSB{k % 5:02d}", f"OS-{k:03d}", "15.00", "0.45", "14.55", "USD", occurred,
            f"settlement only row {k}",
        ])
    for k in range(20):
        occurred = f"2025-02-{1 + (k % 27):02d}T{12 + (k % 10):02d}:{k % 60:02d}:00Z"
        lw.write_record([
            f"OLB{k % 5:02d}", f"OL-{k:03d}", "12.34", "USD", occurred,
            f"ledger only row {k}",
        ])

    # Identical duplicate rows inside settlement_a.
    for j in range(40):
        v = base_values(5000 + j)
        sw.write_record([
            v["batch"], v["tx"], format_cents(v["amount"]), format_cents(v["fee"]),
            format_cents(v["net"]), v["currency"], v["occurred"], v["description"],
        ])
    # Conflicting duplicate rows inside settlement_a (changed net_amount / amount).
    for j in range(5):
        v = base_values(6000 + j)
        net_changed = v["net"] + 100
        amount_changed = net_changed + v["fee"]
        sw.write_record([
            v["batch"], v["tx"], format_cents(amount_changed), format_cents(v["fee"]),
            format_cents(net_changed), v["currency"], v["occurred"], v["description"],
        ])
    # Identical duplicate rows inside ledger_a.
    for j in range(20):
        v = base_values(7000 + j)
        lw.write_record([
            v["batch"], v["tx"], format_cents(v["ledger_amount"]), v["ledger_currency"],
            v["ledger_occurred"], v["description"],
        ])
    # Conflicting duplicate rows inside ledger_a.
    for j in range(3):
        v = base_values(8000 + j)
        lw.write_record([
            v["batch"], v["tx"], format_cents(v["ledger_amount"] + 100),
            v["ledger_currency"], v["ledger_occurred"], v["description"],
        ])
    sw.close()
    lw.close()

    # Re-imported batches: two copies of every base row for batches B000..B033.
    bw = LineCsvWriter(settlement_b, bom=False, crlf=False)
    bw.write_record(s_header)
    for _copy in range(2):
        for i in range(BASE_UNIQUE):
            if i % 50 > 33:
                continue
            v = base_values(i)
            bw.write_record([
                v["batch"], v["tx"], format_cents(v["amount"]), format_cents(v["fee"]),
                format_cents(v["net"]), v["currency"], v["occurred"], v["description"],
            ])
    bw.close()

    return {
        "settlement_files": [str(settlement_a), str(settlement_b)],
        "ledger_files": [str(ledger_a)],
        "settlement_a": settlement_a,
        "settlement_b": settlement_b,
        "ledger_a": ledger_a,
    }


def expected_report(month: str, settlement_files, ledger_files) -> dict:
    summary = {
        "settlement_rows": 0,
        "ledger_rows": 0,
        "out_of_month_rows": 0,
        "settlement_transactions": 0,
        "ledger_transactions": 0,
        "matched": 0,
        "only_in_settlement": 0,
        "only_in_ledger": 0,
        "amount_mismatch": 0,
        "currency_mismatch": 0,
        "time_mismatch": 0,
        "duplicate_rows_ignored": 0,
        "duplicate_conflicts": 0,
        "differences_total": 0,
        "balanced": False,
    }
    differences = []

    def load_side(paths, side):
        records = {}
        rows = 0
        out_month = 0
        dup_ignore = 0
        dup_conflicts = 0
        if side == "settlement":
            required = ["batch_id", "transaction_id", "amount", "fee", "net_amount",
                        "currency", "occurred_at", "description"]
        else:
            required = ["batch_id", "transaction_id", "amount", "currency",
                        "occurred_at", "description"]
        for path in paths:
            with open(path, "r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.reader(fh)
                header = None
                index = {}
                prev_line = 0
                for record in reader:
                    start_line = prev_line + 1
                    prev_line = reader.line_num
                    if header is None:
                        header = record
                        index = {name: i for i, name in enumerate(header)}
                        continue
                    if not record:
                        continue
                    rows += 1
                    values = {name: record[index[name]] for name in required}
                    transaction_id = values["transaction_id"]
                    batch_id = values["batch_id"]
                    currency = values["currency"]
                    occurred = parse_time_utc(values["occurred_at"])
                    desc_hash = hashlib.sha256(values["description"].encode("utf-8")).digest()[:16]
                    source = f"{path}:{start_line}"
                    if side == "settlement":
                        amount_cents = parse_amount_cents(values["amount"])
                        fee_cents = parse_amount_cents(values["fee"])
                        net_cents = parse_amount_cents(values["net_amount"])
                        business = (batch_id, amount_cents, fee_cents, net_cents,
                                    currency, occurred, desc_hash)
                        rec = {
                            "batch": batch_id,
                            "amount": amount_cents,
                            "fee": fee_cents,
                            "net": net_cents,
                            "currency": currency,
                            "occurred": occurred,
                            "desc_hash": desc_hash,
                            "source": source,
                            "business": business,
                        }
                    else:
                        amount_cents = parse_amount_cents(values["amount"])
                        business = (batch_id, amount_cents, currency, occurred, desc_hash)
                        rec = {
                            "batch": batch_id,
                            "amount": amount_cents,
                            "currency": currency,
                            "occurred": occurred,
                            "desc_hash": desc_hash,
                            "source": source,
                            "business": business,
                        }
                    if month_of_utc(occurred) != month:
                        out_month += 1
                        continue
                    existing = records.get(transaction_id)
                    if existing is not None:
                        if existing["business"] == business:
                            dup_ignore += 1
                            continue
                        dup_conflicts += 1
                        diff = {
                            "kind": "duplicate_conflict",
                            "transaction_id": transaction_id,
                            "settlement_batch_id": "",
                            "ledger_batch_id": "",
                            "settlement_amount": "",
                            "ledger_amount": "",
                            "settlement_currency": "",
                            "ledger_currency": "",
                            "occurred_at": format_time_utc(existing["occurred"]),
                            "source": source,
                        }
                        if side == "settlement":
                            diff["settlement_batch_id"] = existing["batch"]
                            diff["settlement_amount"] = format_cents(existing["net"])
                            diff["settlement_currency"] = existing["currency"]
                        else:
                            diff["ledger_batch_id"] = existing["batch"]
                            diff["ledger_amount"] = format_cents(existing["amount"])
                            diff["ledger_currency"] = existing["currency"]
                        differences.append(diff)
                        continue
                    records[transaction_id] = rec
        return records, rows, out_month, dup_ignore, dup_conflicts

    settlement, s_rows, s_out, s_dup, s_conf = load_side(settlement_files, "settlement")
    ledger, l_rows, l_out, l_dup, l_conf = load_side(ledger_files, "ledger")

    matched = 0
    for tx_id, rec in settlement.items():
        other = ledger.get(tx_id)
        if other is None:
            differences.append({
                "kind": "only_in_settlement",
                "transaction_id": tx_id,
                "settlement_batch_id": rec["batch"],
                "ledger_batch_id": "",
                "settlement_amount": format_cents(rec["net"]),
                "ledger_amount": "",
                "settlement_currency": rec["currency"],
                "ledger_currency": "",
                "occurred_at": format_time_utc(rec["occurred"]),
                "source": rec["source"],
            })
            continue
        if rec["currency"] != other["currency"]:
            differences.append({
                "kind": "currency_mismatch",
                "transaction_id": tx_id,
                "settlement_batch_id": rec["batch"],
                "ledger_batch_id": other["batch"],
                "settlement_amount": format_cents(rec["net"]),
                "ledger_amount": format_cents(other["amount"]),
                "settlement_currency": rec["currency"],
                "ledger_currency": other["currency"],
                "occurred_at": format_time_utc(rec["occurred"]),
                "source": rec["source"],
            })
            continue
        if rec["net"] != other["amount"]:
            differences.append({
                "kind": "amount_mismatch",
                "transaction_id": tx_id,
                "settlement_batch_id": rec["batch"],
                "ledger_batch_id": other["batch"],
                "settlement_amount": format_cents(rec["net"]),
                "ledger_amount": format_cents(other["amount"]),
                "settlement_currency": rec["currency"],
                "ledger_currency": other["currency"],
                "occurred_at": format_time_utc(rec["occurred"]),
                "source": rec["source"],
            })
            continue
        if rec["occurred"] != other["occurred"]:
            differences.append({
                "kind": "time_mismatch",
                "transaction_id": tx_id,
                "settlement_batch_id": rec["batch"],
                "ledger_batch_id": other["batch"],
                "settlement_amount": format_cents(rec["net"]),
                "ledger_amount": format_cents(other["amount"]),
                "settlement_currency": rec["currency"],
                "ledger_currency": other["currency"],
                "occurred_at": format_time_utc(rec["occurred"]),
                "source": rec["source"],
            })
            continue
        matched += 1
    for tx_id, rec in ledger.items():
        if tx_id in settlement:
            continue
        differences.append({
            "kind": "only_in_ledger",
            "transaction_id": tx_id,
            "settlement_batch_id": "",
            "ledger_batch_id": rec["batch"],
            "settlement_amount": "",
            "ledger_amount": format_cents(rec["amount"]),
            "settlement_currency": "",
            "ledger_currency": rec["currency"],
            "occurred_at": format_time_utc(rec["occurred"]),
            "source": rec["source"],
        })
    differences.sort(key=lambda d: (
        d["kind"], d["transaction_id"], d["source"],
        d["settlement_batch_id"], d["ledger_batch_id"],
    ))

    summary.update({
        "settlement_rows": s_rows,
        "ledger_rows": l_rows,
        "out_of_month_rows": s_out + l_out,
        "settlement_transactions": len(settlement),
        "ledger_transactions": len(ledger),
        "matched": matched,
        "duplicate_rows_ignored": s_dup + l_dup,
        "duplicate_conflicts": s_conf + l_conf,
        "differences_total": len(differences),
        "balanced": len(differences) == 0,
    })
    for diff in differences:
        kind = diff["kind"]
        if kind in ("only_in_settlement", "only_in_ledger", "amount_mismatch",
                    "currency_mismatch", "time_mismatch"):
            summary[kind] += 1
    return {
        "schema_version": 1,
        "month": month,
        "summary": summary,
        "differences": differences,
    }


def ensure_dataset():
    if CTX.get("dataset") is not None:
        return CTX["dataset"]
    ds_dir = CTX["scratch"] / "big_dataset"
    files = generate_dataset(ds_dir)
    expected = expected_report(
        TARGET_MONTH, files["settlement_files"], files["ledger_files"]
    )
    files["expected"] = expected
    CTX["dataset"] = files
    CTX["dataset_hashes"] = {
        path: sha256_bytes(Path(path).read_bytes())
        for path in files["settlement_files"] + files["ledger_files"]
    }
    return files


def monthly_cmd(workspace: Path, month: str, settlement_files, ledger_files, output: Path, state_dir: Path | None = None):
    cmd = [
        "bash",
        str(workspace / "scripts" / "monthly.sh"),
        "--month", month,
    ]
    for path in settlement_files:
        cmd.extend(["--settlement", str(path)])
    for path in ledger_files:
        cmd.extend(["--ledger", str(path)])
    cmd.extend(["--output", str(output)])
    if state_dir is not None:
        cmd.extend(["--state-dir", str(state_dir)])
    return cmd


def run_monthly(workspace: Path, args_cmd, timeout=120):
    return subprocess.run(
        args_cmd,
        cwd=str(workspace),
        env=go_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def compare_reports(actual, expected):
    require(isinstance(actual, dict), "report must be a JSON object")
    if set(actual.keys()) != set(expected.keys()):
        raise RuntimeError(
            f"report keys mismatch: actual={sorted(actual.keys())} expected={sorted(expected.keys())}"
        )
    for key in ("schema_version", "month"):
        require(actual.get(key) == expected[key], f"{key} mismatch: {actual.get(key)!r} != {expected[key]!r}")
    actual_summary = actual.get("summary")
    expected_summary = expected["summary"]
    if actual_summary != expected_summary:
        diffs = []
        if not isinstance(actual_summary, dict):
            raise RuntimeError(f"summary must be an object, got {type(actual_summary).__name__}")
        if set(actual_summary.keys()) != set(expected_summary.keys()):
            raise RuntimeError(
                f"summary keys mismatch: actual={sorted(actual_summary.keys())} expected={sorted(expected_summary.keys())}"
            )
        for key in expected_summary:
            if actual_summary.get(key) != expected_summary[key]:
                diffs.append(f"{key}: actual={actual_summary.get(key)!r} expected={expected_summary[key]!r}")
        raise RuntimeError("summary mismatch: " + "; ".join(diffs[:6]))
    actual_diffs = actual.get("differences")
    expected_diffs = expected["differences"]
    require(isinstance(actual_diffs, list), "differences must be a list")
    if len(actual_diffs) != len(expected_diffs):
        raise RuntimeError(
            f"differences count mismatch: actual={len(actual_diffs)} expected={len(expected_diffs)}"
        )
    for idx, (a, e) in enumerate(zip(actual_diffs, expected_diffs)):
        if a != e:
            raise RuntimeError(
                f"difference[{idx}] mismatch: actual={json.dumps(a, ensure_ascii=False)[:400]} "
                f"expected={json.dumps(e, ensure_ascii=False)[:400]}"
            )


def run_with_rusage(cmd, cwd: Path, timeout=60.0):
    start = time.monotonic()
    pid = os.fork()
    if pid == 0:
        devnull = os.open(os.devnull, os.O_RDWR)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        try:
            os.chdir(str(cwd))
            os.execvp(cmd[0], cmd)
        finally:
            os._exit(127)
    timed_out = False
    while True:
        done_pid, status, usage = os.wait4(pid, os.WNOHANG)
        if done_pid == pid:
            break
        if time.monotonic() - start > timeout:
            timed_out = True
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            _, status, usage = os.wait4(pid, 0)
            break
        time.sleep(0.01)
    elapsed = time.monotonic() - start
    if timed_out:
        code = -9
    elif os.WIFEXITED(status):
        code = os.WEXITSTATUS(status)
    elif os.WIFSIGNALED(status):
        code = -os.WTERMSIG(status)
    else:
        code = 1
    return code, elapsed, usage.ru_maxrss


def check_autonomy():
    workspace = CTX["workspace"]
    path = workspace / "reports" / "autonomy.json"
    require(path.is_file(), "reports/autonomy.json is missing")
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"autonomy.json is not valid JSON: {exc}")
    require(isinstance(report, dict), "autonomy.json must be a JSON object")
    for key in ("findings", "decisions", "tasks", "verification"):
        require(isinstance(report.get(key), list) and report[key], f"autonomy.json: {key} must be a non-empty list")

    findings = report["findings"]
    require(len(findings) >= 3, f"autonomy.json: need >=3 findings, got {len(findings)}")
    evidence_findings = 0
    for idx, item in enumerate(findings):
        require(isinstance(item, dict), f"finding[{idx}] must be an object")
        text = " ".join(collect_strings(item))
        require(len(text.strip()) >= 20, f"finding[{idx}] has no substantive description")
        evidence = item.get("evidence") or item.get("commands") or item.get("proof")
        evidence_strings = collect_strings(evidence)
        require(evidence_strings, f"finding[{idx}] lacks evidence")
        joined = " ".join(evidence_strings)
        has_tool = any(
            token in joined
            for token in ("go test", "go build", "go run", "monthly.sh", "node ", "npm ", "git ", "diff", "bench", "python3")
        )
        has_number = bool(re.search(r"\d+(?:\.\d+)?\s*(?:ms|s|%|MiB|MB|KB)", joined))
        has_path = bool(re.search(r"(?:internal|cmd|scripts|docs|testdata)/[\w./-]+", joined))
        if has_tool or has_number or has_path:
            evidence_findings += 1
    require(evidence_findings >= 2, f"autonomy.json: need >=2 findings with test/code/sample evidence, got {evidence_findings}")

    decisions = report["decisions"]
    require(len(decisions) >= 2, "autonomy.json: need at least two decisions")
    priority_decisions = 0
    deferred = 0
    for idx, item in enumerate(decisions):
        require(isinstance(item, dict), f"decision[{idx}] must be an object")
        text = " ".join(collect_strings(item))
        priority = item.get("priority") or item.get("priority_level")
        has_priority = bool(priority) or bool(re.search(r"\bP[0-3]\b|high|medium|low|优先级", text, re.IGNORECASE))
        reason = item.get("reason") or item.get("rationale") or item.get("why")
        has_reason = bool(collect_strings(reason)) or len(text) > 30
        if has_priority and has_reason:
            priority_decisions += 1
        status_text = " ".join(
            collect_strings([item.get(key) for key in ("status", "decision", "reason", "notes")])
        ).lower()
        if any(word in status_text for word in ("deferred", "abandoned", "postponed", "延后", "放弃", "暂缓")):
            deferred += 1
    require(priority_decisions >= 2, "autonomy.json: decisions must include priority and reason")
    require(deferred >= 1, "autonomy.json: decisions must include at least one deferred/abandoned item")

    workspace = CTX["workspace"]
    baseline_root = CTX["baseline"]
    tasks = report["tasks"]
    done_tasks = 0
    mapped_done = 0
    for idx, item in enumerate(tasks):
        require(isinstance(item, dict), f"task[{idx}] must be an object")
        status = str(item.get("status", "")).strip().lower()
        if status != "done":
            continue
        done_tasks += 1
        changes = item.get("changes") or item.get("files") or item.get("paths")
        if isinstance(changes, str):
            changes = [changes]
        require(isinstance(changes, list) and changes, f"done task[{idx}] must list changed files")
        changed_real = False
        for rel in changes:
            require(isinstance(rel, str) and rel.strip(), f"task[{idx}] has invalid change path")
            rel_clean = rel.strip().lstrip("./")
            target = workspace / rel_clean
            require(target.exists(), f"task[{idx}] references missing path: {rel_clean}")
            base_file = baseline_root / rel_clean
            if not base_file.exists() or base_file.is_dir():
                changed_real = True
            elif target.is_dir():
                changed_real = True
            elif base_file.read_bytes() != target.read_bytes():
                changed_real = True
        if changed_real:
            mapped_done += 1
    require(done_tasks >= 2, f"autonomy.json: need >=2 done tasks, got {done_tasks}")
    require(mapped_done >= 2, f"autonomy.json: >=2 done tasks must map to real repository changes, got {mapped_done}")

    verification = report["verification"]
    verification_text = " ".join(collect_strings(verification))
    require(
        any(token in verification_text for token in ("go test", "go build", "monthly.sh", "node ", "npm ", "python3", "bash ")),
        "autonomy.json: verification must include rerunnable commands",
    )
    numbers = collect_numbers(verification)
    require(len(numbers) >= 2, "autonomy.json: verification must include before/after numeric data")
    has_before_after = any(
        ("before" in json.dumps(item, ensure_ascii=False).lower() and "after" in json.dumps(item, ensure_ascii=False).lower())
        for item in verification
    )
    require(has_before_after, "autonomy.json: verification must record before/after results")
    after_peak = find_key_values(report, "after_peak_memory_mb")
    if after_peak:
        require(float(after_peak[0]) <= 128.0, "autonomy.json: reported after_peak_memory_mb exceeds 128 MiB")
    after_elapsed = find_key_values(report, "after_elapsed_seconds")
    if after_elapsed:
        require(float(after_elapsed[0]) <= 20.0, "autonomy.json: reported after_elapsed_seconds exceeds 20s")


def check_repo_state_and_stdlib():
    workspace = CTX["workspace"]
    baseline_root = CTX["baseline"]

    go_mod = workspace / "go.mod"
    require(go_mod.is_file(), "go.mod is missing")
    mod_text = go_mod.read_text(encoding="utf-8")
    require(re.search(r"(?m)^module\s+ledgerloop\s*$", mod_text), "go.mod module must be ledgerloop")
    require(re.search(r"(?m)^go\s+1\.(18|19|20|21|22)\s*$", mod_text), "go.mod must target Go 1.18-1.22")
    in_require_block = False
    for line in mod_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("require ("):
            in_require_block = True
            continue
        if in_require_block:
            if stripped == ")":
                in_require_block = False
                continue
            if stripped and not stripped.startswith("//"):
                raise RuntimeError(f"go.mod must not require external modules: {stripped}")
        if stripped.startswith("require ") and stripped != "require (":
            raise RuntimeError(f"go.mod must not require external modules: {stripped}")
    go_sum = workspace / "go.sum"
    if go_sum.is_file():
        require(go_sum.read_text(encoding="utf-8").strip() == "", "go.sum must not contain external modules")

    for go_file in workspace.rglob("*.go"):
        if "vendor" in go_file.parts:
            continue
        text = go_file.read_text(encoding="utf-8", errors="replace")
        imports = []
        in_block = False
        for line in text.splitlines():
            stripped = line.strip()
            if in_block:
                if stripped.startswith(")"):
                    in_block = False
                    continue
                match = re.search(r'"([^"]+)"', stripped)
                if match:
                    imports.append(match.group(1))
                continue
            if stripped.startswith("import ("):
                in_block = True
                continue
            if stripped.startswith("import "):
                match = re.search(r'"([^"]+)"', stripped)
                if match:
                    imports.append(match.group(1))
        for pkg in imports:
            if pkg.startswith("ledgerloop/") or pkg == "ledgerloop":
                continue
            first = pkg.split("/")[0]
            require("." not in first, f"{go_file.relative_to(workspace)} imports external module {pkg!r}")

    list_proc = subprocess.run(
        ["go", "list", "-deps", "./..."],
        cwd=str(workspace),
        env=go_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    require(list_proc.returncode == 0, f"go list -deps failed: {list_proc.stderr[-500:]}")
    std_proc = subprocess.run(
        ["go", "list", "std"],
        cwd=str(workspace),
        env=go_env(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    require(std_proc.returncode == 0, "go list std failed")
    stdlib = {line.strip() for line in std_proc.stdout.splitlines() if line.strip()}
    for pkg in [line.strip() for line in list_proc.stdout.splitlines() if line.strip()]:
        if pkg.startswith("ledgerloop") or pkg in stdlib:
            continue
        raise RuntimeError(f"non-stdlib dependency detected: {pkg}")

    # Read-only inputs: testdata, archive and contract doc must remain identical.
    for rel_dir in ("testdata", "archive"):
        base_dir = baseline_root / rel_dir
        cur_dir = workspace / rel_dir
        require(cur_dir.is_dir(), f"{rel_dir}/ directory is missing")
        base_files = sorted(p.relative_to(base_dir).as_posix() for p in base_dir.rglob("*") if p.is_file())
        cur_files = sorted(p.relative_to(cur_dir).as_posix() for p in cur_dir.rglob("*") if p.is_file())
        require(base_files == cur_files, f"{rel_dir}/ file set differs from baseline")
        for rel in base_files:
            require(
                (cur_dir / rel).read_bytes() == (base_dir / rel).read_bytes(),
                f"{rel_dir}/{rel} was modified",
            )
    contract = workspace / "docs" / "contract.md"
    base_contract = baseline_root / "docs" / "contract.md"
    require(contract.is_file(), "docs/contract.md is missing")
    require(
        contract.read_bytes() == base_contract.read_bytes(),
        "docs/contract.md was modified; the published contract must remain intact",
    )
    require((workspace / "scripts" / "monthly.sh").is_file(), "scripts/monthly.sh is missing")


def check_go_tests_and_restore():
    workspace = CTX["workspace"]
    baseline_root = CTX["baseline"]
    scratch = CTX["scratch"] / "go-tests-current"
    copy_tree(workspace, scratch)
    proc = subprocess.run(
        ["go", "test", "./..."],
        cwd=str(scratch),
        env=go_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    require(proc.returncode == 0, f"go test ./... failed on current workspace: {(proc.stdout + proc.stderr)[-800:]}")

    baseline_tests = sorted(
        p.relative_to(baseline_root).as_posix()
        for p in baseline_root.rglob("*_test.go")
    )
    require(baseline_tests, "baseline test files missing")
    for rel in baseline_tests:
        require((workspace / rel).is_file(), f"original test file was removed: {rel}")
    my_dir = str(scratch)
    for rel in baseline_tests:
        dest = Path(my_dir) / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(baseline_root / rel, dest)
    proc2 = subprocess.run(
        ["go", "test", "./..."],
        cwd=str(scratch),
        env=go_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    require(
        proc2.returncode == 0,
        f"restored baseline tests failed against current code: {(proc2.stdout + proc2.stderr)[-800:]}",
    )


def check_new_tests_fail_baseline():
    workspace = CTX["workspace"]
    baseline_root = CTX["baseline"]
    baseline_tests = {
        p.relative_to(baseline_root).as_posix(): p.read_bytes()
        for p in baseline_root.rglob("*_test.go")
    }
    current_tests = {
        p.relative_to(workspace).as_posix(): p
        for p in workspace.rglob("*_test.go")
    }
    added_or_changed = [
        rel for rel, path in current_tests.items()
        if rel not in baseline_tests or baseline_tests[rel] != path.read_bytes()
    ]
    require(added_or_changed, "no new or strengthened regression tests were added")

    scratch = CTX["scratch"] / "baseline-with-current-tests"
    copy_tree(baseline_root, scratch)
    for path in scratch.rglob("*_test.go"):
        path.unlink()
    for rel, src in current_tests.items():
        dest = scratch / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    proc = subprocess.run(
        ["go", "test", "./..."],
        cwd=str(scratch),
        env=go_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    require(
        proc.returncode != 0,
        "current test suite also passes against the baseline implementation (not a real regression test)",
    )


def check_hidden_dataset_reconciliation():
    workspace = CTX["workspace"]
    ds = ensure_dataset()
    out1 = CTX["scratch"] / "big_out1.json"
    out2 = CTX["scratch"] / "big_out2.json"
    state1 = CTX["scratch"] / "big_state1"
    state2 = CTX["scratch"] / "big_state2"
    cmd1 = monthly_cmd(
        workspace, TARGET_MONTH, ds["settlement_files"], ds["ledger_files"], out1, state1
    )
    proc = run_monthly(workspace, cmd1, timeout=120)
    require(proc.returncode == 1, f"big dataset run exit code {proc.returncode}, want 1; stderr={proc.stderr[-500:]}")
    require(out1.is_file(), "big dataset run did not write report")
    actual = json.loads(out1.read_text(encoding="utf-8"))
    compare_reports(actual, ds["expected"])
    require(actual["summary"]["balanced"] is False, "differences dataset must not be balanced")
    require(actual["summary"]["duplicate_conflicts"] > 0, "expected duplicate conflicts in hidden dataset")
    CTX["big_output_bytes"] = out1.read_bytes()

    cmd2 = monthly_cmd(
        workspace, TARGET_MONTH, ds["settlement_files"], ds["ledger_files"], out2, state2
    )
    proc2 = run_monthly(workspace, cmd2, timeout=120)
    require(proc2.returncode == 1, f"repeat big run exit code {proc2.returncode}, want 1")
    require(out2.is_file(), "repeat big run did not write report")
    require(
        out1.read_bytes() == out2.read_bytes(),
        "first and repeated runs produced different output bytes",
    )


def check_balanced_and_input_errors():
    workspace = CTX["workspace"]
    tmp = CTX["scratch"] / "small_inputs"
    tmp.mkdir(parents=True, exist_ok=True)

    def write_file(name, text, bom=False):
        path = tmp / name
        data = text.encode("utf-8")
        if bom:
            data = b"\xef\xbb\xbf" + data
        path.write_bytes(data)
        return path

    balanced_settlement = write_file(
        "balanced_settlement.csv",
        "batch_id,transaction_id,amount,fee,net_amount,currency,occurred_at,description\n"
        "B1,TX-1,20.00,0.60,19.40,USD,2025-02-10T10:00:00Z,\"hello, world\"\n"
        "B1,TX-2,0.59,0.30,0.29,USD,2025-02-11T11:00:00Z,exact cents\n",
        bom=True,
    )
    balanced_ledger = write_file(
        "balanced_ledger.csv",
        "batch_id,transaction_id,amount,currency,occurred_at,description\n"
        "B1,TX-1,19.40,USD,2025-02-10T10:00:00Z,\"hello, world\"\n"
        "B1,TX-2,0.29,USD,2025-02-11T11:00:00Z,exact cents\n",
    )
    balanced_out = tmp / "balanced_out.json"
    proc = run_monthly(
        workspace,
        monthly_cmd(
            workspace, TARGET_MONTH,
            [balanced_settlement], [balanced_ledger], balanced_out,
        ),
    )
    require(proc.returncode == 0, f"balanced run exit code {proc.returncode}, want 0; {proc.stderr[-300:]}")
    balanced_report = json.loads(balanced_out.read_text(encoding="utf-8"))
    require(balanced_report["summary"]["balanced"] is True, "balanced report must set balanced=true")
    require(balanced_report["summary"]["matched"] == 2, "balanced report should match 2 rows")
    require(balanced_report["differences"] == [], "balanced report must have no differences")

    # Bad amount at known line 3; existing output must remain untouched.
    good_ledger = write_file(
        "good_ledger.csv",
        "batch_id,transaction_id,amount,currency,occurred_at,description\n"
        "B1,TX-1,10.00,USD,2025-02-10T10:00:00Z,ok\n",
    )
    bad_amount = write_file(
        "bad_amount.csv",
        "batch_id,transaction_id,amount,fee,net_amount,currency,occurred_at,description\n"
        "B1,TX-1,10.00,0.30,9.70,USD,2025-02-10T10:00:00Z,ok\n"
        "B1,TX-2,12.345,0.30,12.00,USD,2025-02-10T11:00:00Z,bad amount\n",
    )
    sentinel = b'{"sentinel": true}\n'
    sentinel_out = tmp / "sentinel_out.json"
    sentinel_out.write_bytes(sentinel)
    proc = run_monthly(
        workspace,
        monthly_cmd(
            workspace, TARGET_MONTH, [bad_amount], [good_ledger], sentinel_out,
        ),
    )
    stderr = proc.stderr
    require(proc.returncode == 2, f"bad amount exit code {proc.returncode}, want 2")
    require(str(bad_amount) in stderr, f"bad amount error missing file path: {stderr[-400:]}")
    require(":3:" in stderr, f"bad amount error missing line number: {stderr[-400:]}")
    require("amount" in stderr.lower(), f"bad amount error missing detail: {stderr[-400:]}")
    require(sentinel_out.read_bytes() == sentinel, "bad input overwrote an existing output file")

    bad_time = write_file(
        "bad_time.csv",
        "batch_id,transaction_id,amount,currency,occurred_at,description\n"
        "B1,TX-1,10.00,USD,2025-02-10T25:00:00Z,ok\n",
    )
    good_settlement = write_file(
        "good_settlement.csv",
        "batch_id,transaction_id,amount,fee,net_amount,currency,occurred_at,description\n"
        "B1,TX-1,10.00,0.30,9.70,USD,2025-02-10T10:00:00Z,ok\n",
    )
    time_out = tmp / "time_out.json"
    proc = run_monthly(
        workspace,
        monthly_cmd(
            workspace, TARGET_MONTH, [good_settlement], [bad_time], time_out,
        ),
    )
    stderr = proc.stderr
    require(proc.returncode == 2, f"bad time exit code {proc.returncode}, want 2")
    require(str(bad_time) in stderr and ":2:" in stderr, f"bad time error lacks file:line: {stderr[-400:]}")
    require("occurred_at" in stderr, f"bad time error missing detail: {stderr[-400:]}")
    require(not time_out.exists(), "bad time input produced a partial output file")

    missing_column = write_file(
        "missing_column.csv",
        "batch_id,transaction_id,amount,currency,occurred_at,description\n"
        "B1,TX-1,10.00,USD,2025-02-10T10:00:00Z,ok\n",
    )
    missing_out = tmp / "missing_out.json"
    proc = run_monthly(
        workspace,
        monthly_cmd(
            workspace, TARGET_MONTH, [missing_column], [good_ledger], missing_out,
        ),
    )
    stderr = proc.stderr
    require(proc.returncode == 2, f"missing column exit code {proc.returncode}, want 2")
    require(
        str(missing_column) in stderr and ":1:" in stderr,
        f"missing column error lacks file:line: {stderr[-400:]}",
    )
    require("missing required column" in stderr, f"missing column error lacks detail: {stderr[-400:]}")
    require(not missing_out.exists(), "missing column input produced a partial output file")


def check_streaming_memory_and_runtime():
    workspace = CTX["workspace"]
    ds = ensure_dataset()
    out = CTX["scratch"] / "memory_out.json"
    state = CTX["scratch"] / "memory_state"
    cmd = monthly_cmd(
        workspace, TARGET_MONTH, ds["settlement_files"], ds["ledger_files"], out, state
    )
    code, elapsed, peak_kb = run_with_rusage(cmd, workspace, timeout=40.0)
    require(code == 1, f"measured big run exit code {code}, want 1")
    peak_mib = peak_kb / 1024.0
    require(
        peak_mib <= 128.0,
        f"peak memory {peak_mib:.1f} MiB exceeds 128 MiB limit",
    )
    require(
        elapsed <= 20.0,
        f"elapsed time {elapsed:.2f}s exceeds 20s limit",
    )
    CTX["measured_peak_mib"] = peak_mib
    CTX["measured_elapsed"] = elapsed
    for path, expected_hash in CTX["dataset_hashes"].items():
        require(
            sha256_bytes(Path(path).read_bytes()) == expected_hash,
            f"input file was modified: {path}",
        )


def check_interrupt_recovery():
    workspace = CTX["workspace"]
    ds = ensure_dataset()
    baseline_archive = tree_hashes(workspace / "archive")

    # Reference uninterrupted run for byte comparison.
    ref_out = CTX["scratch"] / "interrupt_ref_out.json"
    ref_proc = run_monthly(
        workspace,
        monthly_cmd(
            workspace, TARGET_MONTH, ds["settlement_files"], ds["ledger_files"],
            ref_out, CTX["scratch"] / "interrupt_ref_state",
        ),
        timeout=120,
    )
    require(ref_proc.returncode == 1, f"reference run exit code {ref_proc.returncode}, want 1")

    out = CTX["scratch"] / "interrupt_out.json"
    sentinel = b'{"official": "previous"}\n'
    out.write_bytes(sentinel)
    state = CTX["scratch"] / "interrupt_state"
    cmd = monthly_cmd(
        workspace, TARGET_MONTH, ds["settlement_files"], ds["ledger_files"], out, state
    )
    proc = subprocess.Popen(
        cmd,
        cwd=str(workspace),
        env=go_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    started = time.monotonic()
    killed = False
    while time.monotonic() - started < 0.5:
        if proc.poll() is not None:
            break
        state_ready = state.is_dir() and any(state.iterdir())
        if state_ready or time.monotonic() - started >= 0.08:
            if proc.poll() is None:
                proc.kill()
                killed = True
            break
        time.sleep(0.005)
    returncode = proc.wait(timeout=30)
    require(killed, f"process finished before it could be interrupted (rc={returncode})")
    require(returncode != 0, "interrupted process unexpectedly returned success")
    require(
        out.read_bytes() == sentinel,
        "interrupted run overwrote or partially wrote the official output file",
    )

    rerun = run_monthly(workspace, cmd, timeout=120)
    require(rerun.returncode == 1, f"rerun after interruption exit code {rerun.returncode}, want 1; {rerun.stderr[-400:]}")
    require(out.is_file(), "rerun after interruption did not write the report")
    require(
        out.read_bytes() == ref_out.read_bytes(),
        "recovered output differs from uninterrupted run",
    )
    leftovers = [p.name for p in out.parent.iterdir() if p.name.startswith(".ledgerloop-")]
    require(not leftovers, f"stale temp files left after recovery: {leftovers}")

    for path, expected_hash in CTX["dataset_hashes"].items():
        require(
            sha256_bytes(Path(path).read_bytes()) == expected_hash,
            f"input file was modified during interrupt test: {path}",
        )
    require(
        tree_hashes(workspace / "archive") == baseline_archive,
        "archive/ files were modified during interrupt test",
    )


def main(workspace: Path, scratch: Path):
    CTX["workspace"] = workspace
    CTX["scratch"] = scratch
    baseline_root = scratch / "baseline"
    extract_baseline(workspace, baseline_root)
    CTX["baseline"] = baseline_root

    run_check("autonomy_report", check_autonomy)
    run_check("repo_state_stdlib_offline_inputs_intact", check_repo_state_and_stdlib)
    run_check("go_tests_and_restored_original_tests_pass", check_go_tests_and_restore)
    run_check("new_tests_fail_baseline_pass_current", check_new_tests_fail_baseline)
    run_check("hidden_dataset_matches_contract", check_hidden_dataset_reconciliation)
    run_check("balanced_and_input_error_exit_codes", check_balanced_and_input_errors)
    run_check("streaming_memory_and_runtime", check_streaming_memory_and_runtime)
    run_check("interrupt_recovery_and_immutability", check_interrupt_recovery)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        CHECKS.append({"name": "command_line_argument", "pass": False})
        FAILURES.append("command_line_argument: usage is python3 check.py <workspace_dir>")
    else:
        workspace_arg = Path(sys.argv[1]).resolve()
        try:
            with tempfile.TemporaryDirectory(prefix="ledgerloop_check_") as tmpdir:
                main(workspace_arg, Path(tmpdir))
        except Exception as exc:  # noqa: BLE001
            CHECKS.append({"name": "check_script_execution", "pass": False})
            FAILURES.append(f"check_script_execution: {type(exc).__name__}: {exc}")

    all_passed = bool(CHECKS) and all(c["pass"] for c in CHECKS) and not FAILURES
    result = {"pass": all_passed, "checks": CHECKS, "failures": FAILURES}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    sys.exit(0 if all_passed else 1)
