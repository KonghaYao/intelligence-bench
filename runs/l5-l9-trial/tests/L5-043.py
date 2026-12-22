import sys
import os
import json
import copy
import tempfile
import subprocess
from pathlib import Path

CHECKS = []
FAILURES = []
WORKSPACE = None
TMP_ROOT = None


def check(name, cond, detail=""):
    ok = bool(cond)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        msg = name
        if detail:
            d = str(detail)
            if len(d) > 500:
                d = d[:500] + "..."
            msg += ": " + d
        FAILURES.append(msg)


def run_cli(args, env_tmp):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(WORKSPACE)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPYCACHEPREFIX"] = str(env_tmp / "pycache")
    tmp_dir = env_tmp / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(tmp_dir)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "contract_accept"] + args,
            cwd=str(WORKSPACE),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=90,
        )
        return (
            proc.returncode,
            proc.stdout.decode("utf-8", errors="replace"),
            proc.stderr.decode("utf-8", errors="replace"),
        )
    except subprocess.TimeoutExpired:
        return 124, "", "TIMEOUT"
    except Exception as exc:
        return 125, "", "SUBPROCESS_ERROR: " + repr(exc)


def do_run(contracts, out_file, report_file, env_tmp, baseline=None):
    args = [
        "merge",
        "--contracts", str(contracts),
        "--out", str(out_file),
        "--report", str(report_file),
    ]
    if baseline is not None:
        args += ["--baseline", str(baseline)]
    return run_cli(args, env_tmp)


def write_contracts(contracts_dir, mapping):
    contracts_dir.mkdir(parents=True, exist_ok=True)
    for filename_service, data in mapping.items():
        path = contracts_dir / (filename_service + ".json")
        path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return contracts_dir


def read_json_file(path, label):
    if not path.is_file():
        check(label + "_exists", False, "file not found: " + str(path))
        return None, None
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        obj = json.loads(text)
        check(label + "_utf8_json", True)
        return obj, raw
    except Exception as exc:
        check(label + "_utf8_json", False, repr(exc))
        return None, None


def make_users_contract():
    return {
        "service": "users",
        "version": "1.2.0",
        "schemas": {
            "User": {
                "type": "object",
                "required": ["id", "name"],
                "properties": {
                    "id": {"type": "integer"},
                    "name": {"type": "string"},
                    "email": {"type": "string"},
                },
            }
        },
        "endpoints": [
            {
                "method": "GET",
                "path": "/users",
                "request_schema": None,
                "response_schema": "User",
                "status_codes": [200],
            },
            {
                "method": "POST",
                "path": "/users",
                "request_schema": "User",
                "response_schema": "User",
                "status_codes": [201, 400],
            },
            {
                "method": "GET",
                "path": "/users/{id}",
                "request_schema": None,
                "response_schema": "User",
                "status_codes": [200, 404],
            },
        ],
    }


def make_orders_contract(constraint_key, dep_service="users",
                         dep_value=">=1.0.0,<2.0.0",
                         extra_endpoint=None):
    dep = {"service": dep_service}
    if constraint_key is not None:
        dep[constraint_key] = dep_value
    endpoints = [
        {
            "method": "GET",
            "path": "/orders/{id}",
            "request_schema": None,
            "response_schema": "users#User",
            "status_codes": [200, 404],
        }
    ]
    if extra_endpoint is not None:
        endpoints.append(copy.deepcopy(extra_endpoint))
    return {
        "service": "orders",
        "version": "2.0.0",
        "schemas": {
            "Order": {
                "type": "object",
                "required": ["id"],
                "properties": {
                    "id": {"type": "integer"},
                    "note": {"type": "string"},
                },
            }
        },
        "endpoints": endpoints,
        "depends_on": [dep],
    }


def make_base_mapping(constraint_key,
                      dep_service="users",
                      dep_value=">=1.0.0,<2.0.0",
                      extra_endpoint=None):
    return {
        "users": make_users_contract(),
        "orders": make_orders_contract(
            constraint_key,
            dep_service=dep_service,
            dep_value=dep_value,
            extra_endpoint=extra_endpoint,
        ),
    }


def make_compat_mapping():
    return {
        "svc": {
            "service": "svc",
            "version": "1.0.0",
            "schemas": {
                "Req": {
                    "type": "object",
                    "required": ["a", "opt2"],
                    "properties": {
                        "a": {"type": "integer"},
                        "opt2": {"type": "string"},
                        "optionalField": {"type": "string"},
                    },
                },
                "Resp": {
                    "type": "object",
                    "required": ["id"],
                    "properties": {
                        "id": {"type": "integer"},
                        "optionalField": {"type": "string"},
                    },
                },
                "ReqNested": {
                    "type": "object",
                    "properties": {
                        "payload": {
                            "type": "object",
                            "properties": {
                                "x": {"type": "string"},
                                "y": {"type": "integer"},
                            },
                        }
                    },
                },
                "RespNested": {
                    "type": "object",
                    "properties": {
                        "payload": {
                            "type": "object",
                            "properties": {
                                "x": {"type": "string"},
                                "y": {"type": "integer"},
                            },
                        }
                    },
                },
            },
            "endpoints": [
                {
                    "method": "POST",
                    "path": "/req",
                    "request_schema": "Req",
                    "response_schema": None,
                    "status_codes": [200],
                },
                {
                    "method": "GET",
                    "path": "/resp",
                    "request_schema": None,
                    "response_schema": "Resp",
                    "status_codes": [200],
                },
                {
                    "method": "POST",
                    "path": "/req-nested",
                    "request_schema": "ReqNested",
                    "response_schema": None,
                    "status_codes": [200],
                },
                {
                    "method": "GET",
                    "path": "/resp-nested",
                    "request_schema": None,
                    "response_schema": "RespNested",
                    "status_codes": [200],
                },
                {
                    "method": "GET",
                    "path": "/keep",
                    "request_schema": None,
                    "response_schema": None,
                    "status_codes": [204],
                },
            ],
        }
    }


def resolve_ref(raw_ref, owner_service):
    if raw_ref is None:
        return None
    if "#" in raw_ref:
        svc, schema = raw_ref.split("#", 1)
        return svc + "." + schema
    return owner_service + "." + raw_ref


def expected_endpoints(mapping):
    result = []
    for service, contract in mapping.items():
        for ep in contract.get("endpoints", []):
            result.append({
                "method": ep.get("method"),
                "path": ep.get("path"),
                "service": service,
                "request_schema": resolve_ref(ep.get("request_schema"), service),
                "response_schema": resolve_ref(ep.get("response_schema"), service),
                "status_codes": sorted(ep.get("status_codes", [])),
            })
    result.sort(key=lambda x: (x["path"], x["method"]))
    return result


def schema_semantically_preserved(src, dst):
    if not isinstance(dst, dict):
        return False
    if src.get("type") != dst.get("type"):
        return False
    if "required" in src:
        if not isinstance(dst.get("required"), list):
            return False
        if set(src["required"]) != set(dst["required"]):
            return False
    if "properties" in src:
        dp = dst.get("properties")
        if not isinstance(dp, dict):
            return False
        for k, v in src["properties"].items():
            if k not in dp:
                return False
            if not schema_semantically_preserved(v, dp[k]):
                return False
    if "items" in src:
        if "items" not in dst:
            return False
        src_items = src["items"]
        dst_items = dst["items"]
        if isinstance(src_items, dict):
            if not schema_semantically_preserved(src_items, dst_items):
                return False
        elif src_items != dst_items:
            return False
    return True


def get_service_entry_name(item):
    if not isinstance(item, dict):
        return None
    for k in ("service", "name"):
        if k in item and isinstance(item[k], str):
            return item[k]
    return None


def get_endpoint_count_field(obj):
    if not isinstance(obj, dict):
        return None
    for k in ("endpoint_count", "endpoints", "endpointCount",
              "endpoints_count", "count"):
        if k in obj:
            v = obj[k]
            if isinstance(v, int) and not isinstance(v, bool):
                return v
    return None


def verify_services(prefix, integrated, mapping):
    services = integrated.get("services")
    expected_counts = {}
    expected_versions = {}
    for svc, contract in mapping.items():
        expected_counts[svc] = len(contract.get("endpoints", []))
        expected_versions[svc] = contract.get("version")

    if isinstance(services, dict):
        names = list(services.keys())
        check(prefix + ".services_sorted",
              names == sorted(names),
              "service keys=%r" % (names,))
        all_ok = True
        detail_parts = []
        for svc in expected_counts:
            val = services.get(svc)
            if not isinstance(val, dict):
                all_ok = False
                detail_parts.append("missing/not-object:" + svc)
                continue
            if val.get("version") != expected_versions[svc]:
                all_ok = False
                detail_parts.append("version mismatch:" + svc)
            cnt = get_endpoint_count_field(val)
            if cnt != expected_counts[svc]:
                all_ok = False
                detail_parts.append("count mismatch:%s:%r" % (svc, cnt))
        check(prefix + ".services_content", all_ok, "; ".join(detail_parts))
        return

    if isinstance(services, list):
        names = []
        all_ok = True
        detail_parts = []
        for idx, item in enumerate(services):
            name = get_service_entry_name(item)
            names.append(name)
            if name not in expected_counts:
                all_ok = False
                detail_parts.append("unexpected service:%r" % (name,))
                continue
            if not isinstance(item, dict):
                all_ok = False
                continue
            if item.get("version") != expected_versions[name]:
                all_ok = False
                detail_parts.append("version mismatch:" + name)
            cnt = get_endpoint_count_field(item)
            if cnt != expected_counts[name]:
                all_ok = False
                detail_parts.append("count mismatch:%s:%r" % (name, cnt))
        check(prefix + ".services_sorted",
              names == sorted(x for x in names if isinstance(x, str)),
              "service list=%r" % (names,))
        if set(x for x in names if isinstance(x, str)) != set(expected_counts):
            all_ok = False
            detail_parts.append("service name set mismatch")
        check(prefix + ".services_content", all_ok, "; ".join(detail_parts))
        return

    check(prefix + ".services_type", False,
          "services must be object or list, got %r" % type(services).__name__)


def verify_integrated(prefix, integrated, mapping):
    check(prefix + ".root_object", isinstance(integrated, dict))
    if not isinstance(integrated, dict):
        return

    schemas = integrated.get("schemas")
    check(prefix + ".schemas_object", isinstance(schemas, dict))
    if isinstance(schemas, dict):
        expected_schema_keys = set()
        for svc, contract in mapping.items():
            for schema_name in contract.get("schemas", {}).keys():
                expected_schema_keys.add(svc + "." + schema_name)
        actual_schema_keys = set(schemas.keys())
        check(prefix + ".schema_keys",
              actual_schema_keys == expected_schema_keys,
              "expected=%r actual=%r" % (
                  sorted(expected_schema_keys), sorted(actual_schema_keys)))
        preserve_ok = True
        preserve_detail = []
        for svc, contract in mapping.items():
            for schema_name, schema_def in contract.get("schemas", {}).items():
                qualified = svc + "." + schema_name
                out_schema = schemas.get(qualified)
                if not schema_semantically_preserved(schema_def, out_schema):
                    preserve_ok = False
                    preserve_detail.append(qualified)
        check(prefix + ".schema_definitions_preserved",
              preserve_ok,
              "mismatched: " + ",".join(preserve_detail))

    eps = integrated.get("endpoints")
    check(prefix + ".endpoints_array", isinstance(eps, list))
    if isinstance(eps, list):
        pair_list = []
        for ep in eps:
            if isinstance(ep, dict):
                pair_list.append((ep.get("path"), ep.get("method")))
        check(prefix + ".endpoints_sorted",
              pair_list == sorted(pair_list),
              "order=%r" % (pair_list,))

        exp = expected_endpoints(mapping)
        check(prefix + ".endpoint_count",
              len(eps) == len(exp),
              "expected=%d actual=%d" % (len(exp), len(eps)))
        for i in range(min(len(eps), len(exp))):
            got = eps[i]
            want = exp[i]
            ok = (
                isinstance(got, dict)
                and got.get("method") == want["method"]
                and got.get("path") == want["path"]
                and got.get("service") == want["service"]
                and "request_schema" in got
                and got.get("request_schema") == want["request_schema"]
                and "response_schema" in got
                and got.get("response_schema") == want["response_schema"]
                and "status_codes" in got
                and isinstance(got.get("status_codes"), list)
                and sorted(got.get("status_codes")) == want["status_codes"]
            )
            check(prefix + ".endpoint_%d" % i, ok,
                  "got=%r want=%r" % (got, want))

    verify_services(prefix, integrated, mapping)


def compatibility_count(rep, key):
    comp = rep.get("compatibility") if isinstance(rep, dict) else None
    if not isinstance(comp, dict):
        return None
    v = comp.get(key)
    if isinstance(v, list):
        return len(v)
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    return None


def validate_report_common(prefix, rep, had_baseline):
    check(prefix + ".report_object", isinstance(rep, dict))
    if not isinstance(rep, dict):
        return

    check(prefix + ".accepted_bool", isinstance(rep.get("accepted"), bool))
    issues = rep.get("issues")
    check(prefix + ".issues_array", isinstance(issues, list))

    issues_ok = True
    issue_detail = []
    if isinstance(issues, list):
        for idx, issue in enumerate(issues):
            if not isinstance(issue, dict):
                issues_ok = False
                issue_detail.append("issue[%d] not object" % idx)
                continue
            if not isinstance(issue.get("code"), str):
                issues_ok = False
                issue_detail.append("issue[%d].code" % idx)
            if issue.get("severity") not in ("blocking", "info"):
                issues_ok = False
                issue_detail.append("issue[%d].severity" % idx)
            if not isinstance(issue.get("service"), str):
                issues_ok = False
                issue_detail.append("issue[%d].service" % idx)
            if not isinstance(issue.get("detail"), str):
                issues_ok = False
                issue_detail.append("issue[%d].detail" % idx)
    check(prefix + ".issues_fields", issues_ok, "; ".join(issue_detail))

    sorted_ok = False
    sort_detail = ""
    if isinstance(issues, list):
        try:
            keys = [(i.get("code"), i.get("service"), i.get("detail"))
                    for i in issues if isinstance(i, dict)]
            sorted_ok = (len(keys) == len(issues) and keys == sorted(keys))
            sort_detail = repr(keys)
        except Exception as exc:
            sorted_ok = False
            sort_detail = repr(exc)
    check(prefix + ".issues_sorted", sorted_ok, sort_detail)

    blocking_count = 0
    if isinstance(issues, list):
        blocking_count = sum(
            1 for i in issues
            if isinstance(i, dict) and i.get("severity") == "blocking"
        )

    if isinstance(rep.get("accepted"), bool):
        check(prefix + ".accepted_matches_blocking",
              rep["accepted"] == (blocking_count == 0),
              "accepted=%r blocking=%d" % (rep["accepted"], blocking_count))

    comp = rep.get("compatibility")
    check(prefix + ".compatibility_object", isinstance(comp, dict))
    if isinstance(comp, dict):
        check(prefix + ".compatibility_has_fields",
              "status" in comp and "breaking" in comp and "additions" in comp,
              "keys=%r" % sorted(comp.keys()))
        if not had_baseline:
            expected_status = "no_baseline"
        elif blocking_count > 0:
            expected_status = "incompatible"
        else:
            expected_status = "compatible"
        check(prefix + ".compatibility_status",
              comp.get("status") == expected_status,
              "expected=%r got=%r" % (expected_status, comp.get("status")))

    summary = rep.get("summary")
    check(prefix + ".summary_object", isinstance(summary, dict))
    if isinstance(summary, dict):
        required_keys = ("service_count", "endpoint_count",
                         "schema_count", "issue_count")
        summary_types_ok = True
        for k in required_keys:
            v = summary.get(k)
            if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                summary_types_ok = False
        check(prefix + ".summary_types", summary_types_ok,
              "summary=%r" % (summary,))
        if isinstance(issues, list):
            check(prefix + ".summary_issue_count",
                  summary.get("issue_count") == len(issues),
                  "summary=%r len(issues)=%d" % (
                      summary.get("issue_count"), len(issues)))


def issue_codes(rep):
    if not isinstance(rep, dict) or not isinstance(rep.get("issues"), list):
        return []
    return [
        i.get("code") for i in rep["issues"]
        if isinstance(i, dict) and isinstance(i.get("code"), str)
    ]


def find_issues(rep, code, severity=None):
    if not isinstance(rep, dict) or not isinstance(rep.get("issues"), list):
        return []
    result = []
    for issue in rep["issues"]:
        if not isinstance(issue, dict):
            continue
        if issue.get("code") != code:
            continue
        if severity is not None and issue.get("severity") != severity:
            continue
        result.append(issue)
    return result


def detect_constraint_key():
    candidates = [
        "constraint", "version", "range", "version_constraint",
        "version_range", "constraints", "versions", "spec",
        "requirements", "allowed_versions", "version_spec",
    ]
    for idx, key in enumerate(candidates):
        sub = TMP_ROOT / ("dep_probe_%d" % idx)
        mapping = make_base_mapping(
            key,
            dep_value=">=2.0.0",
        )
        contracts = write_contracts(sub / "contracts", mapping)
        out_file = sub / "out" / "integrated.json"
        report_file = sub / "out" / "report.json"
        out_file.parent.mkdir(parents=True, exist_ok=True)
        rc, _, _ = do_run(contracts, out_file, report_file, sub)
        if rc != 1 or not report_file.is_file():
            continue
        try:
            rep = json.loads(report_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if find_issues(rep, "VERSION_UNSATISFIED", "blocking"):
            return key
    return None


def generate_baseline(sub_name, mapping):
    sub = TMP_ROOT / sub_name
    contracts = write_contracts(sub / "base_contracts", mapping)
    out_file = sub / "baseline.json"
    report_file = sub / "baseline_report.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    rc, _, err = do_run(contracts, out_file, report_file, sub)
    check(sub_name + ".baseline_exit", rc == 0,
          "rc=%r stderr=%r" % (rc, err[-300:]))
    if rc != 0 or not out_file.is_file():
        return None
    return out_file


def scenario_base(constraint_key):
    prefix = "base"
    sub = TMP_ROOT / "base_case"
    mapping = make_base_mapping(constraint_key)
    contracts = write_contracts(sub / "contracts", mapping)
    out_file = sub / "out" / "integrated.json"
    report_file = sub / "out" / "acceptance-report.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)

    rc, _, err = do_run(contracts, out_file, report_file, sub)
    check(prefix + ".exit_code", rc == 0,
          "rc=%r stderr=%r" % (rc, err[-300:]))

    integrated, out_raw = read_json_file(out_file, prefix + ".integrated")
    report, rep_raw = read_json_file(report_file, prefix + ".report")

    if integrated is not None:
        verify_integrated(prefix + ".integrated", integrated, mapping)

    if report is not None:
        validate_report_common(prefix + ".report", report, False)
        check(prefix + ".issues_empty",
              report.get("issues") == [],
              "issues=%r" % (report.get("issues"),))
        comp = report.get("compatibility", {})
        check(prefix + ".compatibility_no_baseline",
              isinstance(comp, dict) and comp.get("status") == "no_baseline",
              "compatibility=%r" % (comp,))
        summary = report.get("summary", {})
        check(prefix + ".summary_counts",
              isinstance(summary, dict)
              and summary.get("service_count") == 2
              and summary.get("endpoint_count") == 4
              and summary.get("schema_count") == 2
              and summary.get("issue_count") == 0,
              "summary=%r" % (summary,))

    if out_raw is not None and rep_raw is not None:
        rc2, _, err2 = do_run(contracts, out_file, report_file, sub)
        check(prefix + ".repeat_exit", rc2 == 0,
              "rc=%r stderr=%r" % (rc2, err2[-300:]))
        try:
            out_raw2 = out_file.read_bytes()
            rep_raw2 = report_file.read_bytes()
            check(prefix + ".integrated_byte_deterministic",
                  out_raw == out_raw2)
            check(prefix + ".report_byte_deterministic",
                  rep_raw == rep_raw2)
        except Exception as exc:
            check(prefix + ".repeat_read", False, repr(exc))


def scenario_endpoint_added(constraint_key):
    prefix = "baseline_added_endpoint"
    baseline = generate_baseline("compat_added_base",
                                 make_base_mapping(constraint_key))
    if baseline is None:
        return

    extra = {
        "method": "POST",
        "path": "/orders",
        "request_schema": "Order",
        "response_schema": "Order",
        "status_codes": [201],
    }
    mapping = make_base_mapping(constraint_key, extra_endpoint=extra)
    sub = TMP_ROOT / "added_endpoint_case"
    contracts = write_contracts(sub / "contracts", mapping)
    out_file = sub / "out" / "integrated.json"
    report_file = sub / "out" / "report.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)

    rc, _, err = do_run(contracts, out_file, report_file, sub,
                        baseline=baseline)
    check(prefix + ".exit_code", rc == 0,
          "rc=%r stderr=%r" % (rc, err[-300:]))

    integrated, _ = read_json_file(out_file, prefix + ".integrated")
    report, _ = read_json_file(report_file, prefix + ".report")
    if integrated is not None:
        verify_integrated(prefix + ".integrated", integrated, mapping)

    if report is not None:
        validate_report_common(prefix + ".report", report, True)
        issues = report.get("issues", [])
        ok_issue = (
            isinstance(issues, list)
            and len(issues) == 1
            and isinstance(issues[0], dict)
            and issues[0].get("code") == "ENDPOINT_ADDED"
            and issues[0].get("severity") == "info"
            and issues[0].get("service") == "orders"
        )
        check(prefix + ".only_endpoint_added_info", ok_issue,
              "issues=%r" % (issues,))
        comp = report.get("compatibility", {})
        check(prefix + ".compatibility_compatible",
              isinstance(comp, dict) and comp.get("status") == "compatible",
              "compatibility=%r" % (comp,))
        check(prefix + ".compatibility_counts",
              compatibility_count(report, "breaking") == 0
              and compatibility_count(report, "additions") == 1,
              "compatibility=%r" % (comp,))
        summary = report.get("summary", {})
        check(prefix + ".summary_counts",
              isinstance(summary, dict)
              and summary.get("service_count") == 2
              and summary.get("endpoint_count") == 5
              and summary.get("schema_count") == 2
              and summary.get("issue_count") == 1,
              "summary=%r" % (summary,))


def scenario_compat_mutation(prefix, baseline, mutate,
                             expected_code=None,
                             expected_success=False):
    mapping = make_compat_mapping()
    mutate(mapping["svc"])
    sub = TMP_ROOT / prefix
    contracts = write_contracts(sub / "contracts", mapping)
    out_file = sub / "out" / "integrated.json"
    report_file = sub / "out" / "report.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)

    rc, _, err = do_run(contracts, out_file, report_file, sub,
                        baseline=baseline)

    if expected_success:
        check(prefix + ".exit_code", rc == 0,
              "rc=%r stderr=%r" % (rc, err[-300:]))
        integrated, _ = read_json_file(out_file, prefix + ".integrated")
        report, _ = read_json_file(report_file, prefix + ".report")
        if integrated is not None:
            verify_integrated(prefix + ".integrated", integrated, mapping)
        if report is not None:
            validate_report_common(prefix + ".report", report, True)
            check(prefix + ".compatible_no_issues",
                  report.get("issues") == [],
                  "issues=%r" % (report.get("issues"),))
            check(prefix + ".compatibility_compatible",
                  report.get("compatibility", {}).get("status") == "compatible",
                  "compatibility=%r" % (report.get("compatibility"),))
            check(prefix + ".compatibility_counts",
                  compatibility_count(report, "breaking") == 0
                  and compatibility_count(report, "additions") == 0,
                  "compatibility=%r" % (report.get("compatibility"),))
        return

    check(prefix + ".exit_code", rc == 1,
          "rc=%r stderr=%r" % (rc, err[-300:]))
    check(prefix + ".no_integrated_written", not out_file.exists(),
          "unexpected file: " + str(out_file))
    report, _ = read_json_file(report_file, prefix + ".report")
    if report is None:
        return

    validate_report_common(prefix + ".report", report, True)
    codes = issue_codes(report)
    check(prefix + ".only_expected_code",
          codes == [expected_code],
          "expected=[%r] actual=%r" % (expected_code, codes))
    matched = find_issues(report, expected_code, "blocking")
    check(prefix + ".expected_blocking_issue",
          len(matched) == 1,
          "matched=%r issues=%r" % (matched, report.get("issues")))
    check(prefix + ".compatibility_incompatible",
          report.get("compatibility", {}).get("status") == "incompatible",
          "compatibility=%r" % (report.get("compatibility"),))
    check(prefix + ".compatibility_counts",
          compatibility_count(report, "breaking") == 1
          and compatibility_count(report, "additions") == 0,
          "compatibility=%r" % (report.get("compatibility"),))


def scenario_compatibility_changes(constraint_key):
    del constraint_key
    base_mapping = make_compat_mapping()
    baseline = generate_baseline("compat_base", base_mapping)
    if baseline is None:
        return

    def remove_endpoint(svc):
        svc["endpoints"] = [
            e for e in svc["endpoints"] if e.get("path") != "/keep"
        ]

    def remove_response_field(svc):
        del svc["schemas"]["Resp"]["properties"]["optionalField"]

    def change_request_type(svc):
        svc["schemas"]["Req"]["properties"]["a"]["type"] = "string"

    def change_response_type(svc):
        svc["schemas"]["Resp"]["properties"]["id"]["type"] = "string"

    def add_request_required(svc):
        svc["schemas"]["Req"]["required"].append("optionalField")

    def remove_nested_response_field(svc):
        del svc["schemas"]["RespNested"]["properties"]["payload"]["properties"]["y"]

    def change_nested_request_type(svc):
        svc["schemas"]["ReqNested"]["properties"]["payload"]["properties"]["y"]["type"] = "boolean"

    def compatible_change(svc):
        svc["schemas"]["Req"]["properties"]["extra"] = {"type": "boolean"}
        svc["schemas"]["Resp"]["properties"]["extra"] = {"type": "boolean"}
        svc["schemas"]["Req"]["required"] = list(
            reversed(svc["schemas"]["Req"]["required"])
        )

    scenario_compat_mutation(
        "compat_endpoint_removed", baseline, remove_endpoint,
        expected_code="ENDPOINT_REMOVED")
    scenario_compat_mutation(
        "compat_response_field_removed", baseline, remove_response_field,
        expected_code="RESPONSE_FIELD_REMOVED")
    scenario_compat_mutation(
        "compat_request_type_changed", baseline, change_request_type,
        expected_code="REQUEST_TYPE_CHANGED")
    scenario_compat_mutation(
        "compat_response_type_changed", baseline, change_response_type,
        expected_code="RESPONSE_TYPE_CHANGED")
    scenario_compat_mutation(
        "compat_request_required_added", baseline, add_request_required,
        expected_code="REQUEST_REQUIRED_ADDED")
    scenario_compat_mutation(
        "compat_nested_response_removed", baseline,
        remove_nested_response_field,
        expected_code="RESPONSE_FIELD_REMOVED")
    scenario_compat_mutation(
        "compat_nested_request_type_changed", baseline,
        change_nested_request_type,
        expected_code="REQUEST_TYPE_CHANGED")
    scenario_compat_mutation(
        "compat_optional_add_and_required_reorder", baseline,
        compatible_change, expected_success=True)


def run_blocking_code_scenario(prefix, mapping, expected_code):
    sub = TMP_ROOT / prefix
    contracts = write_contracts(sub / "contracts", mapping)
    out_file = sub / "out" / "integrated.json"
    report_file = sub / "out" / "report.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)

    rc, _, err = do_run(contracts, out_file, report_file, sub)
    check(prefix + ".exit_code", rc == 1,
          "rc=%r stderr=%r" % (rc, err[-300:]))
    check(prefix + ".no_integrated_written", not out_file.exists())
    report, _ = read_json_file(report_file, prefix + ".report")
    if report is None:
        return
    validate_report_common(prefix + ".report", report, False)
    check(prefix + ".has_blocking_issue",
          len(find_issues(report, expected_code, "blocking")) >= 1,
          "expected=%s issues=%r" % (expected_code, report.get("issues")))
    check(prefix + ".accepted_false", report.get("accepted") is False)


def scenario_semantic_blocking(constraint_key):
    extra_conflict = {
        "method": "POST",
        "path": "/users",
        "request_schema": "Order",
        "response_schema": "Order",
        "status_codes": [201],
    }
    conflict_mapping = make_base_mapping(
        constraint_key, extra_endpoint=extra_conflict
    )
    run_blocking_code_scenario(
        "semantic_path_conflict", conflict_mapping, "PATH_CONFLICT"
    )

    unresolved_mapping = make_base_mapping(constraint_key)
    unresolved_mapping["orders"]["endpoints"][0]["response_schema"] = "users#Missing"
    run_blocking_code_scenario(
        "semantic_unresolved_ref", unresolved_mapping, "UNRESOLVED_REF"
    )

    missing_dep_mapping = make_base_mapping(
        constraint_key, dep_service="ghost", dep_value=">=1.0.0"
    )
    run_blocking_code_scenario(
        "semantic_missing_dependency", missing_dep_mapping,
        "MISSING_DEPENDENCY"
    )

    unsat_mapping = make_base_mapping(
        constraint_key, dep_value=">=2.0.0,<3.0.0"
    )
    run_blocking_code_scenario(
        "semantic_version_unsatisfied", unsat_mapping,
        "VERSION_UNSATISFIED"
    )

    # 不同服务、不同 method、相同 path 不构成 PATH_CONFLICT。
    different_method_extra = {
        "method": "DELETE",
        "path": "/users",
        "request_schema": None,
        "response_schema": None,
        "status_codes": [204],
    }
    mapping = make_base_mapping(
        constraint_key, extra_endpoint=different_method_extra
    )
    prefix = "semantic_different_method_same_path"
    sub = TMP_ROOT / prefix
    contracts = write_contracts(sub / "contracts", mapping)
    out_file = sub / "out" / "integrated.json"
    report_file = sub / "out" / "report.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    rc, _, err = do_run(contracts, out_file, report_file, sub)
    check(prefix + ".exit_code", rc == 0,
          "rc=%r stderr=%r" % (rc, err[-300:]))
    report, _ = read_json_file(report_file, prefix + ".report")
    if report is not None:
        validate_report_common(prefix + ".report", report, False)
        check(prefix + ".no_path_conflict",
              not find_issues(report, "PATH_CONFLICT"),
              "issues=%r" % (report.get("issues"),))


def scenario_constraint_boundaries(constraint_key):
    prefix_equal_ok = "constraint_equal_satisfied"
    mapping = make_base_mapping(constraint_key, dep_value="=1.2.0")
    sub = TMP_ROOT / prefix_equal_ok
    contracts = write_contracts(sub / "contracts", mapping)
    out_file = sub / "out" / "integrated.json"
    report_file = sub / "out" / "report.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    rc, _, err = do_run(contracts, out_file, report_file, sub)
    check(prefix_equal_ok + ".exit_code", rc == 0,
          "rc=%r stderr=%r" % (rc, err[-300:]))

    prefix_equal_bad = "constraint_equal_unsatisfied"
    mapping_bad = make_base_mapping(constraint_key, dep_value="=1.2.1")
    run_blocking_code_scenario(
        prefix_equal_bad, mapping_bad, "VERSION_UNSATISFIED"
    )


def scenario_multi_issue_order_and_determinism(constraint_key):
    prefix = "multi_issue"
    mapping = {
        "alpha": {
            "service": "alpha",
            "version": "1.0.0",
            "schemas": {"A": {"type": "object"}},
            "endpoints": [{
                "method": "GET",
                "path": "/alpha",
                "request_schema": None,
                "response_schema": "NoSuch",
                "status_codes": [200],
            }],
        },
        "beta": {
            "service": "beta",
            "version": "1.0.0",
            "schemas": {"B": {"type": "object"}},
            "endpoints": [{
                "method": "GET",
                "path": "/same",
                "request_schema": None,
                "response_schema": "B",
                "status_codes": [200],
            }],
            "depends_on": [{
                "service": "ghost",
                constraint_key: ">=1.0.0",
            }],
        },
        "gamma": {
            "service": "gamma",
            "version": "1.0.0",
            "schemas": {"G": {"type": "object"}},
            "endpoints": [{
                "method": "GET",
                "path": "/same",
                "request_schema": None,
                "response_schema": "G",
                "status_codes": [200],
            }],
        },
        "delta": {
            "service": "delta",
            "version": "1.0.0",
            "schemas": {"D": {"type": "object"}},
            "endpoints": [{
                "method": "GET",
                "path": "/delta",
                "request_schema": None,
                "response_schema": "D",
                "status_codes": [200],
            }],
            "depends_on": [{
                "service": "beta",
                constraint_key: ">=9.0.0",
            }],
        },
    }
    sub = TMP_ROOT / prefix
    contracts = write_contracts(sub / "contracts", mapping)
    out_file = sub / "out" / "integrated.json"
    report_file = sub / "out" / "report.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)

    rc, _, err = do_run(contracts, out_file, report_file, sub)
    check(prefix + ".exit_code", rc == 1,
          "rc=%r stderr=%r" % (rc, err[-300:]))
    check(prefix + ".no_integrated_written", not out_file.exists())
    report, raw = read_json_file(report_file, prefix + ".report")
    if report is None:
        return

    validate_report_common(prefix + ".report", report, False)
    codes = issue_codes(report)
    for required_code in (
        "MISSING_DEPENDENCY",
        "PATH_CONFLICT",
        "UNRESOLVED_REF",
        "VERSION_UNSATISFIED",
    ):
        check(prefix + ".contains_" + required_code,
              required_code in codes,
              "codes=%r" % (codes,))
    check(prefix + ".at_least_four_issues", len(codes) >= 4,
          "codes=%r" % (codes,))

    summary = report.get("summary", {})
    check(prefix + ".summary_service_schema",
          isinstance(summary, dict)
          and summary.get("service_count") == 4
          and summary.get("schema_count") == 4
          and summary.get("issue_count") == len(codes),
          "summary=%r codes=%r" % (summary, codes))

    if raw is not None:
        rc2, _, err2 = do_run(contracts, out_file, report_file, sub)
        check(prefix + ".repeat_exit", rc2 == 1,
              "rc=%r stderr=%r" % (rc2, err2[-300:]))
        try:
            raw2 = report_file.read_bytes()
            check(prefix + ".report_byte_deterministic", raw == raw2)
        except Exception as exc:
            check(prefix + ".repeat_read", False, repr(exc))


def run_structural_case(prefix, setup_func, baseline_missing=False):
    sub = TMP_ROOT / prefix
    contracts_dir = sub / "contracts"
    out_dir = sub / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "integrated.json"
    report_file = out_dir / "report.json"

    setup_result = setup_func(contracts_dir)
    baseline = None
    if baseline_missing:
        baseline = sub / "missing_baseline.json"
    elif isinstance(setup_result, dict) and setup_result.get("baseline"):
        baseline = setup_result["baseline"]

    rc, _, err = do_run(
        contracts_dir, out_file, report_file, sub, baseline=baseline
    )
    check(prefix + ".exit_code_2", rc == 2, "rc=%r stderr=%r" % (rc, err[-300:]))
    check(prefix + ".stderr_invalid_prefix",
          err.startswith("INVALID_INPUT:"),
          "stderr=%r" % (err[-300:],))
    check(prefix + ".integrated_not_written", not out_file.exists())
    check(prefix + ".report_not_written", not report_file.exists())


def minimal_valid_contract(service="users"):
    return {
        "service": service,
        "version": "1.0.0",
        "schemas": {
            "Thing": {
                "type": "object",
                "required": ["id"],
                "properties": {"id": {"type": "integer"}},
            }
        },
        "endpoints": [{
            "method": "GET",
            "path": "/things",
            "request_schema": None,
            "response_schema": "Thing",
            "status_codes": [200],
        }],
    }


def scenario_structural_errors():
    def base_users():
        c = make_users_contract()
        return c

    def setup_missing_service(cd):
        c = base_users()
        c.pop("service", None)
        write_contracts(cd, {"users": c})

    def setup_corrupt_json(cd):
        cd.mkdir(parents=True, exist_ok=True)
        (cd / "users.json").write_text(
            '{"service": "users", "version": "1.0.0",',
            encoding="utf-8",
        )

    def setup_invalid_version(cd):
        c = base_users()
        c["version"] = "1.2"
        write_contracts(cd, {"users": c})

    def setup_invalid_path(cd):
        c = base_users()
        c["endpoints"][0]["path"] = "users"
        write_contracts(cd, {"users": c})

    def setup_service_filename_mismatch(cd):
        c = base_users()
        c["service"] = "accounts"
        write_contracts(cd, {"users": c})

    def setup_wrong_schemas_type(cd):
        c = base_users()
        c["schemas"] = []
        write_contracts(cd, {"users": c})

    def setup_invalid_schema_type_value(cd):
        c = base_users()
        c["schemas"]["User"]["type"] = "number"
        write_contracts(cd, {"users": c})

    def setup_invalid_status_code_type(cd):
        c = base_users()
        c["endpoints"][0]["status_codes"] = ["200"]
        write_contracts(cd, {"users": c})

    def setup_lowercase_method(cd):
        c = base_users()
        c["endpoints"][0]["method"] = "get"
        write_contracts(cd, {"users": c})

    def setup_missing_endpoint_path(cd):
        c = base_users()
        c["endpoints"][0].pop("path", None)
        write_contracts(cd, {"users": c})

    def setup_missing_contracts_dir(cd):
        if cd.exists():
            for p in cd.rglob("*"):
                if p.is_file():
                    p.unlink()
            cd.rmdir()

    def setup_valid_for_missing_baseline(cd):
        write_contracts(cd, {"users": minimal_valid_contract()})

    cases = [
        ("invalid_missing_service", setup_missing_service, False),
        ("invalid_corrupt_json", setup_corrupt_json, False),
        ("invalid_version_format", setup_invalid_version, False),
        ("invalid_path_format", setup_invalid_path, False),
        ("invalid_service_filename_mismatch",
         setup_service_filename_mismatch, False),
        ("invalid_schemas_type", setup_wrong_schemas_type, False),
        ("invalid_schema_type_value", setup_invalid_schema_type_value, False),
        ("invalid_status_codes_type", setup_invalid_status_code_type, False),
        ("invalid_lowercase_method", setup_lowercase_method, False),
        ("invalid_missing_endpoint_path", setup_missing_endpoint_path, False),
        ("invalid_missing_contracts_dir", setup_missing_contracts_dir, False),
        ("invalid_missing_baseline",
         setup_valid_for_missing_baseline, True),
    ]
    for prefix, setup, baseline_missing in cases:
        run_structural_case(prefix, setup, baseline_missing=baseline_missing)


def main():
    global WORKSPACE, TMP_ROOT

    if len(sys.argv) < 2:
        result = {
            "pass": False,
            "checks": [{"name": "argument_workspace", "pass": False}],
            "failures": ["missing workspace_dir argument"],
        }
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 1

    WORKSPACE = Path(sys.argv[1]).resolve()
    if not WORKSPACE.is_dir():
        result = {
            "pass": False,
            "checks": [{"name": "workspace_exists", "pass": False}],
            "failures": ["workspace directory not found: " + str(WORKSPACE)],
        }
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 1

    check("workspace_exists", True)

    try:
        with tempfile.TemporaryDirectory(prefix="contract_accept_check_") as td:
            TMP_ROOT = Path(td)
            constraint_key = detect_constraint_key()
            check(
                "dependency_constraint_key_detected",
                constraint_key is not None,
                "could not identify a dependency constraint key that triggers "
                "VERSION_UNSATISFIED",
            )
            effective_key = constraint_key if constraint_key is not None else "constraint"

            scenario_base(effective_key)
            scenario_endpoint_added(effective_key)
            scenario_compatibility_changes(effective_key)
            scenario_semantic_blocking(effective_key)
            scenario_constraint_boundaries(effective_key)
            scenario_multi_issue_order_and_determinism(effective_key)
            scenario_structural_errors()

    except Exception as exc:
        check("uncaught_checker_exception", False, repr(exc))

    all_pass = bool(CHECKS) and all(c.get("pass") for c in CHECKS)
    result = {
        "pass": all_pass,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if all_pass else 1


if __name__ == "__main__":
    sys.exit(main())
