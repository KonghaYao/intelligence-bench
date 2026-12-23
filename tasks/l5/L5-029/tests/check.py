import sys
import os
import json
import copy
import math
import subprocess
import tempfile
import importlib
from collections import Counter

CHECKS = []
FAILURES = []


def record(name, passed, error=None):
    CHECKS.append({"name": name, "pass": bool(passed)})
    if not passed:
        if error is None:
            error = "check failed"
        FAILURES.append(f"{name}: {error}")


def run_check(name, fn):
    try:
        fn()
        record(name, True)
    except Exception as e:
        record(name, False, f"{type(e).__name__}: {e}")


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def base_policy(**overrides):
    policy = {
        "budget_cents": 100000,
        "qa_budget_cents": 100000,
        "min_quality_score": 0.7,
        "fairness_max_share": 1.0,
        "qa_sample_rate": 0.001,
        "qa_required_domains": [],
        "qa_min_per_batch": 0,
    }
    policy.update(overrides)
    return policy


def make_annotator(
    ident,
    languages=None,
    domains=None,
    quality_score=0.9,
    cost_cents_per_task=10,
    max_tasks=20,
    open_tasks=0,
    active=True,
):
    return {
        "id": ident,
        "languages": ["en"] if languages is None else languages,
        "domains": ["news"] if domains is None else domains,
        "quality_score": quality_score,
        "cost_cents_per_task": cost_cents_per_task,
        "max_tasks": max_tasks,
        "open_tasks": open_tasks,
        "active": active,
    }


def make_reviewer(
    ident,
    languages=None,
    domains=None,
    quality_score=0.9,
    cost_cents_per_review=10,
    max_reviews=20,
    open_reviews=0,
    active=True,
):
    return {
        "id": ident,
        "languages": ["en"] if languages is None else languages,
        "domains": ["news"] if domains is None else domains,
        "quality_score": quality_score,
        "cost_cents_per_review": cost_cents_per_review,
        "max_reviews": max_reviews,
        "open_reviews": open_reviews,
        "active": active,
    }


def make_task(
    ident,
    language="en",
    domain="news",
    priority=1,
    requires_qa=False,
):
    return {
        "id": ident,
        "language": language,
        "domain": domain,
        "priority": priority,
        "requires_qa": requires_qa,
    }


def oracle_dispatch(annotators, qa_reviewers, tasks, policy):
    ann_load = {a["id"]: a["open_tasks"] for a in annotators}
    ann_new = {a["id"]: 0 for a in annotators}
    remaining = policy["budget_cents"]
    cap = max(1, math.floor(policy["fairness_max_share"] * len(tasks)))

    order = sorted(range(len(tasks)), key=lambda i: (tasks[i]["priority"], i))
    assignments_order = []
    unassigned = []

    for idx in order:
        task = tasks[idx]
        eligible = []
        for a in annotators:
            if not a["active"]:
                continue
            if task["language"] not in a["languages"]:
                continue
            if task["domain"] not in a["domains"]:
                continue
            if a["quality_score"] < policy["min_quality_score"]:
                continue
            if ann_load[a["id"]] >= a["max_tasks"]:
                continue
            eligible.append(a)

        if not eligible:
            unassigned.append({"task_id": task["id"], "reason": "no_eligible_annotator"})
            continue

        within_budget = [
            a for a in eligible if a["cost_cents_per_task"] <= remaining
        ]
        if not within_budget:
            unassigned.append({"task_id": task["id"], "reason": "budget_exhausted"})
            continue

        within_cap = [
            a for a in within_budget if ann_new[a["id"]] < cap
        ]
        if not within_cap:
            unassigned.append({"task_id": task["id"], "reason": "fairness_limit"})
            continue

        selected = min(
            within_cap,
            key=lambda a: (
                ann_load[a["id"]],
                -a["quality_score"],
                a["cost_cents_per_task"],
                a["id"],
            ),
        )
        cost = selected["cost_cents_per_task"]
        remaining -= cost
        ann_load[selected["id"]] += 1
        ann_new[selected["id"]] += 1
        assignments_order.append(
            {
                "_index": idx,
                "task_id": task["id"],
                "annotator_id": selected["id"],
                "cost_cents": cost,
            }
        )

    assigned_in_input_order = sorted(assignments_order, key=lambda x: x["_index"])
    divisor = math.ceil(1.0 / policy["qa_sample_rate"])
    qa_indices = set()

    for seq, assignment in enumerate(assigned_in_input_order, start=1):
        idx = assignment["_index"]
        task = tasks[idx]
        if (
            task["requires_qa"]
            or task["domain"] in policy["qa_required_domains"]
            or seq % divisor == 0
        ):
            qa_indices.add(idx)

    min_required = policy["qa_min_per_batch"]
    if assigned_in_input_order and len(qa_indices) < min_required:
        for assignment in assigned_in_input_order:
            if len(qa_indices) >= min_required:
                break
            idx = assignment["_index"]
            if idx not in qa_indices:
                qa_indices.add(idx)

    reviewer_load = {r["id"]: r["open_reviews"] for r in qa_reviewers}
    reviewer_new = {r["id"]: 0 for r in qa_reviewers}
    remaining_qa = policy["qa_budget_cents"]

    output_assignments = []
    qa_counts = Counter()

    for assignment in assignments_order:
        idx = assignment["_index"]
        task = tasks[idx]
        required = idx in qa_indices

        if not required:
            qa_obj = {
                "required": False,
                "status": "not_required",
                "reviewer_id": None,
                "cost_cents": None,
                "reason": None,
            }
        else:
            basic = []
            for r in qa_reviewers:
                if not r["active"]:
                    continue
                if task["language"] not in r["languages"]:
                    continue
                if task["domain"] not in r["domains"] and "*" not in r["domains"]:
                    continue
                if r["quality_score"] < policy["min_quality_score"]:
                    continue
                if reviewer_load[r["id"]] >= r["max_reviews"]:
                    continue
                basic.append(r)

            if not basic:
                qa_obj = {
                    "required": True,
                    "status": "unavailable",
                    "reviewer_id": None,
                    "cost_cents": None,
                    "reason": "no_qa_reviewer",
                }
            else:
                fit = [
                    r
                    for r in basic
                    if r["cost_cents_per_review"] <= remaining_qa
                ]
                if not fit:
                    qa_obj = {
                        "required": True,
                        "status": "unavailable",
                        "reviewer_id": None,
                        "cost_cents": None,
                        "reason": "qa_budget_exhausted",
                    }
                else:
                    selected = min(
                        fit,
                        key=lambda r: (
                            reviewer_load[r["id"]],
                            r["cost_cents_per_review"],
                            r["id"],
                        ),
                    )
                    qa_cost = selected["cost_cents_per_review"]
                    remaining_qa -= qa_cost
                    reviewer_load[selected["id"]] += 1
                    reviewer_new[selected["id"]] += 1
                    qa_counts[selected["id"]] += 1
                    qa_obj = {
                        "required": True,
                        "status": "assigned",
                        "reviewer_id": selected["id"],
                        "cost_cents": qa_cost,
                        "reason": None,
                    }

        output_assignments.append(
            {
                "task_id": assignment["task_id"],
                "annotator_id": assignment["annotator_id"],
                "cost_cents": assignment["cost_cents"],
                "qa": qa_obj,
            }
        )

    ann_counts = Counter(
        assignment["annotator_id"] for assignment in output_assignments
    )
    total_ann_cost = sum(a["cost_cents"] for a in output_assignments)
    total_qa_cost = sum(
        a["qa"]["cost_cents"]
        for a in output_assignments
        if a["qa"]["status"] == "assigned"
    )
    qa_assigned_count = sum(
        1 for a in output_assignments if a["qa"]["status"] == "assigned"
    )

    return {
        "assignments": output_assignments,
        "unassigned": unassigned,
        "summary": {
            "total_assignment_cost_cents": total_ann_cost,
            "total_qa_cost_cents": total_qa_cost,
            "annotator_counts": dict(ann_counts),
            "qa_counts": dict(qa_counts),
            "qa_assigned_count": qa_assigned_count,
        },
    }


def assert_plan_shape(plan):
    require(isinstance(plan, dict), "plan must be a dict")
    for key in ("assignments", "unassigned", "summary"):
        require(key in plan, f"missing top-level key {key}")

    require(isinstance(plan["assignments"], list), "assignments must be a list")
    require(isinstance(plan["unassigned"], list), "unassigned must be a list")
    require(isinstance(plan["summary"], dict), "summary must be a dict")

    for item in plan["assignments"]:
        require(isinstance(item, dict), "assignment item must be a dict")
        for key in ("task_id", "annotator_id", "cost_cents", "qa"):
            require(key in item, f"assignment missing key {key}")
        require(is_int(item["cost_cents"]), "assignment cost_cents must be int")
        require(item["cost_cents"] >= 0, "assignment cost_cents must be nonnegative")

        qa = item["qa"]
        require(isinstance(qa, dict), "qa must be a dict")
        for key in ("required", "status", "reviewer_id", "cost_cents", "reason"):
            require(key in qa, f"qa missing key {key}")
        require(isinstance(qa["required"], bool), "qa.required must be bool")
        require(
            qa["status"] in ("not_required", "assigned", "unavailable"),
            f"invalid qa.status {qa['status']}",
        )

        if not qa["required"]:
            require(qa["status"] == "not_required", "qa.required=false must be not_required")
            require(qa["reviewer_id"] is None, "not_required reviewer_id must be null")
            require(qa["cost_cents"] is None, "not_required cost_cents must be null")
            require(qa["reason"] is None, "not_required reason must be null")
        else:
            require(
                qa["status"] in ("assigned", "unavailable"),
                "required QA must be assigned or unavailable",
            )
            if qa["status"] == "assigned":
                require(isinstance(qa["reviewer_id"], str), "assigned reviewer_id must be str")
                require(is_int(qa["cost_cents"]), "assigned qa cost must be int")
                require(qa["cost_cents"] >= 0, "assigned qa cost must be nonnegative")
                require(qa["reason"] is None, "assigned qa reason must be null")
            else:
                require(qa["reviewer_id"] is None, "unavailable reviewer_id must be null")
                require(qa["cost_cents"] is None, "unavailable cost_cents must be null")
                require(
                    isinstance(qa["reason"], str) and qa["reason"],
                    "unavailable qa reason must be a nonempty string",
                )

    for item in plan["unassigned"]:
        require(isinstance(item, dict), "unassigned item must be a dict")
        require("task_id" in item and "reason" in item, "unassigned missing fields")
        require(
            item["reason"]
            in ("no_eligible_annotator", "budget_exhausted", "fairness_limit"),
            f"invalid unassigned reason {item['reason']}",
        )

    summary = plan["summary"]
    for key in (
        "total_assignment_cost_cents",
        "total_qa_cost_cents",
        "annotator_counts",
        "qa_counts",
        "qa_assigned_count",
    ):
        require(key in summary, f"summary missing {key}")

    for key in (
        "total_assignment_cost_cents",
        "total_qa_cost_cents",
        "qa_assigned_count",
    ):
        require(is_int(summary[key]), f"summary {key} must be int")
        require(summary[key] >= 0, f"summary {key} must be nonnegative")

    for key in ("annotator_counts", "qa_counts"):
        require(isinstance(summary[key], dict), f"summary {key} must be dict")
        for count in summary[key].values():
            require(is_int(count), f"summary {key} values must be int")
            require(count >= 0, f"summary {key} values must be nonnegative")

    assigned_qa = sum(
        1
        for item in plan["assignments"]
        if item["qa"]["status"] == "assigned"
    )
    require(
        summary["qa_assigned_count"] == assigned_qa,
        "qa_assigned_count does not match assignment QA statuses",
    )
    require(
        sum(summary["annotator_counts"].values()) == len(plan["assignments"]),
        "annotator_counts sum does not match assignment count",
    )
    require(
        sum(summary["qa_counts"].values()) == summary["qa_assigned_count"],
        "qa_counts sum does not match qa_assigned_count",
    )


def assert_count_map(actual, expected, allowed_ids, label):
    require(isinstance(actual, dict), f"{label} must be dict")
    allowed = set(allowed_ids)
    for key, value in actual.items():
        require(key in allowed, f"{label} contains unknown id {key}")
        require(is_int(value) and value >= 0, f"{label}[{key}] invalid")

    for ident in allowed:
        require(
            actual.get(ident, 0) == expected.get(ident, 0),
            f"{label}[{ident}] expected {expected.get(ident, 0)}, got {actual.get(ident, 0)}",
        )
    require(
        sum(actual.values()) == sum(expected.values()),
        f"{label} total count mismatch",
    )


def assert_plan_matches(plan, expected, annotator_ids, reviewer_ids):
    assert_plan_shape(plan)

    require(
        len(plan["assignments"]) == len(expected["assignments"]),
        "assignment count mismatch",
    )
    require(
        len(plan["unassigned"]) == len(expected["unassigned"]),
        "unassigned count mismatch",
    )

    for index, (actual, exp) in enumerate(
        zip(plan["assignments"], expected["assignments"])
    ):
        require(
            actual["task_id"] == exp["task_id"],
            f"assignment[{index}] task_id mismatch: {actual['task_id']} != {exp['task_id']}",
        )
        require(
            actual["annotator_id"] == exp["annotator_id"],
            f"assignment[{index}] annotator mismatch",
        )
        require(
            actual["cost_cents"] == exp["cost_cents"],
            f"assignment[{index}] annotation cost mismatch",
        )

        aqa = actual["qa"]
        eqa = exp["qa"]
        for field in ("required", "status", "reviewer_id", "cost_cents", "reason"):
            require(
                aqa[field] == eqa[field],
                f"assignment[{index}] qa.{field} mismatch: "
                f"{aqa[field]!r} != {eqa[field]!r}",
            )

    for index, (actual, exp) in enumerate(
        zip(plan["unassigned"], expected["unassigned"])
    ):
        require(actual["task_id"] == exp["task_id"], f"unassigned[{index}] task mismatch")
        require(actual["reason"] == exp["reason"], f"unassigned[{index}] reason mismatch")

    actual_summary = plan["summary"]
    expected_summary = expected["summary"]
    require(
        actual_summary["total_assignment_cost_cents"]
        == expected_summary["total_assignment_cost_cents"],
        "total_assignment_cost_cents mismatch",
    )
    require(
        actual_summary["total_qa_cost_cents"]
        == expected_summary["total_qa_cost_cents"],
        "total_qa_cost_cents mismatch",
    )
    require(
        actual_summary["qa_assigned_count"]
        == expected_summary["qa_assigned_count"],
        "qa_assigned_count mismatch",
    )

    assert_count_map(
        actual_summary["annotator_counts"],
        expected_summary["annotator_counts"],
        annotator_ids,
        "annotator_counts",
    )
    assert_count_map(
        actual_summary["qa_counts"],
        expected_summary["qa_counts"],
        reviewer_ids,
        "qa_counts",
    )


def write_json(path, value):
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False)


def write_fixture_case(directory, prefix, annotators, reviewers, tasks, policy):
    ann_path = os.path.join(directory, f"{prefix}_annotators.json")
    rev_path = os.path.join(directory, f"{prefix}_reviewers.json")
    task_path = os.path.join(directory, f"{prefix}_tasks.json")
    policy_path = os.path.join(directory, f"{prefix}_policy.json")
    write_json(ann_path, annotators)
    write_json(rev_path, reviewers)
    write_json(task_path, tasks)
    write_json(policy_path, policy)
    return ann_path, rev_path, task_path, policy_path


def validate_sample_plan(plan, annotators, reviewers, tasks, policy):
    assert_plan_shape(plan)

    ann_by_id = {a["id"]: a for a in annotators}
    rev_by_id = {r["id"]: r for r in reviewers}
    task_by_id = {t["id"]: t for t in tasks}

    all_output_ids = [
        item["task_id"] for item in plan["assignments"]
    ] + [
        item["task_id"] for item in plan["unassigned"]
    ]
    require(
        Counter(all_output_ids) == Counter(t["id"] for t in tasks),
        "output does not cover each input task exactly once",
    )

    rank = {}
    for position, index in enumerate(
        sorted(range(len(tasks)), key=lambda i: (tasks[i]["priority"], i))
    ):
        rank[tasks[index]["id"]] = position

    assignment_ranks = [rank[item["task_id"]] for item in plan["assignments"]]
    unassigned_ranks = [rank[item["task_id"]] for item in plan["unassigned"]]
    require(
        assignment_ranks == sorted(assignment_ranks),
        "assignments are not in task processing order",
    )
    require(
        unassigned_ranks == sorted(unassigned_ranks),
        "unassigned are not in task processing order",
    )

    ann_counts = Counter()
    qa_counts = Counter()
    total_ann_cost = 0
    total_qa_cost = 0
    cap = max(1, math.floor(policy["fairness_max_share"] * len(tasks)))

    for item in plan["assignments"]:
        task = task_by_id[item["task_id"]]
        annotator = ann_by_id[item["annotator_id"]]
        require(annotator["active"] is True, "inactive annotator assigned")
        require(task["language"] in annotator["languages"], "annotator language mismatch")
        require(task["domain"] in annotator["domains"], "annotator domain mismatch")
        require(
            annotator["quality_score"] >= policy["min_quality_score"],
            "annotator below min quality",
        )
        require(
            item["cost_cents"] == annotator["cost_cents_per_task"],
            "assignment cost does not match annotator cost",
        )
        ann_counts[annotator["id"]] += 1
        require(
            annotator["open_tasks"] + ann_counts[annotator["id"]]
            <= annotator["max_tasks"],
            "annotator capacity exceeded",
        )
        require(
            ann_counts[annotator["id"]] <= cap,
            "annotator fairness cap exceeded",
        )
        total_ann_cost += item["cost_cents"]

        qa = item["qa"]
        if qa["required"]:
            if qa["status"] == "assigned":
                reviewer = rev_by_id[qa["reviewer_id"]]
                require(reviewer["active"] is True, "inactive reviewer used")
                require(task["language"] in reviewer["languages"], "reviewer language mismatch")
                require(
                    task["domain"] in reviewer["domains"]
                    or "*" in reviewer["domains"],
                    "reviewer domain mismatch",
                )
                require(
                    reviewer["quality_score"] >= policy["min_quality_score"],
                    "reviewer below min quality",
                )
                require(
                    qa["cost_cents"] == reviewer["cost_cents_per_review"],
                    "QA cost does not match reviewer cost",
                )
                qa_counts[reviewer["id"]] += 1
                require(
                    reviewer["open_reviews"] + qa_counts[reviewer["id"]]
                    <= reviewer["max_reviews"],
                    "reviewer capacity exceeded",
                )
                total_qa_cost += qa["cost_cents"]

    require(
        total_ann_cost <= policy["budget_cents"],
        "annotation budget exceeded",
    )
    require(
        total_qa_cost <= policy["qa_budget_cents"],
        "QA budget exceeded",
    )
    require(
        plan["summary"]["total_assignment_cost_cents"] == total_ann_cost,
        "summary annotation cost incorrect",
    )
    require(
        plan["summary"]["total_qa_cost_cents"] == total_qa_cost,
        "summary QA cost incorrect",
    )
    assert_count_map(
        plan["summary"]["annotator_counts"],
        dict(ann_counts),
        [a["id"] for a in annotators],
        "annotator_counts",
    )
    assert_count_map(
        plan["summary"]["qa_counts"],
        dict(qa_counts),
        [r["id"] for r in reviewers],
        "qa_counts",
    )


def main():
    if len(sys.argv) < 2:
        result = {
            "pass": False,
            "checks": [{"name": "argument", "pass": False}],
            "failures": ["workspace directory argument is required"],
        }
        print(json.dumps(result, ensure_ascii=False))
        return 1

    workspace = os.path.abspath(sys.argv[1])
    sys.dont_write_bytecode = True
    if workspace not in sys.path:
        sys.path.insert(0, workspace)

    data_dir = os.path.join(workspace, "data")
    os.makedirs(data_dir, exist_ok=True)
    sample_inputs = {
        "annotators.json": [make_annotator("annotator-1", domains=["news"], cost_cents_per_task=1, max_tasks=20)],
        "qa_reviewers.json": [make_reviewer("reviewer-1", domains=["news"], cost_cents_per_review=1, max_reviews=20)],
        "tasks.json": [make_task("task-1", domain="news")],
        "policy.json": base_policy(),
    }
    for filename, payload in sample_inputs.items():
        path = os.path.join(data_dir, filename)
        if not os.path.isfile(path):
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)

    dispatch_fn = None
    import_error = None
    try:
        package = importlib.import_module("annotation_dispatch")
        dispatch_fn = getattr(package, "dispatch", None)
        require(callable(dispatch_fn), "annotation_dispatch.dispatch is not callable")
    except Exception as e:
        import_error = f"{type(e).__name__}: {e}"

    def check_import_export():
        require(import_error is None, f"package import failed: {import_error}")
        require(callable(dispatch_fn), "dispatch is not exported as callable")

    run_check("package_import_and_dispatch_export", check_import_export)

    def require_dispatch():
        require(callable(dispatch_fn), f"dispatch unavailable: {import_error}")
        return dispatch_fn

    def subprocess_env():
        env = os.environ.copy()
        env["PYTHONPATH"] = workspace
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def run_cli(args, timeout=30):
        cmd = [sys.executable, "-m", "annotation_dispatch.cli"] + args
        return subprocess.run(
            cmd,
            cwd=workspace,
            env=subprocess_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )

    def check_deliverables():
        require(os.path.isdir(os.path.join(workspace, "annotation_dispatch")),
                "annotation_dispatch directory missing")
        require(os.path.isfile(os.path.join(workspace, "annotation_dispatch", "__init__.py")),
                "__init__.py missing")
        require(os.path.isfile(os.path.join(workspace, "annotation_dispatch", "cli.py")),
                "cli.py missing")
        require(os.path.isfile(os.path.join(workspace, "tests", "test_dispatch.py")),
                "tests/test_dispatch.py missing")
        require(os.path.isfile(os.path.join(workspace, "README.md")),
                "README.md missing")

    run_check("required_deliverables_exist", check_deliverables)

    def check_cli_sample_and_determinism():
        require_dispatch()
        ann_path = os.path.join(workspace, "data", "annotators.json")
        rev_path = os.path.join(workspace, "data", "qa_reviewers.json")
        task_path = os.path.join(workspace, "data", "tasks.json")
        policy_path = os.path.join(workspace, "data", "policy.json")
        for path in (ann_path, rev_path, task_path, policy_path):
            require(os.path.isfile(path), f"missing sample input {path}")

        with open(ann_path, encoding="utf-8") as f:
            annotators = json.load(f)
        with open(rev_path, encoding="utf-8") as f:
            reviewers = json.load(f)
        with open(task_path, encoding="utf-8") as f:
            tasks = json.load(f)
        with open(policy_path, encoding="utf-8") as f:
            policy = json.load(f)

        with tempfile.TemporaryDirectory() as tmp:
            out1 = os.path.join(tmp, "plan1.json")
            out2 = os.path.join(tmp, "plan2.json")

            common = [
                "dispatch",
                "--annotators", "data/annotators.json",
                "--qa-reviewers", "data/qa_reviewers.json",
                "--tasks", "data/tasks.json",
                "--policy", "data/policy.json",
            ]
            result1 = run_cli(common + ["--out", out1])
            require(
                result1.returncode == 0,
                f"CLI first run failed with {result1.returncode}: {result1.stderr}",
            )
            result2 = run_cli(common + ["--out", out2])
            require(
                result2.returncode == 0,
                f"CLI second run failed with {result2.returncode}: {result2.stderr}",
            )
            require(os.path.isfile(out1), "CLI did not create output 1")
            require(os.path.isfile(out2), "CLI did not create output 2")

            with open(out1, "rb") as f:
                bytes1 = f.read()
            with open(out2, "rb") as f:
                bytes2 = f.read()
            require(bytes1 == bytes2, "two identical CLI runs are not byte-identical")

            plan = json.loads(bytes1.decode("utf-8"))
            validate_sample_plan(plan, annotators, reviewers, tasks, policy)

            api_plan = require_dispatch()(
                copy.deepcopy(annotators),
                copy.deepcopy(reviewers),
                copy.deepcopy(tasks),
                copy.deepcopy(policy),
            )
            require(
                api_plan == plan,
                "API dispatch result differs from CLI output on supplied data",
            )

    run_check("sample_cli_structure_budget_and_determinism", check_cli_sample_and_determinism)

    def check_selection_rules():
        annotators = [
            make_annotator("ho", quality_score=0.99, cost_cents_per_task=1, open_tasks=2),
            make_annotator("best", quality_score=0.9, cost_cents_per_task=10),
            make_annotator("c2", quality_score=0.8, cost_cents_per_task=5),
            make_annotator("c1", quality_score=0.8, cost_cents_per_task=5),
            make_annotator("costly", quality_score=0.8, cost_cents_per_task=9),
            make_annotator("lowq", quality_score=0.5, cost_cents_per_task=0),
            make_annotator("inactive", quality_score=1.0, cost_cents_per_task=0, active=False),
        ]
        tasks = [
            make_task("t6", priority=2),
            make_task("t1", priority=1),
            make_task("t2", priority=1),
            make_task("t3", priority=1),
            make_task("t4", priority=1),
            make_task("t5", priority=1),
        ]
        policy = base_policy(min_quality_score=0.6, budget_cents=10000)
        expected = oracle_dispatch(annotators, [], tasks, policy)
        actual = require_dispatch()(annotators, [], tasks, policy)
        assert_plan_matches(
            actual,
            expected,
            [a["id"] for a in annotators],
            [],
        )
        require(
            [x["task_id"] for x in actual["assignments"]]
            == ["t1", "t2", "t3", "t4", "t5", "t6"],
            "priority processing order not respected",
        )
        require(
            [x["annotator_id"] for x in actual["assignments"]]
            == ["best", "c1", "c2", "costly", "best", "c1"],
            "selection did not follow load/quality/cost/id ordering",
        )

    run_check("eligibility_load_quality_cost_id_selection", check_selection_rules)

    def check_eligibility_reasons():
        annotators = [
            make_annotator("normal"),
            make_annotator("lowq", domains=["restricted"], quality_score=0.5),
            make_annotator("inactive", domains=["inactiveonly"], active=False),
            make_annotator("capguy", domains=["cap"], max_tasks=1, open_tasks=0),
        ]
        tasks = [
            make_task("ok"),
            make_task("wrong_lang", language="fr"),
            make_task("wrong_domain", domain="sports"),
            make_task("lowq_only", domain="restricted"),
            make_task("inactive_only", domain="inactiveonly"),
            make_task("cap1", domain="cap"),
            make_task("cap2", domain="cap"),
        ]
        policy = base_policy(min_quality_score=0.7, budget_cents=10000)
        expected = oracle_dispatch(annotators, [], tasks, policy)
        actual = require_dispatch()(annotators, [], tasks, policy)
        assert_plan_matches(
            actual,
            expected,
            [a["id"] for a in annotators],
            [],
        )
        reasons = {item["task_id"]: item["reason"] for item in actual["unassigned"]}
        for task_id in (
            "wrong_lang",
            "wrong_domain",
            "lowq_only",
            "inactive_only",
            "cap2",
        ):
            require(
                reasons.get(task_id) == "no_eligible_annotator",
                f"{task_id} should be no_eligible_annotator, got {reasons.get(task_id)}",
            )

    run_check("qualification_language_domain_quality_capacity_reasons", check_eligibility_reasons)

    def check_budget_reason():
        annotators = [
            make_annotator("a1", quality_score=0.9, cost_cents_per_task=60),
            make_annotator("a2", quality_score=0.8, cost_cents_per_task=60),
        ]
        tasks = [make_task("t1"), make_task("t2"), make_task("t3")]
        policy = base_policy(
            budget_cents=100,
            fairness_max_share=1.0,
            min_quality_score=0.7,
        )
        expected = oracle_dispatch(annotators, [], tasks, policy)
        actual = require_dispatch()(annotators, [], tasks, policy)
        assert_plan_matches(
            actual,
            expected,
            [a["id"] for a in annotators],
            [],
        )
        require(
            actual["summary"]["total_assignment_cost_cents"] == 60,
            "summary annotation cost should be 60",
        )
        require(
            [u["reason"] for u in actual["unassigned"]]
            == ["budget_exhausted", "budget_exhausted"],
            "budget exhaustion reasons incorrect",
        )

    run_check("budget_exhausted_reason_and_summary", check_budget_reason)

    def check_fairness_limit():
        annotators = [
            make_annotator("a", quality_score=0.9, cost_cents_per_task=1),
            make_annotator("b", quality_score=0.8, cost_cents_per_task=1),
        ]
        tasks = [make_task("t1"), make_task("t2"), make_task("t3"), make_task("t4")]
        policy = base_policy(
            budget_cents=1000,
            fairness_max_share=0.25,
            min_quality_score=0.7,
        )
        expected = oracle_dispatch(annotators, [], tasks, policy)
        actual = require_dispatch()(annotators, [], tasks, policy)
        assert_plan_matches(
            actual,
            expected,
            [a["id"] for a in annotators],
            [],
        )
        require(
            actual["summary"]["annotator_counts"].get("a", 0) == 1,
            "a should receive exactly one task under cap=1",
        )
        require(
            actual["summary"]["annotator_counts"].get("b", 0) == 1,
            "b should receive exactly one task under cap=1",
        )
        require(
            [u["reason"] for u in actual["unassigned"]]
            == ["fairness_limit", "fairness_limit"],
            "fairness limit reasons incorrect",
        )

    run_check("fairness_cap_and_limit_reason", check_fairness_limit)

    def check_budget_precedes_fairness():
        annotators = [
            make_annotator("a", quality_score=0.9, cost_cents_per_task=60),
            make_annotator("b", quality_score=0.8, cost_cents_per_task=60),
        ]
        tasks = [make_task("t1"), make_task("t2"), make_task("t3")]
        policy = base_policy(
            budget_cents=60,
            fairness_max_share=0.25,
            min_quality_score=0.7,
        )
        expected = oracle_dispatch(annotators, [], tasks, policy)
        actual = require_dispatch()(annotators, [], tasks, policy)
        assert_plan_matches(
            actual,
            expected,
            [a["id"] for a in annotators],
            [],
        )
        require(
            [u["reason"] for u in actual["unassigned"]]
            == ["budget_exhausted", "budget_exhausted"],
            "budget exhaustion must be classified before fairness limit",
        )

    run_check("budget_reason_precedes_fairness_reason", check_budget_precedes_fairness)

    def check_qa_trigger_types():
        annotators = [make_annotator("a", domains=["news", "sensitive"], cost_cents_per_task=1, max_tasks=20)]
        reviewers = [make_reviewer("r", domains=["news", "sensitive"], cost_cents_per_review=1, max_reviews=20)]
        tasks = [
            make_task("t1"),
            make_task("t2"),
            make_task("t3", domain="sensitive"),
            make_task("t4", requires_qa=True),
            make_task("t5"),
            make_task("t6"),
        ]
        policy = base_policy(
            budget_cents=1000,
            qa_budget_cents=1000,
            fairness_max_share=1.0,
            qa_sample_rate=0.5,
            qa_required_domains=["sensitive"],
            qa_min_per_batch=0,
        )
        expected = oracle_dispatch(annotators, reviewers, tasks, policy)
        actual = require_dispatch()(annotators, reviewers, tasks, policy)
        assert_plan_matches(
            actual,
            expected,
            [a["id"] for a in annotators],
            [r["id"] for r in reviewers],
        )
        required_values = [
            item["qa"]["required"] for item in actual["assignments"]
        ]
        require(
            required_values == [False, True, True, True, False, True],
            f"QA triggers incorrect: {required_values}",
        )
        for item in actual["assignments"]:
            if item["qa"]["required"]:
                require(item["qa"]["status"] == "assigned", "required QA should be assigned")
            else:
                require(
                    item["qa"]["status"] == "not_required",
                    "non-triggered QA should be not_required",
                )

    run_check("qa_trigger_requires_domain_periodic", check_qa_trigger_types)

    def check_qa_sampling_uses_assigned_sequence():
        annotators = [make_annotator("a", cost_cents_per_task=1, max_tasks=20)]
        reviewers = [make_reviewer("r", cost_cents_per_review=1, max_reviews=20)]
        tasks = [
            make_task("t1"),
            make_task("t2", language="zz"),
            make_task("t3"),
            make_task("t4"),
        ]
        policy = base_policy(
            qa_sample_rate=0.5,
            qa_min_per_batch=0,
            qa_required_domains=[],
            fairness_max_share=1.0,
        )
        expected = oracle_dispatch(annotators, reviewers, tasks, policy)
        actual = require_dispatch()(annotators, reviewers, tasks, policy)
        assert_plan_matches(
            actual,
            expected,
            [a["id"] for a in annotators],
            [r["id"] for r in reviewers],
        )
        required_by_id = {
            item["task_id"]: item["qa"]["required"]
            for item in actual["assignments"]
        }
        require(required_by_id["t1"] is False, "assigned task 1 should not be sampled")
        require(required_by_id["t3"] is True, "second assigned task should be sampled")
        require(required_by_id["t4"] is False, "third assigned task should not be sampled")

    run_check("qa_sampling_sequence_excludes_unassigned_tasks", check_qa_sampling_uses_assigned_sequence)

    def check_qa_min_batch_fill():
        annotators = [make_annotator("a", cost_cents_per_task=1, max_tasks=20)]
        reviewers = [make_reviewer("r", cost_cents_per_review=1, max_reviews=20)]
        tasks = [
            make_task("t1"),
            make_task("t2"),
            make_task("t3"),
            make_task("t4", requires_qa=True),
            make_task("t5"),
        ]
        policy = base_policy(
            qa_sample_rate=0.001,
            qa_required_domains=[],
            qa_min_per_batch=3,
            fairness_max_share=1.0,
        )
        expected = oracle_dispatch(annotators, reviewers, tasks, policy)
        actual = require_dispatch()(annotators, reviewers, tasks, policy)
        assert_plan_matches(
            actual,
            expected,
            [a["id"] for a in annotators],
            [r["id"] for r in reviewers],
        )
        required_by_id = {
            item["task_id"]: item["qa"]["required"]
            for item in actual["assignments"]
        }
        require(
            required_by_id
            == {"t1": True, "t2": True, "t3": False, "t4": True, "t5": False},
            f"qa_min_per_batch補足 incorrect: {required_by_id}",
        )

    run_check("qa_min_per_batch_earliest_unhit_fill", check_qa_min_batch_fill)

    def check_qa_no_reviewer_filters():
        annotators = [make_annotator("a", cost_cents_per_task=1, max_tasks=20)]
        reviewers = [
            make_reviewer("lowq", quality_score=0.5),
            make_reviewer("wronglang", languages=["es"]),
            make_reviewer("wrongdomain", domains=["sports"]),
            make_reviewer("inactive", active=False),
            make_reviewer("full", max_reviews=1, open_reviews=1),
        ]
        tasks = [make_task("t1", requires_qa=True)]
        policy = base_policy(
            min_quality_score=0.7,
            qa_budget_cents=1000,
            qa_min_per_batch=0,
        )
        expected = oracle_dispatch(annotators, reviewers, tasks, policy)
        actual = require_dispatch()(annotators, reviewers, tasks, policy)
        assert_plan_matches(
            actual,
            expected,
            [a["id"] for a in annotators],
            [r["id"] for r in reviewers],
        )
        qa = actual["assignments"][0]["qa"]
        require(qa["status"] == "unavailable", "QA should be unavailable")
        require(qa["reason"] == "no_qa_reviewer", "reason should be no_qa_reviewer")

    run_check("qa_unavailable_quality_language_domain_active_capacity", check_qa_no_reviewer_filters)

    def check_qa_budget_exhausted_direct():
        annotators = [make_annotator("a", cost_cents_per_task=1, max_tasks=20)]
        reviewers = [make_reviewer("r", cost_cents_per_review=20)]
        tasks = [make_task("t1", requires_qa=True)]
        policy = base_policy(qa_budget_cents=10, qa_min_per_batch=0)
        expected = oracle_dispatch(annotators, reviewers, tasks, policy)
        actual = require_dispatch()(annotators, reviewers, tasks, policy)
        assert_plan_matches(
            actual,
            expected,
            [a["id"] for a in annotators],
            [r["id"] for r in reviewers],
        )
        qa = actual["assignments"][0]["qa"]
        require(qa["status"] == "unavailable", "QA should be unavailable")
        require(qa["reason"] == "qa_budget_exhausted",
                "reason should be qa_budget_exhausted")

    run_check("qa_budget_exhausted_reason", check_qa_budget_exhausted_direct)

    def check_qa_selection_accounting_and_wildcard():
        annotators = [make_annotator("a", domains=["news", "rare"], cost_cents_per_task=1, max_tasks=20)]
        reviewers = [
            make_reviewer("a", domains=["news"], cost_cents_per_review=20),
            make_reviewer("b", domains=["news"], cost_cents_per_review=10),
            make_reviewer("c", domains=["news"], cost_cents_per_review=10, quality_score=0.8),
            make_reviewer("w", domains=["*"], cost_cents_per_review=100, open_reviews=5),
            make_reviewer("lowq", domains=["*"], quality_score=0.5, cost_cents_per_review=1),
            make_reviewer("wronglang", languages=["es"], domains=["*"],
                          cost_cents_per_review=1),
            make_reviewer("inactive", domains=["*"], active=False,
                          cost_cents_per_review=1),
            make_reviewer("full", domains=["*"], max_reviews=1, open_reviews=1,
                          cost_cents_per_review=1),
        ]
        tasks = [
            make_task("t1", requires_qa=True),
            make_task("t2", requires_qa=True),
            make_task("t3", domain="rare", requires_qa=True),
            make_task("t4", requires_qa=True),
        ]
        policy = base_policy(
            qa_budget_cents=200,
            min_quality_score=0.7,
            qa_min_per_batch=0,
            qa_required_domains=[],
        )
        expected = oracle_dispatch(annotators, reviewers, tasks, policy)
        actual = require_dispatch()(annotators, reviewers, tasks, policy)
        assert_plan_matches(
            actual,
            expected,
            [a["id"] for a in annotators],
            [r["id"] for r in reviewers],
        )
        selected = [
            item["qa"]["reviewer_id"] for item in actual["assignments"]
        ]
        require(selected == ["b", "c", "w", "a"],
                f"QA selection order incorrect: {selected}")
        require(
            actual["summary"]["total_qa_cost_cents"] == 140,
            "total QA cost should be 140",
        )
        require(
            actual["summary"]["qa_assigned_count"] == 4,
            "qa_assigned_count should be 4",
        )
        require(
            actual["summary"]["qa_counts"].get("b", 0) == 1
            and actual["summary"]["qa_counts"].get("c", 0) == 1
            and actual["summary"]["qa_counts"].get("w", 0) == 1
            and actual["summary"]["qa_counts"].get("a", 0) == 1,
            "QA counts incorrect",
        )

    run_check("qa_selection_load_cost_id_wildcard_and_accounting",
              check_qa_selection_accounting_and_wildcard)

    def check_qa_sequential_budget_exhaustion():
        annotators = [make_annotator("a", cost_cents_per_task=1, max_tasks=20)]
        reviewers = [make_reviewer("r", cost_cents_per_review=15)]
        tasks = [
            make_task("t1", requires_qa=True),
            make_task("t2", requires_qa=True),
        ]
        policy = base_policy(qa_budget_cents=20, qa_min_per_batch=0)
        expected = oracle_dispatch(annotators, reviewers, tasks, policy)
        actual = require_dispatch()(annotators, reviewers, tasks, policy)
        assert_plan_matches(
            actual,
            expected,
            [a["id"] for a in annotators],
            [r["id"] for r in reviewers],
        )
        require(
            actual["assignments"][0]["qa"]["status"] == "assigned",
            "first QA should be assigned",
        )
        require(
            actual["assignments"][1]["qa"]["status"] == "unavailable"
            and actual["assignments"][1]["qa"]["reason"] == "qa_budget_exhausted",
            "second QA should fail with qa_budget_exhausted",
        )
        require(
            actual["summary"]["total_qa_cost_cents"] == 15,
            "total QA cost should remain 15",
        )

    run_check("qa_sequential_budget_exhaustion", check_qa_sequential_budget_exhaustion)

    def check_immutability_and_determinism():
        fn = require_dispatch()
        annotators = [make_annotator("a", cost_cents_per_task=1, max_tasks=20)]
        reviewers = [make_reviewer("r", cost_cents_per_review=1, max_reviews=20)]
        tasks = [
            make_task("t1"),
            make_task("t2", requires_qa=True),
            make_task("t3", domain="sensitive"),
        ]
        policy = base_policy(
            qa_sample_rate=0.5,
            qa_required_domains=["sensitive"],
            qa_min_per_batch=1,
        )
        ann_before = copy.deepcopy(annotators)
        rev_before = copy.deepcopy(reviewers)
        task_before = copy.deepcopy(tasks)
        policy_before = copy.deepcopy(policy)

        result1 = fn(annotators, reviewers, tasks, policy)
        result2 = fn(annotators, reviewers, tasks, policy)

        require(result1 == result2, "repeated dispatch calls differ")
        require(annotators == ann_before, "annotators input was modified")
        require(reviewers == rev_before, "qa_reviewers input was modified")
        require(tasks == task_before, "tasks input was modified")
        require(policy == policy_before, "policy input was modified")
        json.dumps(result1)
        assert_plan_shape(result1)

    run_check("input_immutability_and_repeated_call_determinism",
              check_immutability_and_determinism)

    def base_valid_validation_case():
        annotators = [make_annotator("a", max_tasks=5, cost_cents_per_task=1)]
        reviewers = [make_reviewer("r", max_reviews=5, cost_cents_per_review=1)]
        tasks = [make_task("t1")]
        policy = base_policy(qa_sample_rate=0.5, qa_min_per_batch=0)
        return annotators, reviewers, tasks, policy

    def make_invalid_cases():
        cases = []

        def add(name, mutator):
            ann, rev, tasks, policy = base_valid_validation_case()
            mutator(ann, rev, tasks, policy)
            cases.append((name, ann, rev, tasks, policy))

        add("negative_annotator_cost",
            lambda a, r, t, p: a[0].__setitem__("cost_cents_per_task", -1))
        add("zero_annotator_capacity",
            lambda a, r, t, p: a[0].__setitem__("max_tasks", 0))
        add("annotator_quality_high",
            lambda a, r, t, p: a[0].__setitem__("quality_score", 1.2))
        add("negative_reviewer_cost",
            lambda a, r, t, p: r[0].__setitem__("cost_cents_per_review", -1))
        add("zero_reviewer_capacity",
            lambda a, r, t, p: r[0].__setitem__("max_reviews", 0))
        add("reviewer_quality_low",
            lambda a, r, t, p: r[0].__setitem__("quality_score", -0.1))
        add("negative_budget",
            lambda a, r, t, p: p.__setitem__("budget_cents", -1))
        add("fairness_zero",
            lambda a, r, t, p: p.__setitem__("fairness_max_share", 0))
        add("fairness_above_one",
            lambda a, r, t, p: p.__setitem__("fairness_max_share", 1.1))
        add("qa_sample_rate_zero",
            lambda a, r, t, p: p.__setitem__("qa_sample_rate", 0))
        add("qa_sample_rate_above_one",
            lambda a, r, t, p: p.__setitem__("qa_sample_rate", 1.2))
        add("min_quality_out_of_range",
            lambda a, r, t, p: p.__setitem__("min_quality_score", 1.5))
        add("missing_annotator_field",
            lambda a, r, t, p: a[0].pop("languages"))
        add("missing_reviewer_field",
            lambda a, r, t, p: r[0].pop("cost_cents_per_review"))
        add("missing_task_field",
            lambda a, r, t, p: t[0].pop("priority"))
        add("missing_policy_field",
            lambda a, r, t, p: p.pop("budget_cents"))
        return cases

    def check_api_validation_value_error():
        fn = require_dispatch()
        for name, ann, rev, tasks, policy in make_invalid_cases():
            try:
                fn(
                    copy.deepcopy(ann),
                    copy.deepcopy(rev),
                    copy.deepcopy(tasks),
                    copy.deepcopy(policy),
                )
            except ValueError:
                pass
            except Exception as e:
                raise AssertionError(
                    f"{name}: expected ValueError, got {type(e).__name__}: {e}"
                )
            else:
                raise AssertionError(f"{name}: expected ValueError, no exception raised")

    run_check("invalid_configs_raise_value_error", check_api_validation_value_error)

    def check_cli_invalid_exit_code_and_no_output():
        require_dispatch()
        with tempfile.TemporaryDirectory() as tmp:
            for index, (name, ann, rev, tasks, policy) in enumerate(make_invalid_cases()):
                ann_path, rev_path, task_path, policy_path = write_fixture_case(
                    tmp, f"bad{index}", ann, rev, tasks, policy
                )
                out_path = os.path.join(tmp, f"bad_out_{index}.json")
                result = run_cli(
                    [
                        "dispatch",
                        "--annotators", ann_path,
                        "--qa-reviewers", rev_path,
                        "--tasks", task_path,
                        "--policy", policy_path,
                        "--out", out_path,
                    ]
                )
                require(
                    result.returncode == 2,
                    f"{name}: expected exit code 2, got {result.returncode}; "
                    f"stderr={result.stderr}",
                )
                require(
                    not os.path.exists(out_path),
                    f"{name}: output file created on validation failure",
                )

            ann, rev, tasks, policy = base_valid_validation_case()
            ann[0]["cost_cents_per_task"] = -5
            ann_path, rev_path, task_path, policy_path = write_fixture_case(
                tmp, "preexisting", ann, rev, tasks, policy
            )
            existing_out = os.path.join(tmp, "existing_out.json")
            sentinel = b"do-not-overwrite"
            with open(existing_out, "wb") as f:
                f.write(sentinel)
            result = run_cli(
                [
                    "dispatch",
                    "--annotators", ann_path,
                    "--qa-reviewers", rev_path,
                    "--tasks", task_path,
                    "--policy", policy_path,
                    "--out", existing_out,
                ]
            )
            require(result.returncode == 2, "invalid config with existing out must exit 2")
            with open(existing_out, "rb") as f:
                require(
                    f.read() == sentinel,
                    "existing output file was modified on validation failure",
                )

    run_check("cli_invalid_config_exit_2_and_no_output_write",
              check_cli_invalid_exit_code_and_no_output)

    def check_pytest_suite():
        require_dispatch()
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests",
        ]
        result = subprocess.run(
            cmd,
            cwd=workspace,
            env=subprocess_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=120,
        )
        require(
            result.returncode == 0,
            f"pytest failed with exit code {result.returncode}: {result.stdout[-2000:]}",
        )

    run_check("project_pytest_suite_passes", check_pytest_suite)

    passed = len(FAILURES) == 0 and all(item["pass"] for item in CHECKS)
    output = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(output, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        result = {
            "pass": False,
            "checks": CHECKS,
            "failures": FAILURES + [f"unhandled top-level error: {type(e).__name__}: {e}"],
        }
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(1)
