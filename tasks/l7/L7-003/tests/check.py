#!/usr/bin/env python3
"""Hidden verifier for L7-003 queueboard."""

from __future__ import annotations

import concurrent.futures
import difflib
import hashlib
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

CHECKS: list[dict] = []
FAILURES: list[str] = []
WORKSPACE: Path | None = None
WORKROOT: Path | None = None
BUILT: dict[str, Path] = {}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run_check(name, fn):
    try:
        fn()
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).replace("\n", " ").strip()
        if len(msg) > 1200:
            msg = msg[:1200] + "..."
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {msg if msg else type(exc).__name__}")


def base_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "GOPROXY": "off",
            "GOFLAGS": "-mod=mod",
            "GOTOOLCHAIN": "local",
            "CGO_ENABLED": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    return env


def git(args: list[str], binary: bool = False, cwd: Path | None = None):
    target = cwd or WORKSPACE
    cmd = ["git", "-c", "safe.directory=*", "-C", str(target)] + args
    return subprocess.run(cmd, capture_output=True, text=not binary, timeout=60)


def git_show(rel: str) -> bytes:
    proc = git(["show", f"baseline:{rel}"], binary=True)
    return proc.stdout if proc.returncode == 0 else b""


def baseline_file_list() -> list[str]:
    proc = git(["ls-tree", "-r", "--name-only", "baseline"])
    require(proc.returncode == 0, f"cannot list baseline tree: {proc.stderr.strip()}")
    return [line for line in proc.stdout.splitlines() if line.strip()]


def walk_files(root: Path, skip_dirs: set[str] | None = None) -> list[str]:
    skip = skip_dirs or set()
    results: list[str] = []
    if not root.is_dir():
        return results
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in skip)
        for name in sorted(filenames):
            results.append(Path(current, name).relative_to(root).as_posix())
    return results


def run_cmd(cmd: list[str], cwd: Path, timeout: int = 120, env: dict | None = None):
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env or base_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def go_bin() -> str:
    return shutil.which("go") or "go"


def extract_baseline(dest: Path) -> None:
    proc = git(["archive", "--format=tar", "baseline"], binary=True)
    require(
        proc.returncode == 0,
        f"git archive baseline failed: {proc.stderr.decode('utf-8', 'replace')}",
    )
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as archive:
        archive.extractall(dest)


def copy_current(dest: Path, ignore_tests: bool = False) -> None:
    patterns = [".git", "__pycache__", ".pytest_cache", "vendor"]
    if ignore_tests:
        patterns.append("vendor")
    shutil.copytree(
        WORKSPACE,
        dest,
        ignore=shutil.ignore_patterns(*patterns),
    )
    if ignore_tests:
        for test_file in list(dest.rglob("*_test.go")):
            test_file.unlink()


def check_baseline_git():
    proc = git(["rev-parse", "--verify", "baseline"])
    require(proc.returncode == 0, "missing git baseline tag")
    files = baseline_file_list()
    for required in ("go.mod", "cmd/queueboard/main.go", "internal/store/store.go"):
        require(required in files, f"baseline missing {required}")


def check_triage_record():
    report = WORKSPACE / "TRIAGE.md"
    require(report.is_file(), "missing TRIAGE.md")
    text = report.read_text(encoding="utf-8", errors="replace")
    lower = text.lower()
    require(len(text.strip()) >= 900, f"TRIAGE.md too short ({len(text.strip())} chars)")
    require("baseline" in lower, "TRIAGE.md must describe baseline reproduction")
    require(
        any(
            token in text
            for token in (
                "go test",
                "POST /tasks",
                "SIGTERM",
                "state.json",
                "healthz",
                "state file",
                "状态文件",
                "复现",
            )
        ),
        "TRIAGE.md missing reproducible baseline steps/observations",
    )
    require(
        re.search(
            r"(?:internal|cmd)/[A-Za-z0-9_./-]+\.go(?::\d+)?",
            text,
        )
        is not None,
        "TRIAGE.md missing Go source locations",
    )
    candidates = re.findall(
        r"候选\s*[0-9一二三四五六七八九十A-Za-z]+|candidate\s*[#0-9A-Za-z]+",
        text,
        flags=re.IGNORECASE,
    )
    require(len(candidates) >= 2, f"TRIAGE.md must compare at least two candidates (found {len(candidates)})")
    require(
        ("影响" in text or "impact" in lower)
        and ("风险" in text or "risk" in lower)
        and ("成本" in text or "cost" in lower)
        and ("优先级" in text or "priority" in lower),
        "TRIAGE.md must compare impact/risk/cost/priority",
    )
    require(
        ("成功标准" in text or "success criteria" in lower or "验收标准" in text),
        "TRIAGE.md must state success criteria",
    )


def go_source_files() -> list[str]:
    result = []
    for rel in walk_files(
        WORKSPACE, skip_dirs={".git", "vendor", "__pycache__", ".pytest_cache"}
    ):
        if not rel.endswith(".go") or rel.endswith("_test.go"):
            continue
        result.append(rel)
    return result


def strip_go_comments_and_logs(text: str) -> list[str]:
    cleaned = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("//", "/*", "*", "*/")):
            continue
        if re.match(r"^(log\.(Print|Printf|Println|Fatalf|Fatal)|fmt\.Print)", stripped):
            continue
        cleaned.append(stripped)
    return cleaned


def check_no_new_modules():
    gomod = WORKSPACE / "go.mod"
    require(gomod.is_file(), "go.mod missing")
    text = gomod.read_text(encoding="utf-8", errors="replace")
    require("module queueboard" in text, "go.mod module changed")
    require(
        re.search(r"(?m)^\s*require\b", text) is None,
        "go.mod must not declare third-party requirements",
    )
    require(not (WORKSPACE / "vendor").exists(), "vendor directory is not allowed")
    gosum = WORKSPACE / "go.sum"
    require(
        not (gosum.is_file() and gosum.read_text(encoding="utf-8", errors="replace").strip()),
        "go.sum with third-party dependencies is not allowed",
    )
    modules = run_cmd([go_bin(), "list", "-m", "all"], WORKSPACE, timeout=60)
    require(modules.returncode == 0, f"go list -m all failed: {modules.stderr[-400:]}")
    listed = [line.strip() for line in modules.stdout.splitlines() if line.strip()]
    require(listed == ["queueboard"], f"unexpected modules: {listed}")
    imports = run_cmd(
        [
            go_bin(),
            "list",
            "-f",
            '{{range .Imports}}{{.}}{{"\\n"}}{{end}}',
            "./...",
        ],
        WORKSPACE,
        timeout=60,
    )
    require(imports.returncode == 0, f"go list imports failed: {imports.stderr[-400:]}")
    for path in imports.stdout.split():
        first = path.split("/", 1)[0]
        if path.startswith("queueboard/"):
            continue
        require("." not in first, f"third-party import detected: {path}")


def check_substantive_change():
    files = baseline_file_list()
    baseline_set = set(files)
    changed_files = []
    changed_code_lines = 0
    for rel in go_source_files():
        cur_text = (WORKSPACE / rel).read_text(encoding="utf-8", errors="replace")
        base_text = git_show(rel).decode("utf-8", "replace") if rel in baseline_set else ""
        if cur_text == base_text:
            continue
        changed_files.append(rel)
        diff = difflib.unified_diff(
            strip_go_comments_and_logs(base_text),
            strip_go_comments_and_logs(cur_text),
            lineterm="",
        )
        for line in diff:
            if line.startswith(("+++", "---", "@@")):
                continue
            if line.startswith(("+", "-")):
                changed_code_lines += 1
    require(changed_files, "no non-test Go source file differs from baseline")
    require(
        changed_code_lines >= 5,
        f"Go source diff is too small or only comments/logs ({changed_code_lines} lines)",
    )


def build_binary(race: bool = False) -> Path:
    key = "race" if race else "normal"
    if key in BUILT and BUILT[key].is_file():
        return BUILT[key]
    assert WORKROOT is not None
    target = WORKROOT / f"queueboard-{key}"
    cmd = [go_bin(), "build"]
    if race:
        cmd.append("-race")
    cmd.extend(["-o", str(target), "./cmd/queueboard"])
    proc = run_cmd(cmd, WORKSPACE, timeout=120)
    require(proc.returncode == 0, f"go build{' -race' if race else ''} failed: {proc.stderr[-600:]}")
    require(target.is_file(), "go build did not produce a binary")
    BUILT[key] = target
    return target


def check_build_binary():
    build_binary(False)


def check_original_tests():
    assert WORKROOT is not None
    with tempfile.TemporaryDirectory(prefix="qb_orig_", dir=str(WORKROOT)) as td:
        target = Path(td) / "workspace"
        copy_current(target, ignore_tests=True)
        baseline_tests = [
            rel
            for rel in baseline_file_list()
            if rel.endswith("_test.go")
        ]
        require(baseline_tests, "baseline tests missing")
        for rel in baseline_tests:
            dest = target / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(git_show(rel))
        proc = run_cmd([go_bin(), "test", "./..."], target, timeout=120)
        require(
            proc.returncode == 0,
            f"original baseline tests fail on current code: {(proc.stdout + proc.stderr)[-700:]}",
        )


def check_current_tests():
    proc = run_cmd([go_bin(), "test", "./..."], WORKSPACE, timeout=120)
    require(
        proc.returncode == 0,
        f"go test ./... failed: {(proc.stdout + proc.stderr)[-700:]}",
    )


def check_current_tests_race():
    proc = run_cmd([go_bin(), "test", "-race", "./..."], WORKSPACE, timeout=150)
    require(
        proc.returncode == 0,
        f"go test -race ./... failed: {(proc.stdout + proc.stderr)[-700:]}",
    )


def changed_test_files() -> list[str]:
    baseline_set = set(baseline_file_list())
    changed = []
    for rel in walk_files(WORKSPACE, skip_dirs={".git", "vendor"}):
        if not rel.endswith("_test.go"):
            continue
        cur = (WORKSPACE / rel).read_bytes()
        base = git_show(rel) if rel in baseline_set else b""
        if cur != base:
            changed.append(rel)
    return changed


def check_regression_tests_distinguish():
    new_tests = changed_test_files()
    require(new_tests, "no new or updated Go regression tests found")
    assert WORKROOT is not None
    with tempfile.TemporaryDirectory(prefix="qb_reg_", dir=str(WORKROOT)) as td:
        tmp = Path(td)
        baseline = tmp / "baseline"
        extract_baseline(baseline)
        for rel in new_tests:
            dest = baseline / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes((WORKSPACE / rel).read_bytes())
        proc_race = run_cmd([go_bin(), "test", "-race", "./..."], baseline, timeout=150)
        proc_plain = run_cmd([go_bin(), "test", "./..."], baseline, timeout=120)
        require(
            proc_race.returncode != 0 or proc_plain.returncode != 0,
            "new regression tests pass on baseline (do not distinguish behavior)",
        )


def pick_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def http_json(base: str, method: str, path: str, payload=None, timeout: float = 5.0):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
            body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
            return resp.status, body
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
        except Exception:  # noqa: BLE001
            body = {"raw": raw.decode("utf-8", "replace")}
        return exc.code, body


class Service:
    def __init__(self, binary: Path, state_path: Path, workdir: Path):
        self.binary = binary
        self.state_path = state_path
        self.workdir = workdir
        self.port = pick_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.stdout_path = workdir / f"svc-{self.port}.out"
        self.stderr_path = workdir / f"svc-{self.port}.err"
        self.out_fh = open(self.stdout_path, "wb")
        self.err_fh = open(self.stderr_path, "wb")
        env = base_env()
        self.proc = subprocess.Popen(
            [
                str(binary),
                "-addr",
                f"127.0.0.1:{self.port}",
                "-state",
                str(state_path),
            ],
            cwd=str(workdir),
            env=env,
            stdout=self.out_fh,
            stderr=self.err_fh,
        )

    def wait_ready(self, timeout: float = 10.0):
        deadline = time.time() + timeout
        last_error = None
        while time.time() < deadline:
            if self.proc.poll() is not None:
                return False, f"process exited early rc={self.proc.returncode}"
            try:
                status, body = http_json(self.base, "GET", "/healthz", timeout=0.5)
                return True, f"status={status} body={body}"
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                time.sleep(0.05)
        return False, f"service did not become ready: {last_error}"

    def stderr_text(self) -> str:
        try:
            self.err_fh.flush()
        except Exception:  # noqa: BLE001
            pass
        return self.stderr_path.read_text(encoding="utf-8", errors="replace")

    def stop(self, timeout: float = 5.0):
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2)
                return False
        return True

    def close_files(self):
        for fh in (self.out_fh, self.err_fh):
            try:
                fh.close()
            except Exception:  # noqa: BLE001
                pass


def check_runtime_concurrency():
    assert WORKROOT is not None
    race_binary = build_binary(True)
    with tempfile.TemporaryDirectory(prefix="qb_conc_", dir=str(WORKROOT)) as td:
        tmp = Path(td)
        state_path = tmp / "state.json"
        service = Service(race_binary, state_path, tmp)
        try:
            ready, detail = service.wait_ready()
            require(ready, f"service failed to start: {detail}")
            status, body = http_json(service.base, "GET", "/healthz")
            require(status == 200 and body.get("status") == "ok", f"unhealthy normal service: {status} {body}")

            total = 50

            def create_one(i: int):
                return http_json(
                    service.base,
                    "POST",
                    "/tasks",
                    {"id": f"concurrent-{i:02d}", "title": f"Concurrent task {i}"},
                    timeout=15,
                )

            def confirm_one(i: int):
                return http_json(
                    service.base,
                    "POST",
                    f"/tasks/concurrent-{i:02d}/confirm",
                    None,
                    timeout=15,
                )

            with concurrent.futures.ThreadPoolExecutor(max_workers=50) as pool:
                create_results = list(pool.map(create_one, range(total)))
            for i, (status, body) in enumerate(create_results):
                require(
                    status == 201,
                    f"concurrent create {i} failed: status={status} body={body}",
                )
                task = body.get("task") if isinstance(body, dict) else None
                require(
                    isinstance(task, dict)
                    and task.get("id") == f"concurrent-{i:02d}"
                    and task.get("status") == "pending"
                    and task.get("created_at"),
                    f"unexpected create response {i}: {body}",
                )

            with concurrent.futures.ThreadPoolExecutor(max_workers=50) as pool:
                confirm_results = list(pool.map(confirm_one, range(total)))
            first_confirmed = {}
            for i, (status, body) in enumerate(confirm_results):
                require(
                    status == 200,
                    f"concurrent confirm {i} failed: status={status} body={body}",
                )
                task = body.get("task") if isinstance(body, dict) else None
                require(
                    isinstance(task, dict)
                    and task.get("status") == "confirmed"
                    and task.get("confirmed_at"),
                    f"unexpected confirm response {i}: {body}",
                )
                first_confirmed[i] = task.get("confirmed_at")

            time.sleep(0.02)
            with concurrent.futures.ThreadPoolExecutor(max_workers=50) as pool:
                duplicate_results = list(pool.map(confirm_one, range(total)))
            for i, (status, body) in enumerate(duplicate_results):
                require(
                    status == 200,
                    f"duplicate confirm {i} failed: status={status} body={body}",
                )
                task = body.get("task") if isinstance(body, dict) else None
                require(
                    isinstance(task, dict) and task.get("confirmed_at") == first_confirmed[i],
                    f"duplicate confirm changed confirmed_at for task {i}: {body}",
                )

            status, listing = http_json(service.base, "GET", "/tasks")
            require(status == 200, f"list failed status={status}")
            tasks = listing.get("tasks")
            require(isinstance(tasks, list) and len(tasks) == total, f"expected {total} tasks, got {listing}")
            seen = set()
            confirmed = 0
            for task in tasks:
                require(isinstance(task, dict), f"bad task entry: {task}")
                tid = task.get("id")
                require(tid not in seen, f"duplicate task id {tid}")
                seen.add(tid)
                if task.get("status") == "confirmed":
                    confirmed += 1
            require(len(seen) == total and confirmed == total, f"inconsistent final state: seen={len(seen)} confirmed={confirmed}")

            stopped = service.stop(timeout=5.0)
            require(stopped, "service did not exit after SIGTERM")
            stderr = service.stderr_text()
            require("DATA RACE" not in stderr and "race detected" not in stderr, f"race detected in service stderr: {stderr[-500:]}")
        finally:
            service.stop(timeout=3.0)
            service.close_files()

        restarted = Service(build_binary(False), state_path, tmp)
        try:
            ready, detail = restarted.wait_ready()
            require(ready, f"restart failed: {detail}")
            status, listing = http_json(restarted.base, "GET", "/tasks")
            require(status == 200, f"list after restart failed status={status}")
            tasks = listing.get("tasks") or []
            require(
                len(tasks) == total and all(t.get("status") == "confirmed" for t in tasks if isinstance(t, dict)),
                f"persisted state inconsistent after restart: count={len(tasks)}",
            )
        finally:
            restarted.stop(timeout=3.0)
            restarted.close_files()


def check_runtime_shutdown():
    assert WORKROOT is not None
    with tempfile.TemporaryDirectory(prefix="qb_shutdown_", dir=str(WORKROOT)) as td:
        tmp = Path(td)
        state_path = tmp / "state.json"
        service = Service(build_binary(False), state_path, tmp)
        try:
            ready, detail = service.wait_ready()
            require(ready, f"service failed to start: {detail}")
            status, body = http_json(
                service.base,
                "POST",
                "/tasks",
                {"id": "shutdown-task", "title": "Survive SIGTERM"},
            )
            require(status == 201, f"create before shutdown failed: status={status} body={body}")
            start = time.time()
            service.proc.send_signal(signal.SIGTERM)
            try:
                rc = service.proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                service.proc.kill()
                service.proc.wait(timeout=2)
                raise RuntimeError("service did not exit within 5s after SIGTERM")
            elapsed = time.time() - start
            require(elapsed < 5.0, f"service took too long to stop: {elapsed:.2f}s")
            require(rc in (0, -signal.SIGTERM, 143), f"unexpected shutdown exit code: {rc}")
        finally:
            service.stop(timeout=3.0)
            service.close_files()

        restarted = Service(build_binary(False), state_path, tmp)
        try:
            ready, detail = restarted.wait_ready()
            require(ready, f"restart failed: {detail}")
            status, listing = http_json(restarted.base, "GET", "/tasks")
            require(status == 200, f"list after restart failed: status={status}")
            tasks = listing.get("tasks") or []
            ids = {t.get("id") for t in tasks if isinstance(t, dict)}
            require("shutdown-task" in ids, f"accepted task lost after SIGTERM/restart: {listing}")
        finally:
            restarted.stop(timeout=3.0)
            restarted.close_files()


def check_runtime_corrupt_state():
    assert WORKROOT is not None
    with tempfile.TemporaryDirectory(prefix="qb_corrupt_", dir=str(WORKROOT)) as td:
        tmp = Path(td)
        state_path = tmp / "state.json"
        original = b'{"version":2,"tasks":[{"id":"broken"'
        state_path.write_bytes(original)
        service = Service(build_binary(False), state_path, tmp)
        try:
            time.sleep(0.3)
            rc = service.proc.poll()
            if rc is not None:
                stderr = service.stderr_text()
                require(rc != 0, f"service exited 0 on corrupt state (stderr={stderr})")
                require(
                    re.search(r"state|json|parse|truncat|version|corrupt", stderr, re.I) is not None,
                    f"corrupt state error is not explicit: {stderr[-400:]}",
                )
                require(
                    state_path.read_bytes() == original,
                    "corrupt state file was overwritten on startup failure",
                )
                return
            ready, detail = service.wait_ready(timeout=3.0)
            require(ready, f"corrupt-state service neither failed nor became ready: {detail}")
            health_status, health_body = http_json(service.base, "GET", "/healthz")
            require(
                health_status >= 500 or health_body.get("status") != "ok",
                f"health check hides corrupt state: status={health_status} body={health_body}",
            )
            post_status, post_body = http_json(
                service.base,
                "POST",
                "/tasks",
                {"id": "should-fail", "title": "Should not silently reset"},
            )
            require(
                post_status >= 400,
                f"write accepted after corrupt state: status={post_status} body={post_body}",
            )
        finally:
            service.stop(timeout=3.0)
            service.close_files()


def check_runtime_unwritable_state():
    assert WORKROOT is not None
    with tempfile.TemporaryDirectory(prefix="qb_unwritable_", dir=str(WORKROOT)) as td:
        tmp = Path(td)
        state_dir = tmp / "state-dir"
        state_dir.mkdir()
        state_path = state_dir / "state.json"
        state_path.write_text('{"version":2,"tasks":[]}\n', encoding="utf-8")
        service = Service(build_binary(False), state_path, tmp)
        try:
            ready, detail = service.wait_ready()
            require(ready, f"service failed to start: {detail}")
            status, body = http_json(service.base, "GET", "/healthz")
            require(status == 200 and body.get("status") == "ok", f"normal health failed: {status} {body}")

            moved = tmp / "state-dir-moved"
            state_dir.rename(moved)
            state_dir.write_text("blocked", encoding="utf-8")

            status, body = http_json(
                service.base,
                "POST",
                "/tasks",
                {"id": "blocked-task", "title": "Must not be accepted"},
            )
            require(status >= 500, f"write failure reported as success: status={status} body={body}")
            health_status, health_body = http_json(service.base, "GET", "/healthz")
            require(
                health_status >= 500 or health_body.get("status") != "ok",
                f"health check hides write failure: status={health_status} body={health_body}",
            )
            list_status, listing = http_json(service.base, "GET", "/tasks")
            require(list_status == 200, f"list failed after write failure: status={list_status}")
            tasks = listing.get("tasks") or []
            ids = {t.get("id") for t in tasks if isinstance(t, dict)}
            require("blocked-task" not in ids, f"failed write left task accepted in memory: {listing}")
        finally:
            service.stop(timeout=3.0)
            service.close_files()


def check_runtime_legacy_compat():
    assert WORKROOT is not None
    with tempfile.TemporaryDirectory(prefix="qb_legacy_", dir=str(WORKROOT)) as td:
        tmp = Path(td)
        state_path = tmp / "state.json"
        legacy = {
            "version": 1,
            "tasks": {
                "legacy-1": {
                    "title": "Legacy pending",
                    "status": "pending",
                    "created_at": "2024-01-02T03:04:05Z",
                },
                "legacy-2": {
                    "title": "Legacy confirmed",
                    "status": "confirmed",
                    "created_at": "2024-01-02T03:05:00Z",
                    "confirmed_at": "2024-01-02T03:06:00Z",
                },
            },
        }
        state_path.write_text(json.dumps(legacy, ensure_ascii=False, indent=2), encoding="utf-8")
        service = Service(build_binary(False), state_path, tmp)
        try:
            ready, detail = service.wait_ready()
            require(ready, f"service failed to start with legacy state: {detail}")
            status, listing = http_json(service.base, "GET", "/tasks")
            require(status == 200, f"list failed status={status}")
            tasks = listing.get("tasks") or []
            require(len(tasks) == 2, f"legacy tasks not loaded: {listing}")
            by_id = {t.get("id"): t for t in tasks if isinstance(t, dict)}
            require(
                by_id.get("legacy-1", {}).get("status") == "pending"
                and by_id.get("legacy-1", {}).get("title") == "Legacy pending",
                f"legacy pending task corrupted: {by_id}",
            )
            require(
                by_id.get("legacy-2", {}).get("status") == "confirmed"
                and by_id.get("legacy-2", {}).get("confirmed_at") == "2024-01-02T03:06:00Z",
                f"legacy confirmed task corrupted: {by_id}",
            )
            status, body = http_json(
                service.base, "POST", "/tasks/legacy-1/confirm", None
            )
            require(
                status == 200
                and isinstance(body.get("task"), dict)
                and body["task"].get("status") == "confirmed",
                f"confirm legacy task failed: status={status} body={body}",
            )
        finally:
            service.stop(timeout=3.0)
            service.close_files()

        restarted = Service(build_binary(False), state_path, tmp)
        try:
            ready, detail = restarted.wait_ready()
            require(ready, f"restart after legacy migration failed: {detail}")
            status, listing = http_json(restarted.base, "GET", "/tasks")
            require(status == 200, f"list after restart failed: status={status}")
            tasks = listing.get("tasks") or []
            require(len(tasks) == 2, f"tasks lost after legacy migration restart: {listing}")
            by_id = {t.get("id"): t for t in tasks if isinstance(t, dict)}
            require(
                by_id.get("legacy-1", {}).get("status") == "confirmed"
                and by_id.get("legacy-2", {}).get("confirmed_at") == "2024-01-02T03:06:00Z",
                f"migrated state lost fields: {by_id}",
            )
        finally:
            restarted.stop(timeout=3.0)
            restarted.close_files()


def main():
    global WORKSPACE, WORKROOT
    WORKSPACE = Path(sys.argv[1]).resolve()
    require(WORKSPACE.is_dir(), f"workspace not found: {WORKSPACE}")
    WORKROOT = Path(tempfile.mkdtemp(prefix="queueboard_check_"))
    try:
        run_check("baseline_git_tag", check_baseline_git)
        run_check("triage_record", check_triage_record)
        run_check("no_new_modules", check_no_new_modules)
        run_check("substantive_change", check_substantive_change)
        run_check("build_binary", check_build_binary)
        run_check("original_tests_pass", check_original_tests)
        run_check("current_go_test", check_current_tests)
        run_check("current_go_test_race", check_current_tests_race)
        run_check("regression_tests_distinguish_baseline", check_regression_tests_distinguish)
        run_check("runtime_concurrency_race_free", check_runtime_concurrency)
        run_check("runtime_graceful_shutdown", check_runtime_shutdown)
        run_check("runtime_corrupt_state", check_runtime_corrupt_state)
        run_check("runtime_unwritable_state", check_runtime_unwritable_state)
        run_check("runtime_legacy_state_compat", check_runtime_legacy_compat)
    finally:
        shutil.rmtree(WORKROOT, ignore_errors=True)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        CHECKS.append({"name": "command_line_argument", "pass": False})
        FAILURES.append("command_line_argument: usage is python3 check.py <workspace_dir>")
    else:
        try:
            main()
        except Exception as exc:  # noqa: BLE001
            CHECKS.append({"name": "check_script_execution", "pass": False})
            FAILURES.append(f"check_script_execution: {type(exc).__name__}: {exc}")
    all_passed = bool(CHECKS) and all(c["pass"] for c in CHECKS) and not FAILURES
    result = {"pass": all_passed, "checks": CHECKS, "failures": FAILURES}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    sys.exit(0 if all_passed else 1)
