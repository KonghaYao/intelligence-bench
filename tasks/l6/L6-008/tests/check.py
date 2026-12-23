import sys
import os
import json
import copy
import tempfile
import subprocess
from pathlib import Path


def write_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def main():
    checks = []
    failures = []

    def record(name, fn):
        try:
            fn()
            checks.append({"name": name, "pass": True})
        except Exception as exc:
            msg = str(exc) if str(exc) else exc.__class__.__name__
            checks.append({"name": name, "pass": False})
            failures.append(f"{name}: {msg}")

    if len(sys.argv) != 2:
        checks.append({"name": "argument_validation", "pass": False})
        failures.append("argument_validation: usage: python3 check.py <workspace_dir>")
        print(json.dumps({"pass": False, "checks": checks, "failures": failures},
                         ensure_ascii=False, separators=(",", ":")))
        sys.exit(1)

    workspace = Path(sys.argv[1]).resolve()

    protocols = {
        "versions": [
            {"version": 1, "upgrade_to": [2], "rollback_to": []},
            {"version": 2, "upgrade_to": [3], "rollback_to": [1]},
            {"version": 3, "upgrade_to": [], "rollback_to": []},
        ]
    }

    fleet = {
        "clients": [
            {"id": "c1", "version": 1, "upgradable": True, "deadline_window": 3},
            {"id": "c2", "version": 1, "upgradable": True, "deadline_window": 4},
            {"id": "c3", "version": 2, "upgradable": True, "deadline_window": 3},
            {"id": "c4", "version": 1, "upgradable": False, "deadline_window": 4},
            {"id": "c5", "version": 2, "upgradable": True, "deadline_window": 4},
        ]
    }

    policy = {
        "windows": 4,
        "target_version": 3,
        "max_upgrades_per_window": 2,
        "max_downgrades_per_window": 1,
    }

    protocol_map = {
        item["version"]: {
            "upgrade_to": set(item.get("upgrade_to", [])),
            "rollback_to": set(item.get("rollback_to", [])),
        }
        for item in protocols["versions"]
    }
    protocol_versions = set(protocol_map.keys())
    fleet_by_id = {c["id"]: c for c in fleet["clients"]}

    def make_env():
        env = os.environ.copy()
        env["PYTHONPATH"] = str(workspace)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def run_python(args, timeout=40):
        return subprocess.run(
            [sys.executable] + args,
            cwd=str(workspace),
            env=make_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def run_proto(args, timeout=40):
        return run_python(["-m", "protoevolve"] + args, timeout=timeout)

    ctx = {}

    with tempfile.TemporaryDirectory(prefix="protoevolve-check-") as td:
        temp = Path(td)

        protocols_path = temp / "protocols.json"
        fleet_path = temp / "fleet.json"
        policy_path = temp / "policy.json"
        write_json(protocols_path, protocols)
        write_json(fleet_path, fleet)
        write_json(policy_path, policy)

        def require_main_plan():
            if ctx.get("main_plan") is None:
                raise AssertionError("主计划未成功生成，无法继续依赖该计划的检查")
            return ctx["main_plan"]

        # 1. 包可导入及交付物基本检查
        def check_package_and_delivery():
            assert workspace.is_dir(), f"工作区不存在: {workspace}"
            result = run_python(["-c", "import protoevolve"])
            assert result.returncode == 0, (
                f"protoevolve 不可导入，rc={result.returncode}, "
                f"stderr={result.stderr[-1000:]}"
            )

            readmes = [
                p for p in workspace.rglob("*")
                if p.is_file() and p.name.lower().startswith("readme")
            ]
            assert readmes, "未找到 README 文件"
            readme_text = ""
            for r in readmes:
                try:
                    text = r.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    text = ""
                if text.strip():
                    readme_text = text
                    break
            assert readme_text.strip(), "README 存在但为空"

            example_found = False
            for p in workspace.rglob("*"):
                if not p.is_file():
                    continue
                rel = str(p.relative_to(workspace)).lower()
                if "__pycache__" in rel or "/.git/" in rel:
                    continue
                if "example" in p.name.lower() or "examples" in rel.split(os.sep):
                    if p.stat().st_size > 0:
                        example_found = True
                        break
            if not example_found:
                if "python -m protoevolve" in readme_text and (
                    "--fleet" in readme_text or " plan " in readme_text
                ):
                    example_found = True
            assert example_found, "未找到可用的示例文件或 README 中的 CLI 使用示例"

        record("package_and_delivery", check_package_and_delivery)

        # 2. 生成主计划
        def generate_main_plan():
            out_path = temp / "main_plan.json"
            result = run_proto([
                "plan",
                "--fleet", str(fleet_path),
                "--protocols", str(protocols_path),
                "--policy", str(policy_path),
                "--out", str(out_path),
            ])
            assert result.returncode == 0, (
                f"plan 失败，rc={result.returncode}, "
                f"stdout={result.stdout[-500:]}, stderr={result.stderr[-1000:]}"
            )
            assert out_path.is_file(), "plan 成功但未创建 out 文件"
            raw = out_path.read_bytes()
            try:
                obj = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                raise AssertionError(f"plan 输出不是合法 JSON: {exc}")
            assert isinstance(obj, dict), "plan 顶层必须是 JSON 对象"
            ctx["main_plan_path"] = out_path
            ctx["main_plan_raw"] = raw
            ctx["main_plan"] = obj

        record("plan_generation", generate_main_plan)

        # 3. 计划输出结构检查
        def check_plan_output_contract():
            plan = require_main_plan()
            assert isinstance(plan.get("windows"), list), "缺少 windows 数组"
            assert isinstance(plan.get("summary"), dict), "缺少 summary 对象"
            assert len(plan["windows"]) == policy["windows"], (
                f"windows 数量应为 {policy['windows']}，实际 {len(plan['windows'])}"
            )

            expected_windows = list(range(1, policy["windows"] + 1))
            actual_windows = []
            for index, win in enumerate(plan["windows"], start=1):
                assert isinstance(win, dict), f"第 {index} 个窗口不是对象"
                for key in ("window", "upgrades", "supported", "retired", "checkpoint"):
                    assert key in win, f"窗口 {index} 缺少字段 {key}"
                assert is_int(win["window"]), f"窗口 {index} 的 window 非整数"
                actual_windows.append(win["window"])
                assert isinstance(win["upgrades"], list), f"窗口 {index} upgrades 非数组"
                assert isinstance(win["supported"], list), f"窗口 {index} supported 非数组"
                assert isinstance(win["retired"], list), f"窗口 {index} retired 非数组"
                assert win["checkpoint"] == f"rollout-w{win['window']}", (
                    f"窗口 {index} checkpoint 错误: {win.get('checkpoint')}"
                )
                for upg in win["upgrades"]:
                    assert isinstance(upg, dict), f"窗口 {index} upgrade 项非对象"
                    for key in ("client", "from", "to"):
                        assert key in upg, f"窗口 {index} upgrade 缺少 {key}"
                    assert isinstance(upg["client"], str) and upg["client"], (
                        f"窗口 {index} upgrade client 非法"
                    )
                    assert is_int(upg["from"]) and is_int(upg["to"]), (
                        f"窗口 {index} upgrade from/to 必须为整数"
                    )
                for version in win["supported"]:
                    assert is_int(version), f"窗口 {index} supported 含非整数"
                for version in win["retired"]:
                    assert is_int(version), f"窗口 {index} retired 含非整数"

            assert actual_windows == expected_windows, (
                f"窗口号必须连续升序 {expected_windows}，实际 {actual_windows}"
            )

            summary = plan["summary"]
            assert summary.get("target_version") == policy["target_version"], (
                "summary.target_version 与 policy 不一致"
            )
            assert isinstance(summary.get("final_versions"), dict), (
                "summary.final_versions 必须为对象"
            )
            assert set(summary["final_versions"].keys()) == set(fleet_by_id.keys()), (
                "summary.final_versions 未完整映射全部客户端"
            )

        record("plan_output_contract", check_plan_output_contract)

        # 4. 独立重放并验证计划的全部约束
        def check_plan_semantics():
            plan = require_main_plan()
            windows = plan["windows"]
            target = policy["target_version"]
            max_upgrades = policy["max_upgrades_per_window"]
            max_downgrades = policy["max_downgrades_per_window"]

            current = {c["id"]: c["version"] for c in fleet["clients"]}
            histories = {c["id"]: [c["version"]] for c in fleet["clients"]}
            used_windows = {v: set() for v in protocol_versions}
            end_states = []
            retired_seen = {}

            for idx, win in enumerate(windows, start=1):
                assert win["window"] == idx, f"窗口号不连续: {win['window']} != {idx}"
                upgrades = win["upgrades"]

                client_order = [u["client"] for u in upgrades]
                assert client_order == sorted(client_order), (
                    f"窗口 {idx} upgrades 未按 client 字典序排列"
                )
                assert len(set(client_order)) == len(client_order), (
                    f"窗口 {idx} 同一客户端发生多次变化"
                )
                assert len(upgrades) <= max_upgrades, (
                    f"窗口 {idx} upgrades 数 {len(upgrades)} 超过上限 {max_upgrades}"
                )

                start_versions = dict(current)
                for v in start_versions.values():
                    assert v in protocol_versions
                    used_windows[v].add(idx)

                upward_count = 0
                downward_count = 0
                arrived_versions = []

                for upg in upgrades:
                    cid = upg["client"]
                    assert cid in current, f"窗口 {idx} 引用未知客户端 {cid}"
                    assert fleet_by_id[cid]["upgradable"] is True, (
                        f"不可升级客户端 {cid} 被修改"
                    )
                    assert upg["from"] == current[cid], (
                        f"窗口 {idx} 客户端 {cid} from={upg['from']} 与当前版本 "
                        f"{current[cid]} 不一致"
                    )
                    frm = upg["from"]
                    to = upg["to"]
                    assert frm in protocol_versions and to in protocol_versions, (
                        f"窗口 {idx} 客户端 {cid} 使用未知协议版本"
                    )
                    assert frm != to, f"窗口 {idx} 客户端 {cid} 发生无意义版本变化"
                    if to > frm:
                        assert to in protocol_map[frm]["upgrade_to"], (
                            f"窗口 {idx} 客户端 {cid} 的边 {frm}->{to} 不是合法升级边"
                        )
                        upward_count += 1
                    else:
                        assert to in protocol_map[frm]["rollback_to"], (
                            f"窗口 {idx} 客户端 {cid} 的边 {frm}->{to} 不是合法回退边"
                        )
                        downward_count += 1

                    current[cid] = to
                    histories[cid].append(to)
                    arrived_versions.append(to)
                    used_windows[frm].add(idx)
                    used_windows[to].add(idx)

                assert upward_count <= max_upgrades, (
                    f"窗口 {idx} 升级数 {upward_count} 超过上限 {max_upgrades}"
                )
                assert downward_count <= max_downgrades, (
                    f"窗口 {idx} 回退数 {downward_count} 超过上限 {max_downgrades}"
                )

                supported = win["supported"]
                assert supported == sorted(supported), (
                    f"窗口 {idx} supported 未升序排列"
                )
                assert len(supported) == len(set(supported)), (
                    f"窗口 {idx} supported 含重复版本"
                )
                assert set(supported).issubset(protocol_versions), (
                    f"窗口 {idx} supported 含 protocols 中不存在的版本"
                )

                for v in start_versions.values():
                    assert v in supported, (
                        f"窗口 {idx} 开始时客户端使用的版本 {v} 未在 supported 中"
                    )
                for v in current.values():
                    assert v in supported, (
                        f"窗口 {idx} 结束时客户端使用的版本 {v} 未在 supported 中"
                    )
                for v in arrived_versions:
                    assert v in supported, (
                        f"窗口 {idx} 升级到达的版本 {v} 未在 supported 中"
                    )

                for cid, info in fleet_by_id.items():
                    if not info["upgradable"]:
                        assert current[cid] == info["version"], (
                            f"不可升级客户端 {cid} 版本发生变化"
                        )
                        assert info["version"] in supported, (
                            f"不可升级客户端 {cid} 的版本 {info['version']} "
                            f"在窗口 {idx} 未保留于 supported"
                        )
                    elif idx >= info["deadline_window"]:
                        assert current[cid] == target, (
                            f"客户端 {cid} 在窗口 {idx} 未按 deadline "
                            f"{info['deadline_window']} 达到目标版本 {target}"
                        )

                retired = win["retired"]
                assert len(retired) == len(set(retired)), (
                    f"窗口 {idx} retired 含重复版本"
                )
                for v in retired:
                    assert v in protocol_versions, (
                        f"窗口 {idx} retired 含未知协议版本 {v}"
                    )
                    assert v not in supported, (
                        f"窗口 {idx} retired 版本 {v} 仍在 supported 中"
                    )
                    assert idx > 1, f"窗口 1 不得移除版本 {v}"
                    assert v in windows[idx - 2]["supported"], (
                        f"窗口 {idx} 移除的版本 {v} 上一窗口并未启用"
                    )
                    assert idx not in used_windows[v], (
                        f"窗口 {idx} 仍在使用版本 {v}，不能移除"
                    )
                    assert (idx - 1) not in used_windows[v], (
                        f"版本 {v} 在移除前没有经过至少一个安静窗口"
                    )
                    assert v not in retired_seen, (
                        f"版本 {v} 被重复移除"
                    )
                    retired_seen[v] = idx

                if idx > 1:
                    prev_supported = set(windows[idx - 2]["supported"])
                    removed_now = prev_supported - set(supported)
                    assert removed_now.issubset(set(retired)), (
                        f"窗口 {idx} 静默移除了未在 retired 记录的版本: "
                        f"{sorted(removed_now - set(retired))}"
                    )

                for v, retired_at in retired_seen.items():
                    if retired_at < idx:
                        assert v not in supported, (
                            f"已移除版本 {v} 在窗口 {idx} 被重新启用"
                        )

                end_states.append(dict(current))

            final_versions = {
                cid: end_states[-1][cid] for cid in sorted(fleet_by_id.keys())
            }
            summary = plan["summary"]
            assert summary["target_version"] == target
            assert summary["final_versions"] == final_versions, (
                f"summary.final_versions 与重放结果不一致: "
                f"{summary['final_versions']} != {final_versions}"
            )

            for cid, info in fleet_by_id.items():
                if info["upgradable"]:
                    assert final_versions[cid] == target, (
                        f"可升级客户端 {cid} 最终未达到目标版本"
                    )

            assert final_versions["c4"] == 1, "c4 必须始终为版本 1"
            for state in end_states:
                assert state["c4"] == 1, "c4 中途发生变化"

            assert end_states[2]["c1"] == 3, "c1 必须在第 3 窗口结束时达到 3"
            assert 2 in histories["c1"] and histories["c1"].index(2) < histories["c1"].index(3), (
                "c1 到达 3 的路径必须经过 2"
            )
            assert end_states[3]["c2"] == 3, "c2 必须在第 4 窗口结束时达到 3"
            assert end_states[2]["c3"] == 3, "c3 必须在第 3 窗口结束时达到 3"
            assert end_states[3]["c5"] == 3, "c5 必须在第 4 窗口结束时达到 3"

            for index, win in enumerate(windows, start=1):
                assert 1 in win["supported"], (
                    f"不可升级客户端 c4 的版本 1 在窗口 {index} 未保留于 supported"
                )

        record("plan_semantics", check_plan_semantics)

        # 5. 重复运行字节一致
        def check_plan_determinism():
            require_main_plan()
            second_path = temp / "main_plan_second.json"
            result = run_proto([
                "plan",
                "--fleet", str(fleet_path),
                "--protocols", str(protocols_path),
                "--policy", str(policy_path),
                "--out", str(second_path),
            ])
            assert result.returncode == 0, (
                f"重复 plan 失败，rc={result.returncode}, stderr={result.stderr[-1000:]}"
            )
            assert second_path.is_file(), "重复 plan 未生成输出"
            second_raw = second_path.read_bytes()
            assert second_raw == ctx["main_plan_raw"], (
                "同一输入重复 plan 输出字节不一致"
            )

        record("plan_determinism", check_plan_determinism)

        # 6. validate 正例
        def check_validate_valid():
            plan_path = ctx.get("main_plan_path")
            assert plan_path is not None, "主计划不可用"
            result = run_proto(["validate", "--plan", str(plan_path)])
            assert result.returncode == 0, (
                f"合法计划 validate 失败，rc={result.returncode}, "
                f"stdout={result.stdout[-500:]}, stderr={result.stderr[-1000:]}"
            )
            assert result.stdout.strip() == "VALID", (
                f"validate 合法输出应为 VALID，实际 stdout={result.stdout!r}"
            )

        record("validate_valid", check_validate_valid)

        # 7. validate 各类反例
        def mutate_and_expect_invalid(tag, mutator):
            plan = require_main_plan()
            broken = copy.deepcopy(plan)
            mutator(broken)
            broken_path = temp / f"broken_{tag}.json"
            write_json(broken_path, broken)
            result = run_proto(["validate", "--plan", str(broken_path)])
            combined = (result.stdout or "") + "\n" + (result.stderr or "")
            assert result.returncode != 0, (
                f"非法计划 {tag} 未被 validate 拒绝，rc=0"
            )
            assert "INVALID_PLAN:" in combined, (
                f"非法计划 {tag} 的 validate 输出缺少 INVALID_PLAN:，"
                f"输出={combined[-1000:]!r}"
            )

        def mut_capacity(plan):
            windows = plan["windows"]
            target_win = None
            for win in windows:
                if win["upgrades"]:
                    target_win = win
                    break
            if target_win is None:
                target_win = windows[0]
                template = {"client": "c1", "from": 1, "to": 2}
            else:
                template = copy.deepcopy(target_win["upgrades"][0])
            while len(target_win["upgrades"]) < 3:
                target_win["upgrades"].append(copy.deepcopy(template))

        def check_validate_capacity():
            mutate_and_expect_invalid("capacity", mut_capacity)

        record("validate_invalid_capacity", check_validate_capacity)

        def check_validate_window_continuity():
            def mut(plan):
                assert len(plan["windows"]) >= 2
                plan["windows"][1]["window"] = 9
            mutate_and_expect_invalid("window_continuity", mut)

        record("validate_invalid_window_continuity", check_validate_window_continuity)

        def check_validate_illegal_edge():
            def mut(plan):
                found = False
                for win in plan["windows"]:
                    for upg in win["upgrades"]:
                        if upg.get("from") == 1 and upg.get("to") == 2:
                            upg["to"] = 3
                            found = True
                            break
                    if found:
                        break
                assert found, "主计划中未找到 1->2 升级边，无法构造非法边反例"
            mutate_and_expect_invalid("illegal_edge", mut)

        record("validate_invalid_edge", check_validate_illegal_edge)

        def check_validate_supported_coverage():
            def mut(plan):
                last = plan["windows"][-1]
                assert 3 in last["supported"], "最终窗口 supported 未包含目标版本 3"
                last["supported"] = [v for v in last["supported"] if v != 3]
            mutate_and_expect_invalid("supported_coverage", mut)

        record("validate_invalid_supported_coverage", check_validate_supported_coverage)

        def check_validate_nonupgradable_protection():
            def mut(plan):
                first = plan["windows"][0]
                assert 1 in first["supported"], "首窗口 supported 未包含版本 1"
                first["supported"] = [v for v in first["supported"] if v != 1]
            mutate_and_expect_invalid("nonupgradable_protection", mut)

        record("validate_invalid_nonupgradable_protection",
               check_validate_nonupgradable_protection)

        def check_validate_deadline():
            def mut(plan):
                found = False
                moved = None
                for win in plan["windows"]:
                    for idx, upg in enumerate(win["upgrades"]):
                        if upg.get("client") == "c3":
                            moved = win["upgrades"].pop(idx)
                            found = True
                            break
                    if found:
                        break
                assert found, "主计划中未找到 c3 的升级记录"
                plan["windows"][-1]["upgrades"].append(moved)
                plan["windows"][-1]["upgrades"].sort(key=lambda u: u["client"])
            mutate_and_expect_invalid("deadline", mut)

        record("validate_invalid_deadline", check_validate_deadline)

        def check_validate_retired_quiet():
            def mut(plan):
                retired_index = None
                retired_version = None
                for i, win in enumerate(plan["windows"]):
                    if win.get("retired"):
                        retired_index = i
                        retired_version = win["retired"][0]
                        break
                if retired_index is not None and retired_index >= 1:
                    win_now = plan["windows"][retired_index]
                    win_prev = plan["windows"][retired_index - 1]
                    win_now["retired"] = [
                        v for v in win_now["retired"] if v != retired_version
                    ]
                    if retired_version not in win_prev["retired"]:
                        win_prev["retired"].append(retired_version)
                else:
                    first = plan["windows"][0]
                    if 2 not in first["retired"]:
                        first["retired"].append(2)
            mutate_and_expect_invalid("retired_quiet", mut)

        record("validate_invalid_retired", check_validate_retired_quiet)

        # 8. 错误输入时 plan 的退出码、错误码前缀与不写输出
        def run_plan_error_case(tag, fleet_obj, protocols_obj, policy_obj,
                                expected_prefix, preexisting_out=None):
            f_path = temp / f"fleet_{tag}.json"
            p_path = temp / f"protocols_{tag}.json"
            pol_path = temp / f"policy_{tag}.json"
            out_path = temp / f"plan_{tag}_out.json"
            write_json(f_path, fleet_obj)
            write_json(p_path, protocols_obj)
            write_json(pol_path, policy_obj)
            if preexisting_out is not None:
                out_path.write_bytes(preexisting_out)
            elif out_path.exists():
                out_path.unlink()

            result = run_proto([
                "plan",
                "--fleet", str(f_path),
                "--protocols", str(p_path),
                "--policy", str(pol_path),
                "--out", str(out_path),
            ])
            assert result.returncode == 2, (
                f"{tag}: 期望退出码 2，实际 {result.returncode}, "
                f"stdout={result.stdout[-500:]}, stderr={result.stderr[-1000:]}"
            )
            _combined = (result.stdout or "") + "\n" + (result.stderr or "")
            assert expected_prefix in _combined, (
                f"{tag}: 输出缺少 {expected_prefix}，stdout={result.stdout[-500:]!r}, "
                f"stderr={result.stderr[-1000:]!r}"
            )
            if preexisting_out is not None:
                assert out_path.exists(), f"{tag}: 原有 out 文件被删除"
                assert out_path.read_bytes() == preexisting_out, (
                    f"{tag}: 失败时改写了原有 out 文件"
                )
            else:
                assert not out_path.exists(), (
                    f"{tag}: plan 失败时仍创建了 out 文件"
                )

        def check_infeasible_deadline():
            bad_fleet = copy.deepcopy(fleet)
            for client in bad_fleet["clients"]:
                if client["id"] == "c1":
                    client["deadline_window"] = 1
            run_plan_error_case(
                "infeasible_deadline",
                bad_fleet, protocols, policy,
                "INFEASIBLE_PLAN:"
            )

        record("plan_error_infeasible_deadline", check_infeasible_deadline)

        def check_unknown_initial_version():
            bad_fleet = copy.deepcopy(fleet)
            for client in bad_fleet["clients"]:
                if client["id"] == "c1":
                    client["version"] = 99
            run_plan_error_case(
                "unknown_initial_version",
                bad_fleet, protocols, policy,
                "UNKNOWN_VERSION:"
            )

        record("plan_error_unknown_initial_version", check_unknown_initial_version)

        def check_unknown_target_version():
            bad_policy = copy.deepcopy(policy)
            bad_policy["target_version"] = 99
            run_plan_error_case(
                "unknown_target_version",
                fleet, protocols, bad_policy,
                "UNKNOWN_VERSION:"
            )

        record("plan_error_unknown_target_version", check_unknown_target_version)

        def check_unreachable_client():
            bad_protocols = copy.deepcopy(protocols)
            for item in bad_protocols["versions"]:
                if item["version"] == 2:
                    item["upgrade_to"] = []
            run_plan_error_case(
                "unreachable_client",
                fleet, bad_protocols, policy,
                "UNREACHABLE_CLIENT:"
            )

        record("plan_error_unreachable_client", check_unreachable_client)

        def check_infeasible_capacity():
            bad_policy = copy.deepcopy(policy)
            bad_policy["max_upgrades_per_window"] = 1
            bad_fleet = {
                "clients": [
                    {"id": "x1", "version": 2, "upgradable": True,
                     "deadline_window": 1},
                    {"id": "x2", "version": 2, "upgradable": True,
                     "deadline_window": 1},
                    {"id": "x3", "version": 1, "upgradable": False,
                     "deadline_window": 4},
                ]
            }
            run_plan_error_case(
                "infeasible_capacity",
                bad_fleet, protocols, bad_policy,
                "INFEASIBLE_PLAN:"
            )

        record("plan_error_infeasible_capacity", check_infeasible_capacity)

        def check_empty_clients():
            bad_fleet = {"clients": []}
            run_plan_error_case(
                "empty_clients",
                bad_fleet, protocols, policy,
                "INVALID_INPUT:"
            )

        record("plan_error_empty_clients", check_empty_clients)

        def check_invalid_field():
            bad_fleet = copy.deepcopy(fleet)
            bad_fleet["clients"][0]["id"] = ""
            run_plan_error_case(
                "invalid_field",
                bad_fleet, protocols, policy,
                "INVALID_INPUT:"
            )

        record("plan_error_invalid_field", check_invalid_field)

        def check_failure_preserves_existing_out():
            bad_fleet = copy.deepcopy(fleet)
            for client in bad_fleet["clients"]:
                if client["id"] == "c1":
                    client["deadline_window"] = 1
            sentinel = b"SENTINEL-OUTPUT-MUST-NOT-CHANGE"
            run_plan_error_case(
                "preserve_existing_out",
                bad_fleet, protocols, policy,
                "INFEASIBLE_PLAN:",
                preexisting_out=sentinel
            )

        record("plan_failure_preserves_existing_out",
               check_failure_preserves_existing_out)

        # 9. 计算每个窗口之后的期望客户端版本
        def expected_versions_after_windows():
            plan = require_main_plan()
            cur = {c["id"]: c["version"] for c in fleet["clients"]}
            result = []
            for win in plan["windows"]:
                for upg in win["upgrades"]:
                    cur[upg["client"]] = upg["to"]
                result.append(dict(cur))
            return result

        def event_applied_clients(applied):
            assert isinstance(applied, list), "event.applied_upgrades 必须是数组"
            cids = []
            for item in applied:
                if isinstance(item, dict):
                    cid = item.get("client")
                    assert isinstance(cid, str), (
                        f"applied_upgrades 对象缺少 client: {item!r}"
                    )
                    cids.append(cid)
                elif isinstance(item, str):
                    cids.append(item)
                else:
                    raise AssertionError(
                        f"applied_upgrades 项类型非法: {item!r}"
                    )
            return cids

        # 10. 顺序 rollout 1..4
        def check_rollout_sequential():
            plan = require_main_plan()
            plan_path = ctx["main_plan_path"]
            state_path = temp / "rollout_state.json"
            expected_versions = expected_versions_after_windows()
            event_objs = []
            state_snapshots = []

            previous_state_bytes = None
            for window_no in range(1, policy["windows"] + 1):
                event_path = temp / f"event_w{window_no}.json"
                result = run_proto([
                    "rollout",
                    "--plan", str(plan_path),
                    "--state", str(state_path),
                    "--window", str(window_no),
                    "--out", str(event_path),
                ])
                assert result.returncode == 0, (
                    f"rollout window {window_no} 失败，rc={result.returncode}, "
                    f"stdout={result.stdout[-500:]}, stderr={result.stderr[-1000:]}"
                )
                assert event_path.is_file(), (
                    f"rollout window {window_no} 未创建 event 文件"
                )
                assert state_path.is_file() and state_path.stat().st_size > 0, (
                    f"rollout window {window_no} 后状态文件不存在或为空"
                )

                try:
                    event_obj = json.loads(event_path.read_text(encoding="utf-8"))
                except Exception as exc:
                    raise AssertionError(
                        f"window {window_no} event 不是合法 JSON: {exc}"
                    )
                assert isinstance(event_obj, dict), "event 顶层必须为对象"
                for key in (
                    "window", "applied_upgrades", "versions_after",
                    "supported", "status"
                ):
                    assert key in event_obj, (
                        f"window {window_no} event 缺少字段 {key}"
                    )
                assert event_obj["window"] == window_no, (
                    f"event.window 应为 {window_no}，实际 {event_obj['window']}"
                )

                expected_status = (
                    "COMPLETE"
                    if window_no == policy["windows"]
                    else "RUNNING"
                )
                assert event_obj["status"] == expected_status, (
                    f"window {window_no} status 应为 {expected_status}，"
                    f"实际 {event_obj['status']}"
                )

                assert event_obj["versions_after"] == expected_versions[window_no - 1], (
                    f"window {window_no} versions_after 与 plan 重放结果不一致: "
                    f"{event_obj['versions_after']} != {expected_versions[window_no - 1]}"
                )

                plan_win = plan["windows"][window_no - 1]
                assert isinstance(event_obj["supported"], list), (
                    "event.supported 必须为数组"
                )
                assert sorted(event_obj["supported"]) == sorted(plan_win["supported"]), (
                    f"window {window_no} event.supported 与 plan 不一致"
                )

                applied_clients = event_applied_clients(
                    event_obj["applied_upgrades"]
                )
                expected_clients = [u["client"] for u in plan_win["upgrades"]]
                assert sorted(applied_clients) == sorted(expected_clients), (
                    f"window {window_no} applied_upgrades 客户端集合不一致: "
                    f"{applied_clients} != {expected_clients}"
                )

                state_bytes = state_path.read_bytes()
                if previous_state_bytes is not None:
                    assert state_bytes != previous_state_bytes, (
                        f"window {window_no} 执行后状态文件字节未变化"
                    )
                previous_state_bytes = state_bytes
                state_snapshots.append(state_bytes)
                event_objs.append(event_obj)

            ctx["rollout_state_path"] = state_path
            ctx["rollout_state_bytes"] = state_path.read_bytes()
            ctx["rollout_events"] = event_objs
            ctx["rollout_event_paths"] = [
                temp / f"event_w{i}.json"
                for i in range(1, policy["windows"] + 1)
            ]

        record("rollout_sequential", check_rollout_sequential)

        # 11. 重复执行已执行窗口的幂等性
        def check_rollout_idempotency():
            state_path = ctx.get("rollout_state_path")
            assert state_path is not None and state_path.is_file(), (
                "顺序 rollout 未产生可用状态文件"
            )
            events = ctx.get("rollout_events")
            assert events and len(events) >= 2, "缺少已记录的 window 2 event"

            before = state_path.read_bytes()
            replay_out = temp / "event_window2_replay.json"
            result = run_proto([
                "rollout",
                "--plan", str(ctx["main_plan_path"]),
                "--state", str(state_path),
                "--window", "2",
                "--out", str(replay_out),
            ])
            assert result.returncode == 0, (
                f"重复执行 window 2 失败，rc={result.returncode}, "
                f"stderr={result.stderr[-1000:]}"
            )
            assert replay_out.is_file(), "重复执行 window 2 未写出 event"
            replay_obj = json.loads(replay_out.read_text(encoding="utf-8"))
            assert replay_obj == events[1], (
                "重复执行 window 2 未返回已记录的原 event"
            )
            after = state_path.read_bytes()
            assert after == before, (
                "重复执行已执行窗口时状态文件字节发生变化"
            )

        record("rollout_idempotency", check_rollout_idempotency)

        # 12. 跳窗失败、不修改状态、无输出，并且之后可以恢复
        def check_rollout_skip_and_recovery():
            plan_path = ctx.get("main_plan_path")
            state_path = temp / "rollout_skip_state.json"
            w1_out = temp / "skip_state_w1.json"

            result = run_proto([
                "rollout",
                "--plan", str(plan_path),
                "--state", str(state_path),
                "--window", "1",
                "--out", str(w1_out),
            ])
            assert result.returncode == 0, (
                f"跳窗测试中 window 1 执行失败，rc={result.returncode}, "
                f"stderr={result.stderr[-1000:]}"
            )
            assert state_path.is_file(), "window 1 后状态文件不存在"
            before = state_path.read_bytes()

            skip_out = temp / "skip_window3_event.json"
            result = run_proto([
                "rollout",
                "--plan", str(plan_path),
                "--state", str(state_path),
                "--window", "3",
                "--out", str(skip_out),
            ])
            assert result.returncode != 0, (
                "仅执行 window 1 后直接执行 window 3 本应失败，但返回 0"
            )
            assert not skip_out.exists(), (
                "跳过窗口失败时仍创建了 event 输出"
            )
            assert state_path.read_bytes() == before, (
                "跳过窗口失败时修改了状态文件"
            )

            # 失败后应可继续按顺序恢复执行
            for window_no in (2, 3, 4):
                out_path = temp / f"recovery_w{window_no}.json"
                result = run_proto([
                    "rollout",
                    "--plan", str(plan_path),
                    "--state", str(state_path),
                    "--window", str(window_no),
                    "--out", str(out_path),
                ])
                assert result.returncode == 0, (
                    f"跳窗失败后恢复执行 window {window_no} 失败，"
                    f"rc={result.returncode}, stderr={result.stderr[-1000:]}"
                )
                assert out_path.is_file(), (
                    f"恢复执行 window {window_no} 未生成 event"
                )

            final_event = json.loads(
                (temp / "recovery_w4.json").read_text(encoding="utf-8")
            )
            assert final_event.get("status") == "COMPLETE", (
                "恢复执行至最后窗口后 event.status 不是 COMPLETE"
            )

        record("rollout_skip_and_recovery", check_rollout_skip_and_recovery)

    passed = len(failures) == 0
    print(json.dumps(
        {"pass": passed, "checks": checks, "failures": failures},
        ensure_ascii=False,
        separators=(",", ":")
    ))
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # 极端情况下也保证输出单行 JSON
        print(json.dumps(
            {
                "pass": False,
                "checks": [{"name": "unhandled_exception", "pass": False}],
                "failures": [f"unhandled_exception: {exc}"],
            },
            ensure_ascii=False,
            separators=(",", ":")
        ))
        sys.exit(1)
