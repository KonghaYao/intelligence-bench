import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile


def contains_exact(obj, target):
    if isinstance(obj, str):
        return obj == target
    if isinstance(obj, dict):
        if target in obj:
            return True
        return any(contains_exact(v, target) for v in obj.values())
    if isinstance(obj, list):
        return any(contains_exact(v, target) for v in obj)
    return obj == target


def conflict_keys_in_order(conflicts):
    if isinstance(conflicts, list):
        keys = []
        for item in conflicts:
            if isinstance(item, dict) and isinstance(item.get("key"), str):
                keys.append(item["key"])
            elif isinstance(item, str):
                keys.append(item)
            else:
                return None
        return keys
    if isinstance(conflicts, dict):
        if isinstance(conflicts.get("key"), str) and "candidates" in conflicts:
            return [conflicts["key"]]
        if all(isinstance(k, str) for k in conflicts.keys()):
            return list(conflicts.keys())
    return None


def find_conflict_entry(conflicts, key):
    if isinstance(conflicts, list):
        for item in conflicts:
            if isinstance(item, dict) and item.get("key") == key:
                return item
            if item == key:
                return item
        return None
    if isinstance(conflicts, dict):
        if key in conflicts:
            return conflicts[key]
        if conflicts.get("key") == key:
            return conflicts
        for value in conflicts.values():
            if isinstance(value, dict) and value.get("key") == key:
                return value
    return None


def has_resolution_record(report, key):
    standard = {
        "job_id",
        "status",
        "committed",
        "shards",
        "conflicts",
        "review_tasks",
        "metrics",
    }

    def walk(obj, top_level=False):
        if isinstance(obj, dict):
            for field, value in obj.items():
                low = str(field).lower()
                if (
                    "resolv" in low
                    or "auto_resolved" in low
                    or "auto-resolution" in low
                    or "autoresolve" in low
                ) and contains_exact(value, key):
                    return True
                if top_level and field not in standard and contains_exact(value, key):
                    return True
                if walk(value, False):
                    return True
        elif isinstance(obj, list):
            for item in obj:
                if walk(item, False):
                    return True
        return False

    return walk(report, True)


def main():
    if len(sys.argv) != 2:
        result = {
            "pass": False,
            "checks": [],
            "failures": ["用法错误：python3 check.py <workspace_dir>"],
        }
        print(json.dumps(result, ensure_ascii=False))
        return 1

    workspace = os.path.abspath(sys.argv[1])
    checks = []
    failures = []

    def record_check(name, func):
        try:
            func()
            checks.append({"name": name, "pass": True})
        except Exception as exc:
            checks.append({"name": name, "pass": False})
            message = str(exc).replace("\n", " ")
            failures.append(f"{name}: {message[:1000]}")

    def assert_true(condition, message):
        if not condition:
            raise AssertionError(message)

    with tempfile.TemporaryDirectory(prefix="migrate_orchestrator_check_") as tmp_root:
        def case_dir(name):
            path = os.path.join(tmp_root, name)
            os.makedirs(path, exist_ok=True)
            return path

        def subprocess_env(pythonpath, tempdir):
            env = os.environ.copy()
            env["PYTHONPATH"] = pythonpath
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["TMPDIR"] = tempdir
            return env

        def invoke(
            directory,
            plan_obj=None,
            sim_obj=None,
            plan_text=None,
            sim_text=None,
            out_name="report.json",
        ):
            os.makedirs(directory, exist_ok=True)
            plan_path = os.path.join(directory, "plan.json")
            sim_path = os.path.join(directory, "simulation.json")
            out_path = os.path.join(directory, out_name)

            with open(plan_path, "w", encoding="utf-8") as fh:
                if plan_text is not None:
                    fh.write(plan_text)
                else:
                    json.dump(plan_obj, fh, ensure_ascii=False)
            with open(sim_path, "w", encoding="utf-8") as fh:
                if sim_text is not None:
                    fh.write(sim_text)
                else:
                    if sim_obj is None:
                        sim_obj = {"faults": []}
                    json.dump(sim_obj, fh, ensure_ascii=False)

            cmd = [
                sys.executable,
                "-m",
                "migrate_orchestrator",
                "run",
                "--plan",
                plan_path,
                "--sim",
                sim_path,
                "--out",
                out_path,
            ]
            completed = subprocess.run(
                cmd,
                cwd=workspace,
                env=subprocess_env(workspace, directory),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=25,
            )
            return completed, out_path

        def load_report(path):
            with open(path, "rb") as _fh:
                raw = _fh.read()
            duplicates = []

            def hook(pairs):
                obj = {}
                for key, value in pairs:
                    if key in obj:
                        duplicates.append(key)
                    obj[key] = value
                return obj

            obj = json.loads(raw.decode("utf-8"), object_pairs_hook=hook)
            return obj, raw, duplicates

        def assert_command_success(completed):
            if completed.returncode != 0:
                detail = (completed.stderr or completed.stdout or "").strip()
                raise AssertionError(
                    f"CLI 退出码 {completed.returncode}，stderr/stdout={detail[:600]}"
                )

        def validate_report_shape(report, duplicates, plan):
            assert_true(isinstance(report, dict), "报告顶层必须为 JSON object")
            assert_true(not duplicates, f"报告存在重复 JSON object key: {duplicates}")
            assert_true(report.get("job_id") == plan["job_id"], "job_id 不匹配")
            assert_true(
                report.get("status") in {"completed", "partial", "failed"},
                f"非法 status: {report.get('status')}",
            )

            required = [
                "job_id",
                "status",
                "committed",
                "shards",
                "conflicts",
                "review_tasks",
                "metrics",
            ]
            for field in required:
                assert_true(field in report, f"报告缺少字段 {field}")

            committed = report["committed"]
            assert_true(isinstance(committed, dict), "committed 必须为 object")
            committed_keys = list(committed.keys())
            assert_true(
                committed_keys == sorted(committed_keys),
                f"committed 未按 key 排序: {committed_keys}",
            )
            for key, value in committed.items():
                assert_true(isinstance(value, dict), f"committed[{key}] 必须为 object")
                for field in ("value", "version", "source"):
                    assert_true(
                        field in value and value[field] is not None,
                        f"committed[{key}] 缺少 {field}",
                    )

            shards = report["shards"]
            assert_true(isinstance(shards, list), "shards 必须为列表")
            plan_shards_sorted = sorted(plan.get("shards", []), key=lambda s: s["shard_id"])
            assert_true(
                len(shards) == len(plan_shards_sorted),
                "shards 报告数量与 plan 不一致",
            )
            reported_ids = []
            total_attempts = 0
            for index, shard in enumerate(shards):
                assert_true(isinstance(shard, dict), "shards 项必须为 object")
                for field in ("shard_id", "status", "attempts", "history"):
                    assert_true(field in shard, f"shard 项缺少 {field}")
                shard_id = shard["shard_id"]
                reported_ids.append(shard_id)
                assert_true(
                    shard["status"] in {"committed", "dead_lettered", "conflicted"},
                    f"{shard_id} 非法状态 {shard['status']}",
                )
                attempts = shard["attempts"]
                assert_true(type(attempts) is int and attempts >= 1, f"{shard_id} attempts 非法")
                total_attempts += attempts
                history = shard["history"]
                assert_true(isinstance(history, list), f"{shard_id}.history 必须为列表")
                assert_true(
                    len(history) == attempts,
                    f"{shard_id} history 长度 {len(history)} 与 attempts={attempts} 不一致",
                )
                for attempt_index, item in enumerate(history, start=1):
                    assert_true(isinstance(item, dict), f"{shard_id} history 项必须为 object")
                    for field in ("attempt", "worker", "outcome"):
                        assert_true(field in item, f"{shard_id} history 缺少 {field}")
                    assert_true(
                        item["attempt"] == attempt_index,
                        f"{shard_id} history attempt 非连续: {item['attempt']} != {attempt_index}",
                    )
                    assert_true(
                        isinstance(item["worker"], str) and item["worker"],
                        f"{shard_id} history worker 非法",
                    )
                    assert_true(item["outcome"] is not None, f"{shard_id} outcome 为空")
                workers = plan.get("workers", [])
                if workers:
                    expected_initial = workers[index % len(workers)]
                    first_worker = history[0]["worker"]
                    assert_true(
                        first_worker == expected_initial,
                        f"{shard_id} 初始 worker={first_worker}，应为 {expected_initial}",
                    )

            expected_shard_ids = sorted(s["shard_id"] for s in plan.get("shards", []))
            assert_true(
                reported_ids == expected_shard_ids,
                f"shards 输出未按 shard_id 排序或集合不符: {reported_ids} != {expected_shard_ids}",
            )

            assert_true("conflicts" in report, "缺少 conflicts")
            assert_true("review_tasks" in report, "缺少 review_tasks")

            metrics = report["metrics"]
            assert_true(isinstance(metrics, dict), "metrics 必须为 object")
            required_metrics = [
                "dispatches",
                "retries",
                "reassignments",
                "commits",
                "stale_results_ignored",
            ]
            for field in required_metrics:
                assert_true(field in metrics, f"metrics 缺少 {field}")
                assert_true(
                    type(metrics[field]) is int and metrics[field] >= 0,
                    f"metrics.{field} 必须为非负整数",
                )
            assert_true(
                metrics["dispatches"] == total_attempts,
                f"metrics.dispatches={metrics['dispatches']} 与总 attempts={total_attempts} 不一致",
            )

        def run_ok(name, plan, sim=None, out_name="report.json", validate=True):
            directory = case_dir(name)
            completed, out_path = invoke(directory, plan, sim, out_name=out_name)
            assert_command_success(completed)
            assert_true(os.path.exists(out_path), f"成功运行但未生成 {out_path}")
            report, raw, duplicates = load_report(out_path)
            if validate:
                validate_report_shape(report, duplicates, plan)
            return report, raw, completed, out_path, directory

        def assert_invalid(directory, plan_obj=None, sim_obj=None, plan_text=None, sim_text=None):
            completed, out_path = invoke(
                directory,
                plan_obj=plan_obj,
                sim_obj=sim_obj,
                plan_text=plan_text,
                sim_text=sim_text,
            )
            assert_true(
                completed.returncode == 2,
                f"非法输入退出码应为 2，实际 {completed.returncode}，"
                f"stderr={(completed.stderr or '')[:400]}",
            )
            assert_true(not os.path.exists(out_path), "非法输入不得生成输出报告")

        def simple_plan(job_id, max_attempts, workers, shards):
            return {
                "job_id": job_id,
                "max_attempts": max_attempts,
                "workers": workers,
                "shards": shards,
            }

        def rec(key, value, version):
            return {"key": key, "value": value, "version": version}

        def check_basic_retry_and_determinism():
            plan = simple_plan(
                "job-basic",
                3,
                ["w1", "w2"],
                [
                    {"shard_id": "s1", "records": [rec("a", "A", 1)]},
                    {"shard_id": "s2", "records": [rec("b", "B", 1)]},
                ],
            )
            sim = {
                "faults": [
                    {
                        "shard_id": "s1",
                        "attempt": 1,
                        "worker": "w1",
                        "kind": "transient",
                    }
                ]
            }
            report, raw1, _, _, directory = run_ok(
                "basic_retry", plan, sim, out_name="report1.json"
            )
            assert_true(report["status"] == "completed", "status 应为 completed")
            committed = report["committed"]
            assert_true(set(committed.keys()) == {"a", "b"}, "committed 应含全部分片 key")
            assert_true(committed["a"]["value"] == "A" and committed["a"]["version"] == 1, "a 值错误")
            assert_true(committed["b"]["value"] == "B" and committed["b"]["version"] == 1, "b 值错误")

            shards = {s["shard_id"]: s for s in report["shards"]}
            s1 = shards["s1"]
            assert_true(s1["attempts"] == 2, "s1 attempts 应为 2")
            workers = [h["worker"] for h in s1["history"]]
            assert_true(workers == ["w1", "w2"], f"s1 重派 worker 错误: {workers}")
            assert_true(shards["s2"]["attempts"] == 1, "s2 attempts 应为 1")
            assert_true(report["metrics"]["retries"] == 1, "metrics.retries 应为 1")
            assert_true(report["metrics"]["reassignments"] == 1, "metrics.reassignments 应为 1")
            assert_true(report["metrics"]["dispatches"] == 3, "metrics.dispatches 应为 3")
            assert_true(
                isinstance(report["conflicts"], list) and len(report["conflicts"]) == 0,
                "无冲突时 conflicts 应为空",
            )

            completed2, out2 = invoke(directory, plan, sim, out_name="report2.json")
            assert_command_success(completed2)
            assert_true(os.path.exists(out2), "重复运行未生成第二份报告")
            with open(out2, "rb") as _fh2:
                raw2 = _fh2.read()
            assert_true(raw1 == raw2, "重复运行输出未做到字节级一致")

        def check_permanent_dead_letter_partial():
            plan = simple_plan(
                "job-permanent",
                3,
                ["w1", "w2"],
                [
                    {"shard_id": "s1", "records": [rec("a", "A", 1)]},
                    {"shard_id": "s2", "records": [rec("b", "B", 1)]},
                ],
            )
            sim = {
                "faults": [
                    {
                        "shard_id": "s1",
                        "attempt": 1,
                        "worker": "w1",
                        "kind": "permanent",
                    }
                ]
            }
            report, _, _, _, _ = run_ok("permanent", plan, sim)
            shards = {s["shard_id"]: s for s in report["shards"]}
            s1 = shards["s1"]
            assert_true(s1["attempts"] == 1, "permanent 后 attempts 应为 1")
            assert_true(len(s1["history"]) == 1, "permanent 不得继续派发")
            assert_true(s1["status"] == "dead_lettered", "s1 应为 dead_lettered")
            assert_true("a" not in report["committed"], "s1 记录不得提交")
            assert_true(report["committed"].get("b", {}).get("value") == "B", "s2 应成功提交")
            assert_true(report["status"] == "partial", "存在死信且有提交时 status 应为 partial")
            assert_true(report["metrics"]["retries"] == 0, "permanent 不应重试")

        def check_ack_lost_idempotent():
            plan = simple_plan(
                "job-ack",
                3,
                ["w1", "w2"],
                [{"shard_id": "s1", "records": [rec("a", "A", 1)]}],
            )
            sim = {
                "faults": [
                    {
                        "shard_id": "s1",
                        "attempt": 1,
                        "worker": "w1",
                        "kind": "ack_lost",
                    }
                ]
            }
            report, _, _, _, _ = run_ok("ack_lost", plan, sim)
            assert_true(report["status"] == "completed", "ack_lost 重试成功后应为 completed")
            assert_true(report["metrics"]["dispatches"] == 2, "metrics.dispatches 应为 2")
            assert_true(report["metrics"]["commits"] == 1, "ack_lost 后只能形成一次逻辑提交")
            assert_true(set(report["committed"].keys()) == {"a"}, "committed key 集合错误")
            shards = {s["shard_id"]: s for s in report["shards"]}
            assert_true(shards["s1"]["attempts"] == 2, "s1 attempts 应为 2")

        def check_timeout_exhaustion_and_stale():
            plan = simple_plan(
                "job-timeout",
                3,
                ["w1", "w2", "w3"],
                [{"shard_id": "s1", "records": [rec("a", "A", 1)]}],
            )
            sim = {
                "faults": [
                    {
                        "shard_id": "s1",
                        "attempt": 1,
                        "worker": "w1",
                        "kind": "timeout",
                    },
                    {
                        "shard_id": "s1",
                        "attempt": 2,
                        "worker": "w2",
                        "kind": "timeout",
                    },
                    {
                        "shard_id": "s1",
                        "attempt": 3,
                        "worker": "w1",
                        "kind": "timeout",
                    },
                ]
            }
            report, _, _, _, _ = run_ok("timeout_exhaust", plan, sim)
            shards = {s["shard_id"]: s for s in report["shards"]}
            s1 = shards["s1"]
            assert_true(s1["attempts"] == 3, "达到 max_attempts 后 attempts 应为 3")
            assert_true(len(s1["history"]) == 3, "应记录全部重派历史")
            workers = [h["worker"] for h in s1["history"]]
            assert_true(workers == ["w1", "w2", "w1"], f"timeout 重派顺序错误: {workers}")
            assert_true(s1["status"] == "dead_lettered", "耗尽尝试后应为 dead_lettered")
            assert_true("a" not in report["committed"], "timeout 分片不得提交")
            assert_true(report["status"] == "failed", "无提交且全部死信时 status 应为 failed")
            assert_true(report["metrics"]["dispatches"] == 3, "dispatches 应为 3")
            assert_true(report["metrics"]["retries"] == 2, "retries 应为 2")
            assert_true(report["metrics"]["reassignments"] == 2, "reassignments 应为 2")
            assert_true(report["metrics"]["commits"] == 0, "commits 应为 0")
            assert_true(
                report["metrics"]["stale_results_ignored"] >= 1,
                "timeout 租约过期的迟到结果应被忽略并计数",
            )

        def check_same_version_conflict():
            plan = simple_plan(
                "job-conflict",
                2,
                ["w1", "w2"],
                [
                    {
                        "shard_id": "s1",
                        "records": [
                            rec("k1", "c", 1),
                            rec("k0", "a", 1),
                            rec("u1", "U1", 1),
                        ],
                    },
                    {
                        "shard_id": "s2",
                        "records": [
                            rec("k0", "b", 1),
                            rec("k1", "d", 1),
                            rec("u2", "U2", 1),
                        ],
                    },
                ],
            )
            report, _, _, _, _ = run_ok("conflict", plan, {"faults": []})
            assert_true(report["status"] == "partial", "存在未解决冲突时 status 应为 partial")
            assert_true(
                set(report["committed"].keys()) == {"u1", "u2"},
                "冲突 key 不得进入 committed，两个唯一 key 应提交",
            )
            assert_true("k0" not in report["committed"], "k0 不应出现在 committed")
            assert_true("k1" not in report["committed"], "k1 不应出现在 committed")

            conflict_keys = conflict_keys_in_order(report["conflicts"])
            assert_true(
                conflict_keys is not None and sorted(conflict_keys) == ["k0", "k1"],
                f"conflicts 应按 key 排序并包含 k0,k1，实际 {conflict_keys}",
            )
            entry0 = find_conflict_entry(report["conflicts"], "k0")
            entry1 = find_conflict_entry(report["conflicts"], "k1")
            assert_true(entry0 is not None, "conflicts 缺少 k0")
            assert_true(entry1 is not None, "conflicts 缺少 k1")
            assert_true(contains_exact(entry0, "a") and contains_exact(entry0, "b"), "k0 candidates 不完整")
            assert_true(contains_exact(entry1, "c") and contains_exact(entry1, "d"), "k1 candidates 不完整")
            assert_true(contains_exact(report["review_tasks"], "k0"), "review_tasks 缺少 k0")
            assert_true(contains_exact(report["review_tasks"], "k1"), "review_tasks 缺少 k1")

        def check_higher_version_auto_resolution():
            plan = simple_plan(
                "job-version",
                2,
                ["w1", "w2"],
                [
                    {
                        "shard_id": "s1",
                        "records": [rec("k", "old", 1), rec("u1", "U1", 1)],
                    },
                    {
                        "shard_id": "s2",
                        "records": [rec("k", "new", 2), rec("u2", "U2", 1)],
                    },
                ],
            )
            report, _, _, _, _ = run_ok("version_resolve", plan, {"faults": []})
            assert_true(report["status"] == "completed", "高版本自动解决后应为 completed")
            assert_true("k" in report["committed"], "高版本 key 应提交")
            assert_true(
                report["committed"]["k"]["value"] == "new"
                and report["committed"]["k"]["version"] == 2,
                "高版本未胜出",
            )
            assert_true(
                set(report["committed"].keys()) == {"k", "u1", "u2"},
                "自动解决时其他 key 提交错误",
            )
            conflict_keys = conflict_keys_in_order(report["conflicts"])
            assert_true(
                conflict_keys == [],
                f"高版本自动解决后 conflicts 应为空，实际 {conflict_keys}",
            )
            assert_true(
                has_resolution_record(report, "k"),
                "未找到高版本自动解决记录",
            )

        def check_round_robin_and_lexicographic_reassign():
            plan = simple_plan(
                "job-order",
                2,
                ["wB", "wC", "wA"],
                [
                    {"shard_id": "s2", "records": [rec("b", "B", 1)]},
                    {"shard_id": "s10", "records": [rec("c", "C", 1)]},
                    {"shard_id": "s1", "records": [rec("a", "A", 1)]},
                ],
            )
            sim = {
                "faults": [
                    {
                        "shard_id": "s1",
                        "attempt": 1,
                        "worker": "wB",
                        "kind": "transient",
                    }
                ]
            }
            report, _, _, _, _ = run_ok("round_robin", plan, sim)
            shards = {s["shard_id"]: s for s in report["shards"]}
            assert_true(
                shards["s1"]["history"][0]["worker"] == "wB",
                "排序后 s1 应初始派给 workers[0]=wB",
            )
            assert_true(
                shards["s10"]["history"][0]["worker"] == "wC",
                "字典序 s10 第二位，应轮转到 wC",
            )
            assert_true(
                shards["s2"]["history"][0]["worker"] == "wA",
                "字典序 s2 第三位，应轮转到 wA",
            )
            retry_workers = [h["worker"] for h in shards["s1"]["history"]]
            assert_true(
                retry_workers == ["wB", "wA"],
                f"重试应选字典序最小候选 wA，实际 {retry_workers}",
            )
            assert_true(report["metrics"]["retries"] == 1, "retries 应为 1")
            assert_true(report["metrics"]["reassignments"] == 1, "reassignments 应为 1")

        def check_same_value_dedup():
            plan = simple_plan(
                "job-dedupe",
                2,
                ["w1", "w2"],
                [
                    {
                        "shard_id": "s1",
                        "records": [rec("k", "same", 1), rec("u1", "U1", 1)],
                    },
                    {
                        "shard_id": "s2",
                        "records": [rec("k", "same", 1), rec("u2", "U2", 1)],
                    },
                ],
            )
            report, _, _, _, _ = run_ok("dedupe", plan, {"faults": []})
            assert_true(report["status"] == "completed", "相同值相同版本去重后应为 completed")
            assert_true(
                set(report["committed"].keys()) == {"k", "u1", "u2"},
                "去重后 committed key 错误",
            )
            assert_true(
                report["committed"]["k"]["value"] == "same"
                and report["committed"]["k"]["version"] == 1,
                "去重后的 k 值错误",
            )
            conflict_keys = conflict_keys_in_order(report["conflicts"])
            assert_true(conflict_keys == [], "相同值相同版本不应产生 conflict")

        def check_single_worker_retry():
            plan = simple_plan(
                "job-single-worker",
                2,
                ["w1"],
                [{"shard_id": "s1", "records": [rec("a", "A", 1)]}],
            )
            sim = {
                "faults": [
                    {
                        "shard_id": "s1",
                        "attempt": 1,
                        "worker": "w1",
                        "kind": "transient",
                    }
                ]
            }
            report, _, _, _, _ = run_ok("single_worker", plan, sim)
            shards = {s["shard_id"]: s for s in report["shards"]}
            workers = [h["worker"] for h in shards["s1"]["history"]]
            assert_true(workers == ["w1", "w1"], "仅一个 worker 时应允许原 worker 重试")
            assert_true(report["status"] == "completed", "单 worker 重试成功后应为 completed")
            assert_true(report["metrics"]["retries"] == 1, "retries 应为 1")
            assert_true(report["metrics"]["reassignments"] == 0, "无其他 worker 时 reassignments 应为 0")

        def check_fault_triple_matching():
            plan = simple_plan(
                "job-match",
                2,
                ["w1", "w2"],
                [{"shard_id": "s1", "records": [rec("a", "A", 1)]}],
            )
            sim = {
                "faults": [
                    {
                        "shard_id": "s1",
                        "attempt": 1,
                        "worker": "w2",
                        "kind": "transient",
                    }
                ]
            }
            report, _, _, _, _ = run_ok("fault_match", plan, sim)
            shards = {s["shard_id"]: s for s in report["shards"]}
            assert_true(shards["s1"]["attempts"] == 1, "worker 不匹配的故障不得被消费")
            assert_true(report["metrics"]["dispatches"] == 1, "dispatches 应为 1")
            assert_true(report["metrics"]["retries"] == 0, "retries 应为 0")
            assert_true(report["status"] == "completed", "未触发故障时应 completed")

        def check_invalid_missing_shards():
            plan = {
                "job_id": "missing-shards",
                "max_attempts": 2,
                "workers": ["w1"],
            }
            assert_invalid(case_dir("invalid_missing_shards"), plan_obj=plan, sim_obj={"faults": []})

        def check_invalid_nonpositive_attempt():
            base_plan = simple_plan(
                "nonpositive-attempt",
                2,
                ["w1"],
                [{"shard_id": "s1", "records": [rec("a", "A", 1)]}],
            )
            for attempt in (0, -1):
                sim = {
                    "faults": [
                        {
                            "shard_id": "s1",
                            "attempt": attempt,
                            "worker": "w1",
                            "kind": "transient",
                        }
                    ]
                }
                assert_invalid(
                    case_dir(f"invalid_attempt_{attempt}"),
                    plan_obj=base_plan,
                    sim_obj=sim,
                )

        def check_invalid_extra_inputs():
            valid_plan = simple_plan(
                "invalid-extra",
                2,
                ["w1"],
                [{"shard_id": "s1", "records": [rec("a", "A", 1)]}],
            )
            zero_attempt_plan = simple_plan(
                "invalid-max-attempts",
                0,
                ["w1"],
                [{"shard_id": "s1", "records": [rec("a", "A", 1)]}],
            )
            assert_invalid(
                case_dir("invalid_max_attempts"),
                plan_obj=zero_attempt_plan,
                sim_obj={"faults": []},
            )
            bad_kind_sim = {
                "faults": [
                    {
                        "shard_id": "s1",
                        "attempt": 1,
                        "worker": "w1",
                        "kind": "unknown_kind",
                    }
                ]
            }
            assert_invalid(
                case_dir("invalid_kind"),
                plan_obj=valid_plan,
                sim_obj=bad_kind_sim,
            )
            assert_invalid(
                case_dir("invalid_json"),
                plan_text="{not valid json",
                sim_obj={"faults": []},
            )

        def check_unittest_self_tests():
            copy_dir = os.path.join(tmp_root, "workspace_self_test_copy")
            shutil.copytree(
                workspace,
                copy_dir,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git"),
            )
            test_tmp = case_dir("unittest_tmp")
            env = subprocess_env(copy_dir, test_tmp)

            def ran_count(completed):
                output = (completed.stdout or "") + "\n" + (completed.stderr or "")
                match = re.search(r"Ran (\d+) tests?", output)
                return int(match.group(1)) if match else 0

            root_run = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-v"],
                cwd=copy_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=35,
            )
            assert_true(
                root_run.returncode == 0,
                f"unittest 自测失败，退出码 {root_run.returncode}: "
                f"{(root_run.stderr or root_run.stdout or '')[:700]}",
            )
            if ran_count(root_run) > 0:
                return

            parents = set()
            for dirpath, dirnames, filenames in os.walk(copy_dir):
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d not in {"__pycache__", ".git", ".venv", "venv"}
                ]
                for filename in filenames:
                    if fnmatch.fnmatch(filename, "test*.py"):
                        parents.add(dirpath)

            assert_true(parents, "项目未找到基于 unittest 的 test*.py 自测")
            any_ran = False
            for parent in sorted(parents):
                if os.path.abspath(parent) == os.path.abspath(copy_dir):
                    continue
                run = subprocess.run(
                    [sys.executable, "-m", "unittest", "discover", "-s", parent, "-v"],
                    cwd=copy_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=35,
                )
                assert_true(
                    run.returncode == 0,
                    f"unittest discover -s {parent} 失败: "
                    f"{(run.stderr or run.stdout or '')[:700]}",
                )
                if ran_count(run) > 0:
                    any_ran = True
            assert_true(any_ran, "unittest 未实际发现并运行任何测试")

        record_check("basic_retry_and_determinism", check_basic_retry_and_determinism)
        record_check("permanent_dead_letter_partial", check_permanent_dead_letter_partial)
        record_check("ack_lost_idempotent", check_ack_lost_idempotent)
        record_check("timeout_exhaustion_and_stale", check_timeout_exhaustion_and_stale)
        record_check("same_version_conflict", check_same_version_conflict)
        record_check("higher_version_auto_resolution", check_higher_version_auto_resolution)
        record_check(
            "round_robin_and_lexicographic_reassign",
            check_round_robin_and_lexicographic_reassign,
        )
        record_check("same_value_dedup", check_same_value_dedup)
        record_check("single_worker_retry", check_single_worker_retry)
        record_check("fault_triple_matching", check_fault_triple_matching)
        record_check("invalid_missing_shards", check_invalid_missing_shards)
        record_check("invalid_nonpositive_attempt", check_invalid_nonpositive_attempt)
        record_check("invalid_extra_inputs", check_invalid_extra_inputs)
        record_check("unittest_self_tests", check_unittest_self_tests)

    all_passed = len(failures) == 0
    result = {
        "pass": all_passed,
        "checks": checks,
        "failures": failures,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if all_passed else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        fallback = {
            "pass": False,
            "checks": [],
            "failures": [f"检查脚本自身异常: {exc}"],
        }
        print(json.dumps(fallback, ensure_ascii=False))
        sys.exit(1)
