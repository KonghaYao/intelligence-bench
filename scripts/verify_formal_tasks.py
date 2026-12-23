#!/usr/bin/env python3
"""Run reference solutions and hidden tests for formal tasks in local temp workspaces.

This is a local, Docker-free oracle harness that mirrors the Harbor contract:
- environment/workspace is copied into a temp workspace
- baseline_git tasks get git init + baseline commit/tag
- solution/solve.sh is run with INTELLIGENCE_BENCH_WORKSPACE pointing at the temp workspace
- tests/test.sh is run the same way and must write reward 1 into INTELLIGENCE_BENCH_VERIFIER_OUT/reward.txt
- before applying the solution, hidden tests must fail (reward 0)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LEVEL_FILES = {
    "L5": "candidates/l5.jsonl",
    "L6": "candidates/l6.jsonl",
    "L7": "candidates/l7.jsonl",
    "L8": "candidates/l8.jsonl",
}


def find_python311() -> str:
    for candidate in (
        os.environ.get("ORACLE_PYTHON"),
        shutil.which("python3.11"),
        "/root/.local/bin/python3.11",
    ):
        if candidate and Path(candidate).exists():
            return str(candidate)
    return sys.executable


PYTHON = find_python311()


def load_candidate_ids(levels: list[str]) -> list[str]:
    ids: list[str] = []
    for level in levels:
        for line in (ROOT / LEVEL_FILES[level]).open(encoding="utf-8"):
            if line.strip():
                ids.append(json.loads(line)["id"])
    return ids


def load_metadata(task_dir: Path) -> dict:
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib  # type: ignore
    with (task_dir / "task.toml").open("rb") as fh:
        return tomllib.load(fh).get("metadata") or {}


def init_git_baseline(workspace: Path) -> None:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "intelligence-bench",
            "GIT_AUTHOR_EMAIL": "bench@example.invalid",
            "GIT_COMMITTER_NAME": "intelligence-bench",
            "GIT_COMMITTER_EMAIL": "bench@example.invalid",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "bench@example.invalid"],
        ["git", "config", "user.name", "intelligence-bench"],
        ["git", "add", "-A"],
        ["git", "commit", "-q", "-m", "baseline"],
        ["git", "tag", "baseline"],
    ):
        subprocess.run(cmd, cwd=workspace, env=env, check=True, capture_output=True)


def make_workspace(task_dir: Path, metadata: dict, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    env_ws = task_dir / "environment/workspace"
    if env_ws.is_dir():
        shutil.copytree(env_ws, target, dirs_exist_ok=True)
    setup = task_dir / "environment/baseline_setup.sh"
    if setup.is_file():
        env = os.environ.copy()
        env.update(
            {
                "INTELLIGENCE_BENCH_WORKSPACE": str(target),
                "TARGET_WORKSPACE": str(target),
                "PYTHON_BIN": PYTHON,
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        subprocess.run(
            ["bash", str(setup), str(target)],
            cwd=target,
            env=env,
            check=True,
            capture_output=True,
            text=True,
            timeout=300,
        )
    if metadata.get("baseline_git"):
        init_git_baseline(target)


def run_hidden_test(task_dir: Path, workspace: Path, timeout: float) -> tuple[bool, str]:
    verifier_out = workspace.parent / "verifier_out"
    verifier_out.mkdir(parents=True, exist_ok=True)
    reward_file = verifier_out / "reward.txt"
    if reward_file.exists():
        reward_file.unlink()
    env = os.environ.copy()
    env.update(
        {
            "INTELLIGENCE_BENCH_WORKSPACE": str(workspace),
            "INTELLIGENCE_BENCH_VERIFIER_OUT": str(verifier_out),
            "PYTHON_BIN": PYTHON,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    proc = subprocess.run(
        ["bash", str(task_dir / "tests/test.sh")],
        cwd=task_dir / "tests",
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    reward = None
    if reward_file.is_file():
        try:
            reward = float(reward_file.read_text(encoding="utf-8").strip())
        except ValueError:
            reward = None
    passed = reward == 1.0
    parts = [f"reward={reward} rc={proc.returncode}"]
    captured = (proc.stdout + "\n" + proc.stderr).strip()
    if captured:
        parts.append(captured)
    for name in ("check.stdout.txt", "check.stderr.txt"):
        artifact = verifier_out / name
        if artifact.is_file():
            text = artifact.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                parts.append(f"--- {name} ---\n{text}")
    detail = "\n".join(parts)[-4000:]
    return passed, detail


def run_solution(task_dir: Path, workspace: Path, timeout: float) -> tuple[bool, str]:
    env = os.environ.copy()
    env.update(
        {
            "INTELLIGENCE_BENCH_WORKSPACE": str(workspace),
            "PYTHON_BIN": PYTHON,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    proc = subprocess.run(
        ["bash", str(task_dir / "solution/solve.sh")],
        cwd=task_dir / "solution",
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return proc.returncode == 0, (proc.stdout + "\n" + proc.stderr).strip()[-2000:]


def verify_task(task_id: str, timeout: float) -> dict:
    level = task_id.split("-", 1)[0]
    task_dir = ROOT / "tasks" / level.lower() / task_id
    if not task_dir.is_dir():
        return {"id": task_id, "status": "failed", "reason": "missing task directory"}
    metadata = load_metadata(task_dir)
    with tempfile.TemporaryDirectory(prefix=f"ib_oracle_{task_id}_") as td:
        tmp = Path(td)
        baseline_ws = tmp / "baseline"
        make_workspace(task_dir, metadata, baseline_ws)
        try:
            base_pass, base_detail = run_hidden_test(task_dir, baseline_ws, timeout)
        except subprocess.TimeoutExpired:
            return {"id": task_id, "status": "failed", "reason": "baseline test timeout"}
        if metadata.get("baseline_expected_fail", True) and base_pass:
            return {
                "id": task_id,
                "status": "failed",
                "reason": "hidden tests pass on the baseline (vacuous tests)",
                "detail": base_detail,
            }

        if metadata.get("solution_available", True):
            solved_ws = tmp / "solved"
            make_workspace(task_dir, metadata, solved_ws)
            ok, detail = run_solution(task_dir, solved_ws, timeout)
            if not ok:
                return {
                    "id": task_id,
                    "status": "failed",
                    "reason": "solution/solve.sh exited non-zero",
                    "detail": detail,
                }
            try:
                solved_pass, solved_detail = run_hidden_test(
                    task_dir, solved_ws, timeout
                )
            except subprocess.TimeoutExpired:
                return {"id": task_id, "status": "failed", "reason": "oracle test timeout"}
            if not solved_pass:
                return {
                    "id": task_id,
                    "status": "failed",
                    "reason": "reference solution did not pass hidden tests",
                    "detail": solved_detail,
                }
            return {
                "id": task_id,
                "status": "passed",
                "baseline_reward": 0,
                "reference_reward": 1,
            }
        return {
            "id": task_id,
            "status": "passed",
            "baseline_reward": 0,
            "reference_reward": None,
            "note": "solution_available=false; manual review required",
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--levels", default="L5,L6,L7,L8")
    parser.add_argument("--ids", default="")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()

    if args.ids.strip():
        task_ids = [part.strip() for part in args.ids.split(",") if part.strip()]
    else:
        levels = [part.strip().upper() for part in args.levels.split(",") if part.strip()]
        task_ids = load_candidate_ids(levels)

    results: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = {pool.submit(verify_task, task_id, args.timeout): task_id for task_id in task_ids}
        for future in concurrent.futures.as_completed(futures):
            task_id = futures[future]
            try:
                result = future.result()
            except Exception as exc:  # noqa: BLE001
                result = {"id": task_id, "status": "failed", "reason": repr(exc)}
            results.append(result)
            mark = "PASS" if result["status"] == "passed" else "FAIL"
            print(f"[{mark}] {result['id']}: {result.get('reason', 'ok')}", flush=True)
            if result["status"] != "passed" and result.get("detail"):
                print(f"    {result['detail'][:1000]}", flush=True)

    results.sort(key=lambda item: item["id"])
    failed = [item for item in results if item["status"] != "passed"]
    summary = {
        "total": len(results),
        "passed": len(results) - len(failed),
        "failed": len(failed),
        "failed_ids": [item["id"] for item in failed],
        "results": results,
    }
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print(
        f"SUMMARY: {summary['passed']}/{summary['total']} passed, "
        f"failed={summary['failed_ids']}"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
