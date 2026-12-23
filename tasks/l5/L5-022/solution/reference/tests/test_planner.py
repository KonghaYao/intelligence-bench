import copy
import json
import subprocess
import sys
from pathlib import Path

from ci_dispatcher import plan


def _runner(rid, **overrides):
    base = {
        "id": rid,
        "os": "linux",
        "arch": "x86_64",
        "labels": ["ci"],
        "cpu_slots": 8,
        "mem_mb": 4096,
        "gpu_count": 0,
        "max_slots": 4,
        "shift_minutes": 200,
        "cost_cents_per_min": 2,
        "available_at_minute": 0,
        "online": True,
    }
    base.update(overrides)
    return base


def _job(jid, **overrides):
    base = {
        "id": jid,
        "tests": 4,
        "required_labels": ["ci"],
        "os": "linux",
        "arch": "x86_64",
        "gpu_required": False,
        "cpu_slots": 2,
        "mem_mb": 1000,
        "work_minutes": 8,
        "max_shards": 2,
        "depends_on": [],
    }
    base.update(overrides)
    return base


def test_plan_constraints_determinism_and_immutability():
    runners = [
        _runner("r-fast", cost_cents_per_min=2, available_at_minute=0),
        _runner(
            "r-cheap",
            cost_cents_per_min=1,
            available_at_minute=5,
            cpu_slots=4,
            mem_mb=2048,
            labels=["ci", "small"],
        ),
    ]
    jobs = [
        _job("job-a", tests=5, work_minutes=10, max_shards=2),
        _job(
            "job-b",
            tests=4,
            work_minutes=8,
            max_shards=2,
            required_labels=[],
            os=None,
            arch=None,
            depends_on=["job-a"],
        ),
    ]

    runners_snapshot = copy.deepcopy(runners)
    jobs_snapshot = copy.deepcopy(jobs)

    result1 = plan(runners, jobs)
    result2 = plan(runners, jobs)

    assert result1 == result2
    assert runners == runners_snapshot
    assert jobs == jobs_snapshot

    assignments = result1["assignments"]
    assert assignments

    job_map = {job["id"]: job for job in jobs}
    runner_map = {runner["id"]: runner for runner in runners}

    by_job = {}
    by_runner = {}
    for item in assignments:
        by_job.setdefault(item["job_id"], []).append(item)
        by_runner.setdefault(item["runner_id"], []).append(item)

        runner = runner_map[item["runner_id"]]
        job = job_map[item["job_id"]]
        assert runner["online"]
        assert set(job["required_labels"]).issubset(set(runner["labels"]))
        if job["os"]:
            assert runner["os"] == job["os"]
        if job["arch"]:
            assert runner["arch"] == job["arch"]
        if job["gpu_required"]:
            assert runner["gpu_count"] >= 1
        assert job["cpu_slots"] <= runner["cpu_slots"]
        assert job["mem_mb"] <= runner["mem_mb"]

    for job_id, items in by_job.items():
        job = job_map[job_id]
        shard_count = items[0]["shard_count"]
        assert 1 <= shard_count <= min(job["max_shards"], job["tests"])
        assert all(item["shard_count"] == shard_count for item in items)
        assert [item["shard_index"] for item in items] == list(range(shard_count))
        counts = [item["tests"] for item in items]
        assert sum(counts) == job["tests"]
        assert max(counts) - min(counts) <= 1

    for runner_id, items in by_runner.items():
        runner = runner_map[runner_id]
        items.sort(key=lambda item: item["start_minute"])
        assert len(items) <= runner["max_slots"]
        assert items[0]["start_minute"] == runner["available_at_minute"]
        cursor = items[0]["start_minute"]
        for item in items:
            assert item["start_minute"] == cursor
            assert item["end_minute"] > item["start_minute"]
            cursor = item["end_minute"]
        assert cursor <= runner["available_at_minute"] + runner["shift_minutes"]

    a_items = by_job["job-a"]
    b_items = by_job["job-b"]
    assert max(item["end_minute"] for item in a_items) <= min(
        item["start_minute"] for item in b_items
    )


def test_cycle_and_resource_mismatch_reasons():
    runners = [_runner("r1", cpu_slots=4, mem_mb=1024)]
    jobs = [
        _job("A", depends_on=["B"], max_shards=1),
        _job("B", depends_on=["A"], max_shards=1),
        _job("D", required_labels=[], depends_on=[], max_shards=1),
        _job("C", depends_on=["A"], max_shards=1),
        _job("E", cpu_slots=999, max_shards=1),
    ]

    result = plan(runners, jobs)
    assert any(item["job_id"] == "D" for item in result["assignments"])
    assert result["unassigned"] == [
        {"job_id": "A", "reason": "dependency_cycle"},
        {"job_id": "B", "reason": "dependency_cycle"},
        {"job_id": "C", "reason": "dependency_cycle"},
        {"job_id": "E", "reason": "no_feasible_runner"},
    ]


def test_dependency_failed_reason():
    runners = [_runner("r1", cpu_slots=2)]
    jobs = [
        _job("bad", cpu_slots=8, max_shards=1),
        _job("blocked", cpu_slots=1, depends_on=["bad"], max_shards=1),
    ]
    result = plan(runners, jobs)
    assert result["unassigned"] == [
        {"job_id": "bad", "reason": "no_feasible_runner"},
        {"job_id": "blocked", "reason": "dependency_failed"},
    ]


def test_cli_rejects_broken_json_with_exit_code_two():
    project_root = Path(__file__).resolve().parents[1]
    with __import__("tempfile").TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        bad_runners = tmp_path / "runners.json"
        jobs_file = tmp_path / "jobs.json"
        bad_runners.write_text("{broken", encoding="utf-8")
        jobs_file.write_text("[]", encoding="utf-8")

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "ci_dispatcher.cli",
                "plan",
                "--runners",
                str(bad_runners),
                "--jobs",
                str(jobs_file),
            ],
            cwd=project_root,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2
