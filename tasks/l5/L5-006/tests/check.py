import copy
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def extract_wave_ids(plan):
    raw = plan.get("waves")
    if not isinstance(raw, list):
        raise AssertionError("waves 必须是数组")
    result = []
    for index, wave in enumerate(raw):
        if isinstance(wave, list):
            items = wave
        elif isinstance(wave, dict):
            if isinstance(wave.get("tasks"), list):
                items = wave["tasks"]
            elif isinstance(wave.get("task_ids"), list):
                items = wave["task_ids"]
            elif "id" in wave:
                items = [wave]
            else:
                raise AssertionError(f"第 {index} 个 wave 无法提取任务列表")
        else:
            raise AssertionError(f"第 {index} 个 wave 类型不合法")
        ids = []
        for item in items:
            if isinstance(item, str):
                ids.append(item)
            elif isinstance(item, dict) and isinstance(item.get("id"), str):
                ids.append(item["id"])
            else:
                raise AssertionError(f"第 {index} 个 wave 中存在无法识别的任务项")
        result.append(ids)
    return result


def main():
    checks = []
    failures = []

    def record(name, fn):
        try:
            fn()
        except Exception as exc:
            checks.append({"name": name, "pass": False})
            failures.append(f"{name}: {exc}")
        else:
            checks.append({"name": name, "pass": True})

    def add_failure(name, message):
        checks.append({"name": name, "pass": False})
        failures.append(f"{name}: {message}")

    if len(sys.argv) != 2:
        add_failure("command_line", "用法必须是 python3 check.py <workspace_dir>")
        result = {"pass": False, "checks": checks, "failures": failures}
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 1

    workspace = Path(sys.argv[1]).resolve()
    if not workspace.is_dir():
        add_failure("workspace", f"工作区目录不存在: {workspace}")
        result = {"pass": False, "checks": checks, "failures": failures}
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 1

    try:
        with tempfile.TemporaryDirectory(prefix="secret_rotation_check_") as temp_dir_name:
            temp_dir = Path(temp_dir_name)

            env = os.environ.copy()
            env["PYTHONPATH"] = str(workspace)
            env["PYTHONDONTWRITEBYTECODE"] = "1"

            def run_cli(arguments, timeout=40):
                return subprocess.run(
                    [sys.executable, "-m", "secret_rotation_planner"] + arguments,
                    cwd=str(workspace),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=timeout,
                )

            def decode(data):
                return data.decode("utf-8", errors="replace")

            base_spec = {
                "campaign": "q3",
                "max_parallel": 2,
                "credentials": [
                    {
                        "id": "db-main",
                        "provider": "postgres",
                        "owner": "team-db",
                        "mode": "dual-key",
                        "consumers": [
                            {"name": "orders", "owner": "team-orders"},
                            {"name": "billing", "owner": "team-billing"},
                        ],
                    },
                    {
                        "id": "jwt",
                        "provider": "auth",
                        "owner": "team-auth",
                        "mode": "single-key",
                        "consumers": [
                            {"name": "api", "owner": "team-api"},
                            {"name": "web", "owner": "team-web"},
                        ],
                        "maintenance_window": {
                            "start": "2026-07-01T02:00:00Z",
                            "end": "2026-07-01T03:00:00Z",
                        },
                    },
                ],
            }

            spec_path = temp_dir / "spec.json"
            spec_path.write_text(
                json.dumps(base_spec, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            state = {}

            def plan_cli_success():
                out_path = temp_dir / "plan.json"
                state["first_out"] = out_path
                proc = run_cli(["plan", "--spec", str(spec_path), "--out", str(out_path)])
                state["first_proc"] = proc
                if proc.returncode != 0:
                    raise AssertionError(
                        f"plan 退出码 {proc.returncode}; stdout={decode(proc.stdout)!r}; "
                        f"stderr={decode(proc.stderr)!r}"
                    )
                if not out_path.is_file():
                    raise AssertionError("plan 成功退出但没有写出输出文件")
                plan_bytes = out_path.read_bytes()
                state["plan_bytes"] = plan_bytes
                plan = json.loads(plan_bytes.decode("utf-8"))
                if not isinstance(plan, dict):
                    raise AssertionError("计划 JSON 顶层不是对象")
                state["plan"] = plan

            record("plan_cli_success", plan_cli_success)

            expected_task_ids = {
                "prepare:db-main",
                "accept:db-main:orders",
                "accept:db-main:billing",
                "activate:db-main",
                "use:db-main:orders",
                "use:db-main:billing",
                "verify:db-main",
                "revoke:db-main",
                "prepare:jwt",
                "drain:jwt:api",
                "drain:jwt:web",
                "cutover:jwt",
                "resume:jwt:api",
                "resume:jwt:web",
                "verify:jwt",
            }

            expected_wave_schedule = [
                ["prepare:db-main", "prepare:jwt"],
                ["accept:db-main:orders", "accept:db-main:billing"],
                ["activate:db-main", "drain:jwt:api"],
                ["use:db-main:orders", "use:db-main:billing"],
                ["verify:db-main", "drain:jwt:web"],
                ["revoke:db-main", "cutover:jwt"],
                ["resume:jwt:api", "resume:jwt:web"],
                ["verify:jwt"],
            ]

            def repeated_plan_bytes_identical():
                if "plan_bytes" not in state:
                    raise AssertionError("首次 plan 未成功，无法检查重复运行")
                second_out = temp_dir / "plan_second.json"
                proc = run_cli(["plan", "--spec", str(spec_path), "--out", str(second_out)])
                if proc.returncode != 0:
                    raise AssertionError(
                        f"第二次 plan 退出码 {proc.returncode}; stderr={decode(proc.stderr)!r}"
                    )
                if not second_out.is_file():
                    raise AssertionError("第二次 plan 未生成输出文件")
                second_bytes = second_out.read_bytes()
                if second_bytes != state["plan_bytes"]:
                    raise AssertionError("两次确定性运行生成的计划字节不一致")

            record("repeated_plan_bytes_identical", repeated_plan_bytes_identical)

            def plan_top_level_and_summary():
                plan = state["plan"]
                if plan.get("campaign") != "q3":
                    raise AssertionError(f"campaign 应为 q3，实际为 {plan.get('campaign')!r}")
                if plan.get("max_parallel") != 2:
                    raise AssertionError(
                        f"max_parallel 应为 2，实际为 {plan.get('max_parallel')!r}"
                    )
                for key in ("tasks", "waves", "windows", "summary"):
                    if key not in plan:
                        raise AssertionError(f"缺少顶层字段 {key}")
                if not isinstance(plan["tasks"], list):
                    raise AssertionError("tasks 必须是数组")
                if not isinstance(plan["waves"], list):
                    raise AssertionError("waves 必须是数组")
                if plan["windows"] is None:
                    raise AssertionError("windows 不能为 null")
                summary = plan["summary"]
                if not isinstance(summary, dict):
                    raise AssertionError("summary 必须是对象")
                expected_summary = {
                    "task_count": 15,
                    "credential_count": 2,
                    "wave_count": len(plan["waves"]),
                }
                for key, expected in expected_summary.items():
                    if summary.get(key) != expected:
                        raise AssertionError(
                            f"summary.{key} 应为 {expected}，实际为 {summary.get(key)!r}"
                        )

            record("plan_top_level_and_summary", plan_top_level_and_summary)

            def plan_task_set_and_sorted_order():
                tasks = state["plan"]["tasks"]
                if len(tasks) != 15:
                    raise AssertionError(f"tasks 数量应为 15，实际为 {len(tasks)}")
                ids = [task.get("id") for task in tasks]
                if any(not isinstance(task_id, str) for task_id in ids):
                    raise AssertionError("存在非字符串 task id")
                if len(set(ids)) != 15:
                    raise AssertionError("task id 存在重复")
                if set(ids) != expected_task_ids:
                    raise AssertionError(
                        f"task id 集合不匹配; 缺少={sorted(expected_task_ids - set(ids))}; "
                        f"多余={sorted(set(ids) - expected_task_ids)}"
                    )
                if ids != sorted(ids):
                    raise AssertionError("tasks 未按 id 升序排列")

            record("plan_task_set_and_sorted_order", plan_task_set_and_sorted_order)

            def plan_task_fields_and_owners_services():
                tasks = state["plan"]["tasks"]
                task_map = {task["id"]: task for task in tasks}
                required_fields = {
                    "id",
                    "credential",
                    "phase",
                    "service",
                    "owner",
                    "depends_on",
                    "action",
                    "check",
                    "rollback",
                    "secret_ref",
                }
                consumer_services = {
                    "accept:db-main:orders": "orders",
                    "accept:db-main:billing": "billing",
                    "use:db-main:orders": "orders",
                    "use:db-main:billing": "billing",
                    "drain:jwt:api": "api",
                    "drain:jwt:web": "web",
                    "resume:jwt:api": "api",
                    "resume:jwt:web": "web",
                }
                expected_credential = {}
                for task_id in expected_task_ids:
                    expected_credential[task_id] = "jwt" if ":jwt" in task_id else "db-main"

                for task_id, task in task_map.items():
                    missing = required_fields - set(task.keys())
                    if missing:
                        raise AssertionError(f"{task_id} 缺少字段 {sorted(missing)}")
                    if task.get("credential") != expected_credential[task_id]:
                        raise AssertionError(
                            f"{task_id}.credential 应为 {expected_credential[task_id]}"
                        )
                    if not isinstance(task.get("phase"), str) or not task["phase"]:
                        raise AssertionError(f"{task_id}.phase 必须是非空字符串")
                    if not isinstance(task.get("owner"), str) or not task["owner"]:
                        raise AssertionError(f"{task_id}.owner 必须是非空字符串")
                    if not isinstance(task.get("depends_on"), list) or any(
                        not isinstance(dep, str) for dep in task["depends_on"]
                    ):
                        raise AssertionError(f"{task_id}.depends_on 必须是字符串数组")
                    for action_field in ("action", "check", "rollback"):
                        if action_field not in task:
                            raise AssertionError(f"{task_id} 缺少 {action_field}")
                    secret_ref = task.get("secret_ref")
                    if not isinstance(secret_ref, str) or not secret_ref:
                        raise AssertionError(f"{task_id}.secret_ref 必须是非空字符串")
                    if expected_credential[task_id] not in secret_ref:
                        raise AssertionError(
                            f"{task_id}.secret_ref 未引用密钥标识 {expected_credential[task_id]}"
                        )

                    if task_id in consumer_services:
                        if task.get("service") != consumer_services[task_id]:
                            raise AssertionError(
                                f"{task_id}.service 应为 {consumer_services[task_id]!r}，"
                                f"实际为 {task.get('service')!r}"
                            )
                    else:
                        if task.get("service") not in ("", None):
                            raise AssertionError(
                                f"非消费者任务 {task_id}.service 应为空字符串或 null"
                            )

                for prepare_id, expected_owner in (
                    ("prepare:db-main", "team-db"),
                    ("prepare:jwt", "team-auth"),
                ):
                    task = task_map[prepare_id]
                    if task.get("phase") != "prepare":
                        raise AssertionError(f"{prepare_id}.phase 应为 prepare")
                    if task.get("owner") != expected_owner:
                        raise AssertionError(
                            f"{prepare_id}.owner 应为 {expected_owner!r}"
                        )

                for accept_id, expected_owner in (
                    ("accept:db-main:orders", "team-orders"),
                    ("accept:db-main:billing", "team-billing"),
                ):
                    if task_map[accept_id].get("owner") != expected_owner:
                        raise AssertionError(
                            f"{accept_id}.owner 应为 {expected_owner!r}"
                        )

            record("plan_task_fields_and_owners_services", plan_task_fields_and_owners_services)

            def plan_dependency_topology():
                tasks = state["plan"]["tasks"]
                task_map = {task["id"]: task for task in tasks}
                expected_dependencies = {
                    "prepare:db-main": [],
                    "accept:db-main:orders": ["prepare:db-main"],
                    "accept:db-main:billing": ["prepare:db-main"],
                    "activate:db-main": [
                        "accept:db-main:orders",
                        "accept:db-main:billing",
                    ],
                    "use:db-main:orders": ["activate:db-main"],
                    "use:db-main:billing": ["activate:db-main"],
                    "verify:db-main": [
                        "use:db-main:orders",
                        "use:db-main:billing",
                    ],
                    "revoke:db-main": ["verify:db-main"],
                    "prepare:jwt": [],
                    "drain:jwt:api": ["prepare:jwt"],
                    "drain:jwt:web": ["prepare:jwt"],
                    "cutover:jwt": ["drain:jwt:api", "drain:jwt:web"],
                    "resume:jwt:api": ["cutover:jwt"],
                    "resume:jwt:web": ["cutover:jwt"],
                    "verify:jwt": ["resume:jwt:api", "resume:jwt:web"],
                }
                for task_id, expected in expected_dependencies.items():
                    actual = task_map[task_id]["depends_on"]
                    if len(actual) != len(set(actual)):
                        raise AssertionError(f"{task_id}.depends_on 存在重复项")
                    if set(actual) != set(expected):
                        raise AssertionError(
                            f"{task_id}.depends_on 应为 {sorted(expected)}，实际为 {sorted(actual)}"
                        )

            record("plan_dependency_topology", plan_dependency_topology)

            def plan_single_key_windows():
                tasks = state["plan"]["tasks"]
                expected_window = {
                    "start": "2026-07-01T02:00:00Z",
                    "end": "2026-07-01T03:00:00Z",
                }
                jwt_tasks = [task for task in tasks if task.get("credential") == "jwt"]
                if len(jwt_tasks) != 7:
                    raise AssertionError(f"jwt 任务数应为 7，实际为 {len(jwt_tasks)}")
                for task in jwt_tasks:
                    window = task.get("maintenance_window")
                    if not isinstance(window, dict):
                        raise AssertionError(
                            f"{task['id']} 缺少 maintenance_window 对象"
                        )
                    if (
                        window.get("start") != expected_window["start"]
                        or window.get("end") != expected_window["end"]
                    ):
                        raise AssertionError(
                            f"{task['id']} 的 maintenance_window 与输入不一致: {window!r}"
                        )

            record("plan_single_key_windows", plan_single_key_windows)

            def plan_no_sensitive_fields():
                forbidden_tokens = (
                    "password",
                    "token",
                    "plaintext",
                    "private_key",
                    "api_key",
                    "key_material",
                    "secret_value",
                )

                def walk(value, path="$"):
                    if isinstance(value, dict):
                        for key, child in value.items():
                            normalized = str(key).lower().replace("-", "_")
                            if normalized == "secret":
                                raise AssertionError(f"发现禁止的敏感字段名: {path}.{key}")
                            for bad in forbidden_tokens:
                                if bad in normalized:
                                    raise AssertionError(
                                        f"发现禁止的敏感字段名: {path}.{key}"
                                    )
                            walk(child, f"{path}.{key}")
                    elif isinstance(value, list):
                        for index, child in enumerate(value):
                            walk(child, f"{path}[{index}]")

                walk(state["plan"])

            record("plan_no_sensitive_fields", plan_no_sensitive_fields)

            def plan_waves_constraints():
                plan = state["plan"]
                waves = extract_wave_ids(plan)
                tasks = plan["tasks"]
                task_map = {task["id"]: task for task in tasks}
                positions = {}

                for wave_index, ids in enumerate(waves):
                    if not ids:
                        raise AssertionError(f"第 {wave_index} 个 wave 为空")
                    if len(ids) > plan["max_parallel"]:
                        raise AssertionError(
                            f"第 {wave_index} 个 wave 数量 {len(ids)} 超过 max_parallel"
                        )
                    seen_services = set()
                    for task_id in ids:
                        if task_id in positions:
                            raise AssertionError(f"任务 {task_id} 在多个 wave 中出现")
                        if task_id not in task_map:
                            raise AssertionError(f"wave 引用了未知任务 {task_id}")
                        positions[task_id] = wave_index
                        service = task_map[task_id].get("service")
                        if isinstance(service, str) and service != "":
                            if service in seen_services:
                                raise AssertionError(
                                    f"第 {wave_index} 个 wave 中 service {service!r} 重复"
                                )
                            seen_services.add(service)

                if set(positions.keys()) != expected_task_ids:
                    missing = sorted(expected_task_ids - set(positions.keys()))
                    extra = sorted(set(positions.keys()) - expected_task_ids)
                    raise AssertionError(f"waves 未覆盖全部任务; 缺少={missing}; 多余={extra}")

                for task_id, task in task_map.items():
                    current_wave = positions[task_id]
                    for dep in task["depends_on"]:
                        if dep not in positions:
                            raise AssertionError(
                                f"{task_id} 的依赖 {dep} 不在 waves 中"
                            )
                        if positions[dep] >= current_wave:
                            raise AssertionError(
                                f"{task_id} 在 wave {current_wave}，"
                                f"其依赖 {dep} 位于 wave {positions[dep]}，不是更早波"
                            )

            record("plan_waves_constraints", plan_waves_constraints)

            def plan_deterministic_wave_schedule():
                actual = extract_wave_ids(state["plan"])
                if actual != expected_wave_schedule:
                    raise AssertionError(
                        f"wave 调度不符合确定性构造顺序要求; 实际={actual!r}; "
                        f"期望={expected_wave_schedule!r}"
                    )

            record("plan_deterministic_wave_schedule", plan_deterministic_wave_schedule)

            def check_accepts_valid_plan():
                plan_path = state["first_out"]
                proc = run_cli(["check", "--plan", str(plan_path)])
                combined = decode(proc.stdout) + "\n" + decode(proc.stderr)
                if proc.returncode != 0:
                    raise AssertionError(
                        f"check 对合法计划返回 {proc.returncode}; 输出={combined!r}"
                    )
                if not any(line.strip() == "VALID" for line in combined.splitlines()):
                    raise AssertionError(f"check 未输出独立 VALID; 输出={combined!r}")
                if "INVALID_PLAN:" in combined:
                    raise AssertionError(f"合法计划输出包含 INVALID_PLAN: {combined!r}")

            record("check_accepts_valid_plan", check_accepts_valid_plan)

            def write_plan_fixture(plan_object, filename):
                path = temp_dir / filename
                path.write_text(
                    json.dumps(plan_object, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8",
                )
                return path

            def run_check_expect_invalid(plan_object, filename):
                path = write_plan_fixture(plan_object, filename)
                proc = run_cli(["check", "--plan", str(path)])
                combined = decode(proc.stdout) + "\n" + decode(proc.stderr)
                if proc.returncode == 0:
                    raise AssertionError(f"check 未拒绝无效计划 {filename}")
                if "INVALID_PLAN:" not in combined:
                    raise AssertionError(
                        f"check 未输出 INVALID_PLAN:; rc={proc.returncode}; 输出={combined!r}"
                    )

            def check_rejects_accept_after_activate():
                plan = copy.deepcopy(state["plan"])
                waves = extract_wave_ids(plan)
                accept_id = "accept:db-main:orders"
                activate_id = "activate:db-main"
                accept_pos = None
                activate_pos = None
                for wi, ids in enumerate(waves):
                    for ti, task_id in enumerate(ids):
                        if task_id == accept_id:
                            accept_pos = (wi, ti)
                        if task_id == activate_id:
                            activate_pos = (wi, ti)
                if accept_pos is None or activate_pos is None:
                    raise AssertionError("原计划中找不到 accept 或 activate 任务")
                aw, ai = accept_pos
                xw, xi = activate_pos
                waves[aw][ai], waves[xw][xi] = (
                    waves[xw][xi],
                    waves[aw][ai],
                )
                plan["waves"] = waves
                run_check_expect_invalid(plan, "bad_accept_after_activate.json")

            record(
                "check_rejects_accept_after_activate",
                check_rejects_accept_after_activate,
            )

            def check_rejects_same_service_in_one_wave():
                plan = copy.deepcopy(state["plan"])
                waves = extract_wave_ids(plan)
                task_map = {task["id"]: task for task in plan["tasks"]}
                target_wave = None
                for ids in waves:
                    if len(ids) >= 2:
                        target_wave = ids
                        break
                if target_wave is None:
                    raise AssertionError("原计划中找不到可制造 service 冲突的波")
                task_map[target_wave[0]]["service"] = "conflicting-service"
                task_map[target_wave[1]]["service"] = "conflicting-service"
                run_check_expect_invalid(plan, "bad_same_service_wave.json")

            record(
                "check_rejects_same_service_in_one_wave",
                check_rejects_same_service_in_one_wave,
            )

            def check_rejects_broken_dependency():
                plan = copy.deepcopy(state["plan"])
                task_map = {task["id"]: task for task in plan["tasks"]}
                task_map["accept:db-main:orders"]["depends_on"] = ["missing-task-id"]
                run_check_expect_invalid(plan, "bad_missing_dependency.json")

            record("check_rejects_broken_dependency", check_rejects_broken_dependency)

            def check_rejects_dependency_cycle():
                plan = copy.deepcopy(state["plan"])
                task_map = {task["id"]: task for task in plan["tasks"]}
                task_map["prepare:db-main"]["depends_on"] = ["revoke:db-main"]
                run_check_expect_invalid(plan, "bad_cycle.json")

            record("check_rejects_dependency_cycle", check_rejects_dependency_cycle)

            def check_rejects_missing_single_key_window():
                plan = copy.deepcopy(state["plan"])
                task_map = {task["id"]: task for task in plan["tasks"]}
                task_map["drain:jwt:api"].pop("maintenance_window", None)
                run_check_expect_invalid(plan, "bad_missing_window.json")

            record(
                "check_rejects_missing_single_key_window",
                check_rejects_missing_single_key_window,
            )

            def check_rejects_inconsistent_single_key_window():
                plan = copy.deepcopy(state["plan"])
                task_map = {task["id"]: task for task in plan["tasks"]}
                task = task_map["resume:jwt:api"]
                task["maintenance_window"] = {
                    "start": "2026-07-01T02:00:00Z",
                    "end": "2026-07-01T04:00:00Z",
                }
                run_check_expect_invalid(plan, "bad_inconsistent_window.json")

            record(
                "check_rejects_inconsistent_single_key_window",
                check_rejects_inconsistent_single_key_window,
            )

            def check_rejects_password_field():
                plan = copy.deepcopy(state["plan"])
                plan["password"] = "plaintext-value"
                run_check_expect_invalid(plan, "bad_password_field.json")

            record("check_rejects_password_field", check_rejects_password_field)

            def check_rejects_token_field():
                plan = copy.deepcopy(state["plan"])
                plan["tasks"][0]["token"] = "plaintext-value"
                run_check_expect_invalid(plan, "bad_token_field.json")

            record("check_rejects_token_field", check_rejects_token_field)

            def check_rejects_parallel_limit_violation():
                plan = copy.deepcopy(state["plan"])
                plan["max_parallel"] = 1
                run_check_expect_invalid(plan, "bad_parallel_limit.json")

            record(
                "check_rejects_parallel_limit_violation",
                check_rejects_parallel_limit_violation,
            )

            def run_invalid_spec_case(case_name, spec_object, expected_prefix=None):
                case_spec_path = temp_dir / f"{case_name}_spec.json"
                case_out_path = temp_dir / f"{case_name}_plan.json"
                case_spec_path.write_text(
                    json.dumps(spec_object, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                if case_out_path.exists():
                    raise AssertionError("测试前输出文件路径已存在")
                proc = run_cli(
                    [
                        "plan",
                        "--spec",
                        str(case_spec_path),
                        "--out",
                        str(case_out_path),
                    ]
                )
                stderr_text = decode(proc.stderr)
                if proc.returncode != 2:
                    raise AssertionError(
                        f"{case_name} 退出码应为 2，实际为 {proc.returncode}; "
                        f"stderr={stderr_text!r}"
                    )
                if not stderr_text.strip():
                    raise AssertionError(f"{case_name} 未在 stderr 输出错误码")
                if expected_prefix is not None:
                    if not stderr_text.lstrip().startswith(expected_prefix):
                        raise AssertionError(
                            f"{case_name} stderr 应以 {expected_prefix!r} 开头，"
                            f"实际为 {stderr_text!r}"
                        )
                if case_out_path.exists():
                    raise AssertionError(f"{case_name} 校验失败时仍写出了输出文件")

            def invalid_no_consumers():
                spec = {
                    "campaign": "bad",
                    "max_parallel": 1,
                    "credentials": [
                        {
                            "id": "cred",
                            "provider": "p",
                            "owner": "owner",
                            "mode": "dual-key",
                            "consumers": [],
                        }
                    ],
                }
                run_invalid_spec_case("no_consumers", spec, "NO_CONSUMERS:")

            record("invalid_no_consumers", invalid_no_consumers)

            def invalid_missing_window():
                spec = {
                    "campaign": "bad",
                    "max_parallel": 1,
                    "credentials": [
                        {
                            "id": "cred",
                            "provider": "p",
                            "owner": "owner",
                            "mode": "single-key",
                            "consumers": [
                                {"name": "svc", "owner": "team-svc"}
                            ],
                        }
                    ],
                }
                run_invalid_spec_case("missing_window", spec, "WINDOW_REQUIRED:")

            record("invalid_missing_window", invalid_missing_window)

            def invalid_window_order():
                spec = {
                    "campaign": "bad",
                    "max_parallel": 1,
                    "credentials": [
                        {
                            "id": "cred",
                            "provider": "p",
                            "owner": "owner",
                            "mode": "single-key",
                            "consumers": [
                                {"name": "svc", "owner": "team-svc"}
                            ],
                            "maintenance_window": {
                                "start": "2026-07-01T03:00:00Z",
                                "end": "2026-07-01T02:00:00Z",
                            },
                        }
                    ],
                }
                run_invalid_spec_case(
                    "invalid_window_order", spec, "WINDOW_REQUIRED:"
                )

            record("invalid_window_order", invalid_window_order)

            def invalid_duplicate_credential_id():
                spec = {
                    "campaign": "bad",
                    "max_parallel": 1,
                    "credentials": [
                        {
                            "id": "dup",
                            "provider": "p",
                            "owner": "o1",
                            "mode": "dual-key",
                            "consumers": [
                                {"name": "a", "owner": "ta"}
                            ],
                        },
                        {
                            "id": "dup",
                            "provider": "p",
                            "owner": "o2",
                            "mode": "dual-key",
                            "consumers": [
                                {"name": "b", "owner": "tb"}
                            ],
                        },
                    ],
                }
                run_invalid_spec_case("dup_credential", spec, "INVALID_SPEC:")

            record("invalid_duplicate_credential_id", invalid_duplicate_credential_id)

            def invalid_duplicate_consumer_name():
                spec = {
                    "campaign": "bad",
                    "max_parallel": 1,
                    "credentials": [
                        {
                            "id": "cred",
                            "provider": "p",
                            "owner": "owner",
                            "mode": "dual-key",
                            "consumers": [
                                {"name": "same", "owner": "o1"},
                                {"name": "same", "owner": "o2"},
                            ],
                        }
                    ],
                }
                run_invalid_spec_case("dup_consumer", spec, "INVALID_SPEC:")

            record("invalid_duplicate_consumer_name", invalid_duplicate_consumer_name)

            def invalid_unknown_mode():
                spec = {
                    "campaign": "bad",
                    "max_parallel": 1,
                    "credentials": [
                        {
                            "id": "cred",
                            "provider": "p",
                            "owner": "owner",
                            "mode": "triple-key",
                            "consumers": [
                                {"name": "svc", "owner": "team-svc"}
                            ],
                            "maintenance_window": {
                                "start": "2026-07-01T02:00:00Z",
                                "end": "2026-07-01T03:00:00Z",
                            },
                        }
                    ],
                }
                run_invalid_spec_case("unknown_mode", spec, "INVALID_MODE:")

            record("invalid_unknown_mode", invalid_unknown_mode)

            def invalid_empty_campaign():
                spec = copy.deepcopy(base_spec)
                spec["campaign"] = ""
                run_invalid_spec_case("empty_campaign", spec)

            record("invalid_empty_campaign", invalid_empty_campaign)

            def invalid_max_parallel_zero():
                spec = copy.deepcopy(base_spec)
                spec["max_parallel"] = 0
                run_invalid_spec_case("max_parallel_zero", spec)

            record("invalid_max_parallel_zero", invalid_max_parallel_zero)

    except Exception as outer_exc:
        add_failure("unhandled_check_error", repr(outer_exc))

    overall_pass = len(failures) == 0 and all(check["pass"] for check in checks)
    result = {
        "pass": overall_pass,
        "checks": checks,
        "failures": failures,
    }
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if overall_pass else 1


if __name__ == "__main__":
    sys.exit(main())
