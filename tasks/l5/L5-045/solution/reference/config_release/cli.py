from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from .core import (
    InvalidInput,
    SchemaError,
    collect_secret_issues,
    count_leaves,
    load_json,
    merge_layers,
    redact_secrets,
    sort_issues,
    validate_config,
    validate_schema,
    write_json_file,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="config_release")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build", help="build merged configuration and report")
    build.add_argument("--root", required=True, help="configuration workspace directory")
    build.add_argument("--region", required=True, help="region name")
    build.add_argument("--env", required=True, dest="env_name", help="environment name")
    build.add_argument("--out-config", required=True, dest="out_config")
    build.add_argument("--out-report", required=True, dest="out_report")
    return parser


def _run_build(args: argparse.Namespace) -> int:
    root = Path(args.root)

    region_rel = Path("regions") / f"{args.region}.json"
    env_rel = Path("envs") / f"{args.env_name}.json"

    layer_names = [
        "base.json",
        region_rel.as_posix(),
        env_rel.as_posix(),
    ]

    base = load_json(root / "base.json", "base", "base.json")
    region = load_json(root / region_rel, "region", region_rel.as_posix())
    env = load_json(root / env_rel, "env", env_rel.as_posix())
    schema = load_json(root / "schema.json", "schema", "schema.json")

    try:
        validate_schema(schema)
    except SchemaError as exc:
        raise InvalidInput(f"schema invalid: {exc}") from exc

    merged = merge_layers([base, region, env])

    issues: list[dict[str, str]] = []
    issues.extend(validate_config(merged, schema))

    secret_keys = [item.lower() for item in schema.get("secret_keys", [])]
    collect_secret_issues(merged, secret_keys, issues)

    issues = sort_issues(issues)
    accepted = len(issues) == 0

    redacted = redact_secrets(merged, secret_keys)

    checks = {
        "missing_required": sum(1 for issue in issues if issue["code"] == "MISSING_REQUIRED"),
        "type_mismatch": sum(1 for issue in issues if issue["code"] == "TYPE_MISMATCH"),
        "unknown_key": sum(1 for issue in issues if issue["code"] == "UNKNOWN_KEY"),
        "secret_leak": sum(1 for issue in issues if issue["code"] == "SECRET_LEAK"),
    }

    report = {
        "accepted": accepted,
        "layers": layer_names,
        "resolved": merged,
        "redacted": redacted,
        "issues": issues,
        "checks": checks,
        "summary": {
            "layer_count": len(layer_names),
            "leaf_count": count_leaves(merged),
            "issue_count": len(issues),
        },
    }

    out_report = Path(args.out_report)

    if accepted:
        write_json_file(Path(args.out_config), merged)
        write_json_file(out_report, report)
        return 0

    write_json_file(out_report, report)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "build":
            return _run_build(args)
    except InvalidInput as exc:
        print(f"INVALID_INPUT: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"OUTPUT_ERROR: {exc}", file=sys.stderr)
        return 2

    return 2
